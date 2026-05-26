"""Probe whether HeyGen text_stream idle timeout is effectively disabled.

This creates one real Avatar Realtime text_stream session, waits for it to
reach `streaming`, then intentionally sends no more text for a configured
window. If the session completes with `end_reason=idle_timeout` before that
window, the account/space has not been granted a long idle timeout yet.

Usage, from `stream_orchestrator/`:

    uv run python -m tools.probe_idle_timeout --min-survival-sec 90

The tool prints JSON and cleans up with `final=true` when the session is still
alive at the end. It never prints API keys or signed HLS URLs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from stream_orchestrator import config as config_module
from stream_orchestrator.client import ApiClient, ApiError, SessionStatus, TransientError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=None, help="Path to stream_orchestrator config.toml")
    parser.add_argument("--min-survival-sec", type=float, default=90.0, help="Required streaming lifetime without extra text")
    parser.add_argument("--bootstrap-timeout-sec", type=float, default=180.0, help="Time to wait for status=streaming")
    parser.add_argument("--poll-sec", type=float, default=2.0, help="Status poll interval during idle observation")
    parser.add_argument(
        "--seed-text",
        default=None,
        help="Optional seed text override. Defaults to config.toml seed_text.",
    )
    return parser


async def _wait_for_streaming(
    client: ApiClient,
    stream_id: str,
    *,
    timeout_sec: float,
    poll_sec: float,
) -> SessionStatus:
    deadline = time.monotonic() + timeout_sec
    last_status: SessionStatus | None = None
    while time.monotonic() < deadline:
        last_status = await client.get_session_status(stream_id)
        if last_status.status == "streaming" and last_status.hls_url:
            return last_status
        if last_status.status in {"completed", "error"}:
            return last_status
        await asyncio.sleep(poll_sec)
    if last_status is None:
        raise TimeoutError(f"Session {stream_id} had no status response within {timeout_sec:.1f}s")
    raise TimeoutError(
        f"Session {stream_id} did not reach streaming within {timeout_sec:.1f}s "
        f"(last_status={last_status.status}, end_reason={last_status.end_reason!r})"
    )


async def _observe_without_text(
    client: ApiClient,
    stream_id: str,
    *,
    min_survival_sec: float,
    poll_sec: float,
) -> tuple[bool, str, SessionStatus]:
    started = time.monotonic()
    last_status = await client.get_session_status(stream_id)
    while time.monotonic() - started < min_survival_sec:
        last_status = await client.get_session_status(stream_id)
        if last_status.status == "completed":
            reason = last_status.end_reason or "completed"
            return False, reason, last_status
        if last_status.status == "error":
            return False, last_status.error_message or "error", last_status
        await asyncio.sleep(poll_sec)
    return True, "survived_minimum_without_idle_timeout", last_status


async def _amain() -> int:
    args = _parser().parse_args()
    project_root = Path(__file__).resolve().parents[1]
    load_dotenv(project_root / ".env", override=False)
    cfg = config_module.load(args.config)
    seed_text = args.seed_text if args.seed_text is not None else cfg.seed_text

    stream_id: str | None = None
    final_cleanup: dict[str, Any] = {"attempted": False}
    started_at = time.monotonic()
    output: dict[str, Any]

    async with ApiClient(cfg.api_base_url, cfg.api_key) as client:
        try:
            stream_id = await client.create_text_stream_session(
                avatar_id=cfg.avatar_id,
                voice_id=cfg.voice_id,
                seed_text=seed_text,
            )
            bootstrap = await _wait_for_streaming(
                client,
                stream_id,
                timeout_sec=float(args.bootstrap_timeout_sec),
                poll_sec=max(0.25, min(float(args.poll_sec), 5.0)),
            )
            if bootstrap.status != "streaming":
                output = {
                    "ok": False,
                    "stream_id": stream_id,
                    "phase": "bootstrap",
                    "reason": bootstrap.end_reason or bootstrap.error_message or bootstrap.status,
                    "status": bootstrap.status,
                    "elapsed_sec": round(time.monotonic() - started_at, 2),
                    "hls_url_set": bootstrap.hls_url is not None,
                }
                return_code = 1
            else:
                survived, reason, final_status = await _observe_without_text(
                    client,
                    stream_id,
                    min_survival_sec=float(args.min_survival_sec),
                    poll_sec=max(0.25, float(args.poll_sec)),
                )
                output = {
                    "ok": survived,
                    "stream_id": stream_id,
                    "phase": "idle_observation",
                    "reason": reason,
                    "status": final_status.status,
                    "end_reason": final_status.end_reason,
                    "min_survival_sec": float(args.min_survival_sec),
                    "elapsed_sec": round(time.monotonic() - started_at, 2),
                    "hls_url_set": final_status.hls_url is not None,
                }
                return_code = 0 if survived else 1
        except (ApiError, TransientError, TimeoutError) as e:
            output = {
                "ok": False,
                "stream_id": stream_id,
                "phase": "exception",
                "reason": f"{type(e).__name__}: {str(e)[:300]}",
                "elapsed_sec": round(time.monotonic() - started_at, 2),
            }
            return_code = 1
        finally:
            if stream_id is not None:
                final_cleanup["attempted"] = True
                try:
                    await client.append_text_delta(stream_id, "", final=True)
                    final_cleanup["final_sent"] = True
                except Exception as e:  # noqa: BLE001 - cleanup best effort, report plainly
                    final_cleanup["final_sent"] = False
                    final_cleanup["final_error"] = f"{type(e).__name__}: {str(e)[:200]}"
                    try:
                        final_cleanup["cancelled"] = await client.cancel_session(stream_id)
                    except Exception as cancel_error:  # noqa: BLE001
                        final_cleanup["cancel_error"] = f"{type(cancel_error).__name__}: {str(cancel_error)[:200]}"

    output["cleanup"] = final_cleanup
    print(json.dumps(output, indent=2))
    return return_code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
