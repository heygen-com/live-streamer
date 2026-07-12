"""Collect a timestamped live E2E trace from the local orchestrator.

This is the black-box recorder for real HeyGen/showrunner runs. It does not
start sessions or push text; it only watches Module 1's debug/state and SSE
streams, then writes a JSONL timeline plus a compact summary.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import signal
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--duration-sec", type=float, default=300.0, help="0 means run until interrupted")
    parser.add_argument("--poll-interval-sec", type=float, default=0.25)
    parser.add_argument(
        "--stop-after-unreachable-sec",
        type=float,
        default=15.0,
        help="Auto-stop after this many seconds of continuous /debug/state failures. 0 disables.",
    )
    parser.add_argument("--out-dir", default=None, help="Default: /tmp/showrunner_e2e_trace_<timestamp>")
    parser.add_argument("--include-word-text", action="store_true", help="Store every word payload, not just batch stats")
    return parser


class TraceRecorder:
    def __init__(self, out_jsonl: Path) -> None:
        self.out_jsonl = out_jsonl
        self.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        self.started_mono = time.monotonic()
        self.events: list[dict[str, Any]] = []
        self._file = out_jsonl.open("w", encoding="utf-8")

    def close(self) -> None:
        self._file.close()

    def record(self, kind: str, **payload: Any) -> dict[str, Any]:
        now_wall_ms = int(time.time() * 1000)
        event = {
            "kind": kind,
            "t_sec": round(time.monotonic() - self.started_mono, 3),
            "at_wall_ms": now_wall_ms,
            "at_iso": datetime.fromtimestamp(now_wall_ms / 1000, timezone.utc).isoformat(),
            **payload,
        }
        self.events.append(event)
        self._file.write(json.dumps(event, sort_keys=True) + "\n")
        self._file.flush()
        return event


async def _consume_sse(
    *,
    client: httpx.AsyncClient,
    path: str,
    stream_name: str,
    recorder: TraceRecorder,
    stop: asyncio.Event,
    include_word_text: bool,
) -> None:
    backoff = 1.0
    while not stop.is_set():
        try:
            async with client.stream("GET", path) as response:
                if response.status_code != 200:
                    recorder.record("sse_error", stream=stream_name, status_code=response.status_code)
                    await _sleep_or_stop(stop, backoff)
                    backoff = min(backoff * 2, 10.0)
                    continue
                recorder.record("sse_connected", stream=stream_name, path=path)
                backoff = 1.0
                buf = ""
                async for chunk in response.aiter_text():
                    if stop.is_set():
                        return
                    buf += chunk
                    while "\n\n" in buf:
                        frame, _, buf = buf.partition("\n\n")
                        _record_sse_frame(
                            recorder,
                            stream_name=stream_name,
                            frame=frame,
                            include_word_text=include_word_text,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - trace must survive transient disconnects
            if not stop.is_set():
                recorder.record(
                    "sse_transport_error",
                    stream=stream_name,
                    error_type=type(e).__name__,
                    error=str(e)[:300],
                    next_backoff_sec=backoff,
                )
        await _sleep_or_stop(stop, backoff)
        backoff = min(backoff * 2, 10.0)


def _record_sse_frame(
    recorder: TraceRecorder,
    *,
    stream_name: str,
    frame: str,
    include_word_text: bool,
) -> None:
    event_type = "message"
    data_parts: list[str] = []
    for raw_line in frame.splitlines():
        line = raw_line.rstrip("\r")
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_type = line[len("event:"):].strip() or "message"
        elif line.startswith("data:"):
            data_parts.append(line[len("data:"):].lstrip())
    if not data_parts:
        return
    raw_data = "\n".join(data_parts)
    payload = _try_json(raw_data)

    if stream_name == "words" and isinstance(payload, dict):
        words = payload.get("words")
        if isinstance(words, list):
            compact: dict[str, Any] = {
                "stream": stream_name,
                "event": event_type,
                "word_count": len(words),
                "first_word": _compact_word(words[0]) if words else None,
                "last_word": _compact_word(words[-1]) if words else None,
            }
            if include_word_text:
                compact["payload"] = payload
            recorder.record("word_batch", **compact)
            return

    if stream_name == "activity" and isinstance(payload, dict):
        cue = _parse_cue_payload(payload.get("payload"))
        recorder.record("cue_event", stream=stream_name, event=event_type, payload=payload, cue=cue)
        return

    recorder.record("sse_event", stream=stream_name, event=event_type, payload=payload if payload is not None else raw_data)


async def _poll_debug_state(
    *,
    client: httpx.AsyncClient,
    recorder: TraceRecorder,
    stop: asyncio.Event,
    interval_sec: float,
    stop_after_unreachable_sec: float,
) -> None:
    seen_pushes: set[str] = set()
    seen_showrunner_events: set[str] = set()
    first_debug_error_at: float | None = None
    while not stop.is_set():
        try:
            response = await client.get("/debug/state")
            if response.status_code != 200:
                recorder.record("debug_state_error", status_code=response.status_code)
                first_debug_error_at = first_debug_error_at or time.monotonic()
            else:
                first_debug_error_at = None
                state = response.json()
                _record_debug_state(
                    recorder,
                    state,
                    seen_pushes=seen_pushes,
                    seen_showrunner_events=seen_showrunner_events,
                )
        except Exception as e:  # noqa: BLE001 - trace should stay alive
            recorder.record("debug_state_error", error_type=type(e).__name__, error=str(e)[:300])
            first_debug_error_at = first_debug_error_at or time.monotonic()
        if (
            stop_after_unreachable_sec > 0
            and first_debug_error_at is not None
            and time.monotonic() - first_debug_error_at >= stop_after_unreachable_sec
        ):
            recorder.record(
                "trace_auto_stop",
                reason="debug_state_unreachable",
                unreachable_sec=round(time.monotonic() - first_debug_error_at, 3),
            )
            stop.set()
            return
        await _sleep_or_stop(stop, interval_sec)


def _record_debug_state(
    recorder: TraceRecorder,
    state: dict[str, Any],
    *,
    seen_pushes: set[str],
    seen_showrunner_events: set[str],
) -> None:
    current = state.get("current") if isinstance(state.get("current"), dict) else {}
    recorder.record(
        "runway_sample",
        session_id=current.get("stream_id"),
        status=current.get("status"),
        runway_sec=current.get("runway_sec"),
        runway_clock_source=current.get("runway_clock_source"),
        producer_estimated_runway_sec=current.get("producer_estimated_runway_sec"),
        player_clock_ready=current.get("player_clock_ready"),
        player_clock_reason=current.get("player_clock_reason"),
        player_clock_age_ms=current.get("player_clock_age_ms"),
        player_clock_current_time_sec=current.get("player_clock_current_time_sec"),
        append_count=current.get("append_count"),
        hls_version=state.get("hls_version"),
    )

    for push in state.get("recent_pushes") or []:
        if not isinstance(push, dict):
            continue
        key = _stable_key(push)
        if key in seen_pushes:
            continue
        seen_pushes.add(key)
        recorder.record("m1_push", payload=push)

    for event in state.get("showrunner_events") or []:
        if not isinstance(event, dict):
            continue
        key = _stable_key(event)
        if key in seen_showrunner_events:
            continue
        seen_showrunner_events.add(key)
        recorder.record("showrunner_debug", payload=event)


def _build_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    runway = [e for e in events if e.get("kind") == "runway_sample"]
    word_batches = [e for e in events if e.get("kind") == "word_batch"]
    cues = [e for e in events if e.get("kind") == "cue_event"]
    pushes = [e for e in events if e.get("kind") == "m1_push"]
    showrunner_debug = [e for e in events if e.get("kind") == "showrunner_debug"]

    runway_values = [float(e["runway_sec"]) for e in runway if _is_number(e.get("runway_sec"))]
    player_age_values = [float(e["player_clock_age_ms"]) for e in runway if _is_number(e.get("player_clock_age_ms"))]
    browser_events = [_showrunner_record(e) for e in showrunner_debug]
    browser_events = [e for e in browser_events if e is not None]

    cue_to_browser_lags = _cue_to_browser_lags(cues, showrunner_debug)
    llm_latency_by_phase = _llm_latency_by_phase(showrunner_debug)
    return {
        "event_count": len(events),
        "duration_sec": round(events[-1]["t_sec"] - events[0]["t_sec"], 3) if len(events) >= 2 else 0.0,
        "streams": dict(Counter(e.get("stream") for e in events if e.get("stream"))),
        "runway": {
            "sample_count": len(runway),
            "source_counts": dict(Counter(str(e.get("runway_clock_source")) for e in runway)),
            "player_ready_counts": dict(Counter(str(e.get("player_clock_ready")) for e in runway)),
            "not_ready_reasons": dict(Counter(str(e.get("player_clock_reason")) for e in runway if e.get("player_clock_ready") is False)),
            "runway_sec": _distribution(runway_values),
            "player_clock_age_ms": _distribution(player_age_values),
            "player_clock_anomalies": _player_clock_anomalies(runway),
        },
        "words": {
            "batch_count": len(word_batches),
            "word_count": sum(int(e.get("word_count") or 0) for e in word_batches),
            "first_word": next((e.get("first_word") for e in word_batches if e.get("first_word")), None),
            "last_word": next((e.get("last_word") for e in reversed(word_batches) if e.get("last_word")), None),
        },
        "cues": {
            "count": len(cues),
            "ops": dict(Counter(str((e.get("cue") or {}).get("op") or "?") for e in cues)),
            "events": [
                {
                    "t_sec": e.get("t_sec"),
                    "at_wall_ms": e.get("at_wall_ms"),
                    "segment_id": ((e.get("payload") or {}).get("segment_id")),
                    "cue": e.get("cue"),
                }
                for e in cues
            ],
        },
        "showrunner": {
            "debug_event_count": len(showrunner_debug),
            "browser_action_count": sum(1 for e in browser_events if e.get("type") == "browser_action"),
            "browser_error_count": sum(1 for e in browser_events if e.get("type") == "error"),
            "llm_latency_sec": _distribution([v for values in llm_latency_by_phase.values() for v in values]),
            "llm_latency_by_phase_sec": {phase: _distribution(values) for phase, values in llm_latency_by_phase.items()},
            "cue_to_browser_lag_ms": _distribution(cue_to_browser_lags),
        },
        "pushes": {
            "count": len(pushes),
            "segments": [
                {
                    "t_sec": e.get("t_sec"),
                    "segment_id": (e.get("payload") or {}).get("segment_id"),
                    "runway_before_sec": (e.get("payload") or {}).get("runway_before_sec"),
                    "runway_after_sec": (e.get("payload") or {}).get("runway_after_sec"),
                    "runway_clock_source": (e.get("payload") or {}).get("runway_clock_source"),
                    "marker_count": (e.get("payload") or {}).get("marker_count"),
                }
                for e in pushes
            ],
        },
        "errors": _error_summary(events),
    }


def _llm_latency_by_phase(showrunner_debug: list[dict[str, Any]]) -> dict[str, list[float]]:
    by_phase: dict[str, list[float]] = {}
    for item in showrunner_debug:
        outer = item.get("payload") or {}
        if not isinstance(outer, dict) or outer.get("kind") != "llm_response":
            continue
        payload = outer.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        elapsed = payload.get("elapsed_sec")
        if not _is_number(elapsed):
            continue
        phase = str(payload.get("phase") or "unknown")
        by_phase.setdefault(phase, []).append(float(elapsed))
    return by_phase


def _player_clock_anomalies(runway: list[dict[str, Any]]) -> dict[str, Any]:
    samples = [
        e
        for e in runway
        if _is_number(e.get("player_clock_current_time_sec")) and _is_number(e.get("t_sec"))
    ]
    resets: list[dict[str, Any]] = []
    stall_runs: list[dict[str, Any]] = []
    stall_start: dict[str, Any] | None = None
    previous: dict[str, Any] | None = None

    for sample in samples:
        current_time = float(sample["player_clock_current_time_sec"])
        t_sec = float(sample["t_sec"])
        if previous is not None:
            previous_time = float(previous["player_clock_current_time_sec"])
            previous_t = float(previous["t_sec"])
            delta_current = current_time - previous_time
            if delta_current < -1.0:
                resets.append(
                    {
                        "t_sec": round(t_sec, 3),
                        "from_current_time_sec": round(previous_time, 3),
                        "to_current_time_sec": round(current_time, 3),
                        "jump_sec": round(delta_current, 3),
                    }
                )
            if abs(delta_current) <= 0.02 and (t_sec - previous_t) <= 1.0:
                if stall_start is None:
                    stall_start = {
                        "start_t_sec": previous_t,
                        "start_current_time_sec": previous_time,
                        "sample_count": 1,
                    }
                stall_start["sample_count"] = int(stall_start["sample_count"]) + 1
            elif stall_start is not None:
                duration = previous_t - float(stall_start["start_t_sec"])
                if duration >= 1.0:
                    stall_runs.append(
                        {
                            "start_t_sec": round(float(stall_start["start_t_sec"]), 3),
                            "end_t_sec": round(previous_t, 3),
                            "duration_sec": round(duration, 3),
                            "current_time_sec": round(float(stall_start["start_current_time_sec"]), 3),
                            "sample_count": int(stall_start["sample_count"]),
                        }
                    )
                stall_start = None
        previous = sample

    if stall_start is not None and previous is not None:
        duration = float(previous["t_sec"]) - float(stall_start["start_t_sec"])
        if duration >= 1.0:
            stall_runs.append(
                {
                    "start_t_sec": round(float(stall_start["start_t_sec"]), 3),
                    "end_t_sec": round(float(previous["t_sec"]), 3),
                    "duration_sec": round(duration, 3),
                    "current_time_sec": round(float(stall_start["start_current_time_sec"]), 3),
                    "sample_count": int(stall_start["sample_count"]),
                }
            )

    stall_durations = [float(item["duration_sec"]) for item in stall_runs]
    return {
        "reset_count": len(resets),
        "resets": resets[:10],
        "stall_run_count": len(stall_runs),
        "stall_duration_sec": _distribution(stall_durations),
        "stall_runs": stall_runs[:10],
    }


def _error_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [
        {
            "kind": e.get("kind"),
            "t_sec": e.get("t_sec"),
            "stream": e.get("stream"),
            "error": e.get("error") or e.get("status_code"),
        }
        for e in events
        if str(e.get("kind", "")).endswith("_error") or e.get("kind") == "sse_transport_error"
    ]
    return {
        "count": len(errors),
        "by_kind": dict(Counter(str(e.get("kind")) for e in errors)),
        "by_stream": dict(Counter(str(e.get("stream")) for e in errors if e.get("stream") is not None)),
        "first": errors[0] if errors else None,
        "last": errors[-1] if errors else None,
        "sample": errors[:20],
    }


def _showrunner_record(event: dict[str, Any]) -> dict[str, Any] | None:
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        return None
    item = payload.get("payload") or {}
    if not isinstance(item, dict):
        return None
    record = item.get("event")
    return record if isinstance(record, dict) else None


def _cue_to_browser_lags(cues: list[dict[str, Any]], showrunner_debug: list[dict[str, Any]]) -> list[float]:
    browser_items: list[dict[str, Any]] = []
    for item in showrunner_debug:
        outer = item.get("payload") or {}
        if not isinstance(outer, dict) or outer.get("kind") != "browser_event":
            continue
        record = ((outer.get("payload") or {}).get("event") or {})
        if not isinstance(record, dict) or record.get("type") not in {"browser_action", "error"}:
            continue
        browser_items.append({"at_wall_ms": outer.get("at_wall_ms"), "record": record})

    lags: list[float] = []
    for cue_event in cues:
        cue = cue_event.get("cue") or {}
        payload = cue_event.get("payload") or {}
        segment_id = payload.get("segment_id")
        op = cue.get("op")
        target = cue.get("target")
        cue_wall = cue_event.get("at_wall_ms")
        if not _is_number(cue_wall):
            continue
        for item in browser_items:
            record = item["record"]
            rec_payload = record.get("payload") or {}
            rec_cue = rec_payload.get("cue") or {}
            if record.get("segment_id") != segment_id:
                continue
            if rec_cue.get("op") != op:
                continue
            if target and rec_cue.get("target") != target:
                continue
            action_wall = item.get("at_wall_ms")
            if _is_number(action_wall):
                lags.append(float(action_wall) - float(cue_wall))
            break
    return lags


def _compact_word(word: Any) -> dict[str, Any] | None:
    if not isinstance(word, dict):
        return None
    return {
        "word": word.get("word"),
        "start": word.get("start"),
        "end": word.get("end"),
    }


def _parse_cue_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, str):
        return None
    parsed = _try_json(payload)
    return parsed if isinstance(parsed, dict) else None


def _try_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return None


def _stable_key(value: dict[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    sorted_values = sorted(values)
    return {
        "count": len(values),
        "min": round(sorted_values[0], 3),
        "max": round(sorted_values[-1], 3),
        "mean": round(statistics.mean(sorted_values), 3),
        "median": round(statistics.median(sorted_values), 3),
    }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=max(0.0, seconds))
    except asyncio.TimeoutError:
        return


async def _amain() -> int:
    args = _parser().parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out_dir) if args.out_dir else Path(f"/tmp/showrunner_e2e_trace_{stamp}")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_jsonl = out_dir / "timeline.jsonl"
    summary_path = out_dir / "summary.json"

    recorder = TraceRecorder(out_jsonl)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    timeout_task = None
    if args.duration_sec > 0:
        timeout_task = asyncio.create_task(_sleep_or_stop(stop, args.duration_sec))
        timeout_task.add_done_callback(lambda _task: stop.set())

    timeout = httpx.Timeout(connect=3.0, read=None, write=5.0, pool=5.0)
    async with httpx.AsyncClient(base_url=args.orchestrator.rstrip("/"), timeout=timeout) as client:
        tasks = [
            asyncio.create_task(
                _consume_sse(
                    client=client,
                    path="/control/sessions",
                    stream_name="sessions",
                    recorder=recorder,
                    stop=stop,
                    include_word_text=args.include_word_text,
                )
            ),
            asyncio.create_task(
                _consume_sse(
                    client=client,
                    path="/producer/session_clock",
                    stream_name="session_clock",
                    recorder=recorder,
                    stop=stop,
                    include_word_text=args.include_word_text,
                )
            ),
            asyncio.create_task(
                _consume_sse(
                    client=client,
                    path="/producer/words",
                    stream_name="words",
                    recorder=recorder,
                    stop=stop,
                    include_word_text=args.include_word_text,
                )
            ),
            asyncio.create_task(
                _consume_sse(
                    client=client,
                    path="/activity/segments",
                    stream_name="activity",
                    recorder=recorder,
                    stop=stop,
                    include_word_text=args.include_word_text,
                )
            ),
            asyncio.create_task(
                _poll_debug_state(
                    client=client,
                    recorder=recorder,
                    stop=stop,
                    interval_sec=max(0.05, args.poll_interval_sec),
                    stop_after_unreachable_sec=max(0.0, args.stop_after_unreachable_sec),
                )
            ),
        ]
        try:
            while not stop.is_set():
                await asyncio.sleep(0.1)
        except KeyboardInterrupt:
            stop.set()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if timeout_task is not None:
                timeout_task.cancel()
                await asyncio.gather(timeout_task, return_exceptions=True)

    summary = _build_summary(recorder.events)
    summary["out_dir"] = str(out_dir)
    summary["timeline"] = str(out_jsonl)
    summary["summary"] = str(summary_path)
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    recorder.close()
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
