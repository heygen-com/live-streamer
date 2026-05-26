"""Summaries for avatar wrapper media playback telemetry."""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import mean, median
from typing import Any, Iterable


@dataclass(frozen=True)
class MediaTelemetryConfig:
    stall_threshold_sec: float = 0.75
    clock_lag_bucket_sec: float = 0.1
    stall_bucket_sec: float = 0.25
    discontinuity_threshold_sec: float = 0.5


def summarize_media_samples(
    samples: Iterable[dict[str, Any]],
    *,
    config: MediaTelemetryConfig = MediaTelemetryConfig(),
) -> dict[str, Any]:
    rows = [row for row in samples if isinstance(row, dict)]
    video_rows = [_normalize_sample(row) for row in rows if _is_number(row.get("current_time_sec"))]
    video_rows = [row for row in video_rows if row is not None]

    if not video_rows:
        return {
            "sample_count": len(rows),
            "video_sample_count": 0,
            "duration_wall_sec": 0.0,
            "media_advanced_sec": 0.0,
            "clock_lag_sec": {},
            "stalls": _empty_stall_summary(),
            "buffer_sec": {},
            "events": _event_counts(rows),
            "frames": {},
            "continuous": False,
            "reason": "no_video_samples",
        }

    clock_rows, discontinuities = _media_clock_rows(
        video_rows,
        discontinuity_threshold_sec=config.discontinuity_threshold_sec,
    )
    first = clock_rows[0]
    last = clock_rows[-1]
    duration_wall = max(0.0, last["wall_elapsed_sec"] - first["wall_elapsed_sec"])
    media_advanced = max(0.0, last["media_elapsed_sec"] - first["media_elapsed_sec"])

    lag_values = [
        max(0.0, (row["wall_elapsed_sec"] - first["wall_elapsed_sec"]) - (row["media_elapsed_sec"] - first["media_elapsed_sec"]))
        for row in clock_rows
    ]
    buffer_values = [row["buffer_ahead_sec"] for row in clock_rows if row["buffer_ahead_sec"] is not None]
    stall_episodes = _stall_episodes(clock_rows, threshold_sec=config.stall_threshold_sec)

    decoded_delta, dropped_delta = _frame_deltas(clock_rows)
    total_stall_sec = sum(item["duration_sec"] for item in stall_episodes)
    continuous = (
        duration_wall > 0
        and total_stall_sec <= max(config.stall_threshold_sec, duration_wall * 0.02)
        and len(stall_episodes) <= 1
        and len(discontinuities) == 0
    )

    return {
        "sample_count": len(rows),
        "video_sample_count": len(video_rows),
        "duration_wall_sec": _round(duration_wall),
        "media_advanced_sec": _round(media_advanced),
        "playback_rate_observed": _round(media_advanced / duration_wall) if duration_wall > 0 else None,
        "clock_lag_sec": _distribution(lag_values, bucket_sec=config.clock_lag_bucket_sec),
        "stalls": {
            **_distribution([item["duration_sec"] for item in stall_episodes], bucket_sec=config.stall_bucket_sec),
            "count": len(stall_episodes),
            "total_sec": _round(total_stall_sec),
            "episodes": stall_episodes,
            "ratio": _round(total_stall_sec / duration_wall) if duration_wall > 0 else None,
        },
        "buffer_sec": _distribution(buffer_values, bucket_sec=0.5),
        "discontinuities": {
            "count": len(discontinuities),
            "events": discontinuities,
        },
        "events": _event_counts(rows),
        "frames": {
            "decoded_delta": decoded_delta,
            "dropped_delta": dropped_delta,
            "drop_ratio": _round(dropped_delta / decoded_delta) if decoded_delta and decoded_delta > 0 else None,
        },
        "continuous": continuous,
        "reason": "ok" if continuous else "stall_drift_or_discontinuity_detected",
    }


def summarize_marker_log(lines: Iterable[str]) -> dict[str, Any]:
    import json

    markers = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            markers.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue

    drift_values = [
        float(item["marker_alignment_drift_ms"])
        for item in markers
        if _is_number(item.get("marker_alignment_drift_ms"))
    ]
    paths: dict[str, int] = {}
    for item in markers:
        path = str(item.get("fire_path") or "unknown")
        paths[path] = paths.get(path, 0) + 1

    return {
        "marker_count": len(markers),
        "drift_ms": _distribution(drift_values, bucket_sec=10.0),
        "fire_paths": dict(sorted(paths.items())),
    }


def _normalize_sample(row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return {
            "wall_elapsed_sec": float(row.get("wall_elapsed_sec")),
            "current_time_sec": float(row.get("current_time_sec")),
            "paused": bool(row.get("paused")),
            "ready_state": int(row.get("ready_state") or 0),
            "buffer_ahead_sec": _optional_float(row.get("buffer_ahead_sec")),
            "decoded_frames": _optional_int(row.get("decoded_frames")),
            "dropped_frames": _optional_int(row.get("dropped_frames")),
        }
    except (TypeError, ValueError):
        return None


def _media_clock_rows(
    rows: list[dict[str, Any]],
    *,
    discontinuity_threshold_sec: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert local video.currentTime samples into a monotonic observed clock.

    HLS players can reload a live playlist and make video.currentTime jump
    backward. For continuity stats that is a discontinuity, not negative
    playback time. We keep local current_time_sec for diagnostics, but lag and
    playback rate use accumulated positive media progress.
    """

    if not rows:
        return [], []

    clock_rows: list[dict[str, Any]] = []
    discontinuities: list[dict[str, Any]] = []
    media_elapsed = 0.0
    last_ct = rows[0]["current_time_sec"]

    for index, row in enumerate(rows):
        ct = row["current_time_sec"]
        discontinuity = False
        if index > 0:
            delta = ct - last_ct
            if delta < -abs(discontinuity_threshold_sec):
                discontinuity = True
                discontinuities.append(
                    {
                        "wall_sec": _round(row["wall_elapsed_sec"]),
                        "from_current_time_sec": _round(last_ct),
                        "to_current_time_sec": _round(ct),
                        "backward_jump_sec": _round(abs(delta)),
                    }
                )
            elif delta > 0:
                media_elapsed += delta
        last_ct = ct
        clock_rows.append({**row, "media_elapsed_sec": media_elapsed, "discontinuity": discontinuity})

    return clock_rows, discontinuities


def _stall_episodes(rows: list[dict[str, Any]], *, threshold_sec: float) -> list[dict[str, Any]]:
    episodes: list[dict[str, Any]] = []
    start_wall: float | None = None
    start_media: float | None = None
    last_wall: float | None = None
    last_media: float | None = None

    for row in rows:
        wall = row["wall_elapsed_sec"]
        media = row.get("media_elapsed_sec", row["current_time_sec"])
        paused = row["paused"]
        advancing = last_media is not None and media > last_media + 0.05
        discontinuity = bool(row.get("discontinuity"))

        if paused or advancing or discontinuity:
            if start_wall is not None and last_wall is not None and last_media is not None:
                _maybe_append_stall(
                    episodes,
                    start_wall=start_wall,
                    end_wall=last_wall,
                    start_media=start_media,
                    end_media=last_media,
                    threshold_sec=threshold_sec,
                )
            start_wall = None
            start_media = None
        elif last_media is not None:
            if start_wall is None:
                start_wall = last_wall
                start_media = last_media

        last_wall = wall
        last_media = media

    if start_wall is not None and last_wall is not None and last_media is not None:
        _maybe_append_stall(
            episodes,
            start_wall=start_wall,
            end_wall=last_wall,
            start_media=start_media,
            end_media=last_media,
            threshold_sec=threshold_sec,
        )
    return episodes


def _maybe_append_stall(
    episodes: list[dict[str, Any]],
    *,
    start_wall: float,
    end_wall: float,
    start_media: float | None,
    end_media: float,
    threshold_sec: float,
) -> None:
    duration = max(0.0, end_wall - start_wall)
    if duration < threshold_sec:
        return
    episodes.append(
        {
            "start_wall_sec": _round(start_wall),
            "end_wall_sec": _round(end_wall),
            "duration_sec": _round(duration),
            "start_media_sec": _round(start_media) if start_media is not None else None,
            "end_media_sec": _round(end_media),
        }
    )


def _distribution(values: list[float], *, bucket_sec: float) -> dict[str, Any]:
    clean = [float(v) for v in values if math.isfinite(float(v))]
    if not clean:
        return {
            "count": 0,
            "mean": None,
            "median": None,
            "p95": None,
            "max": None,
            "mode_bucket": None,
        }
    ordered = sorted(clean)
    return {
        "count": len(clean),
        "mean": _round(mean(clean)),
        "median": _round(median(clean)),
        "p95": _round(_percentile(ordered, 0.95)),
        "max": _round(max(clean)),
        "mode_bucket": _mode_bucket(clean, bucket_sec=bucket_sec),
    }


def _mode_bucket(values: list[float], *, bucket_sec: float) -> dict[str, Any] | None:
    if not values:
        return None
    bucket_sec = max(float(bucket_sec), 0.000001)
    counts: dict[float, int] = {}
    for value in values:
        bucket = round(round(value / bucket_sec) * bucket_sec, 6)
        counts[bucket] = counts.get(bucket, 0) + 1
    bucket, count = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    return {"bucket": _round(bucket), "count": count, "bucket_size": bucket_sec}


def _percentile(ordered: list[float], q: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    idx = (len(ordered) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[int(idx)]
    weight = idx - lo
    return ordered[lo] * (1 - weight) + ordered[hi] * weight


def _frame_deltas(rows: list[dict[str, Any]]) -> tuple[int | None, int | None]:
    decoded = [row["decoded_frames"] for row in rows if row["decoded_frames"] is not None]
    dropped = [row["dropped_frames"] for row in rows if row["dropped_frames"] is not None]
    decoded_delta = decoded[-1] - decoded[0] if len(decoded) >= 2 else None
    dropped_delta = dropped[-1] - dropped[0] if len(dropped) >= 2 else None
    return decoded_delta, dropped_delta


def _event_counts(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        event = row.get("event")
        if not event:
            continue
        event_name = str(event)
        counts[event_name] = counts.get(event_name, 0) + 1
    return dict(sorted(counts.items()))


def _empty_stall_summary() -> dict[str, Any]:
    return {
        "count": 0,
        "total_sec": 0.0,
        "mean": None,
        "median": None,
        "p95": None,
        "max": None,
        "mode_bucket": None,
        "episodes": [],
        "ratio": None,
    }


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_number(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _round(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)
