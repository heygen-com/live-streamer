"""Measure avatar wrapper media continuity from the real <video> element."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from showrunner.media_telemetry import MediaTelemetryConfig, summarize_media_samples


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8765/?debug=1", help="Avatar wrapper URL to monitor")
    parser.add_argument("--duration-sec", type=float, default=120.0)
    parser.add_argument("--sample-interval-ms", type=int, default=250)
    parser.add_argument("--stall-threshold-sec", type=float, default=0.75)
    parser.add_argument("--out-jsonl", default="/tmp/showrunner_media_samples.jsonl")
    parser.add_argument("--summary", default="/tmp/showrunner_media_summary.json")
    parser.add_argument("--headed", action="store_true", help="Show the monitored avatar wrapper browser")
    parser.add_argument(
        "--browser-channel",
        default=os.environ.get("SHOWRUNNER_MEDIA_BROWSER_CHANNEL", "auto"),
        help="'auto' uses Google Chrome for headed runs and bundled Chromium for headless tests.",
    )
    parser.add_argument("--viewport-width", type=int, default=640)
    parser.add_argument("--viewport-height", type=int, default=360)
    parser.add_argument(
        "--clock-mode",
        choices=("off", "primary"),
        default=os.environ.get("SHOWRUNNER_MEDIA_CLOCK_MODE", "off"),
        help="Wrapper clock-anchor mode. Use off for side monitors; use primary only when this is the only avatar player.",
    )
    return parser


def _resolve_browser_channel(value: str | None, *, headed: bool) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"", "none", "bundled", "chromium"}:
        return None
    if normalized == "auto":
        return "chrome" if headed else None
    return value.strip()


def _with_clock_mode(url: str, clock_mode: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("clock", clock_mode)
    if query["clock"] == "primary":
        query.setdefault("player_id", "media-monitor")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


async def _amain() -> int:
    args = _parser().parse_args()
    out_jsonl = Path(args.out_jsonl)
    summary_path = Path(args.summary)
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright

    samples: list[dict[str, Any]] = []
    started = time.monotonic()
    browser_channel = _resolve_browser_channel(args.browser_channel, headed=args.headed)
    url = _with_clock_mode(args.url, args.clock_mode)
    stop_requested = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_requested.set)
        except NotImplementedError:  # pragma: no cover - Windows fallback
            pass

    async with async_playwright() as pw:
        launch_kwargs: dict[str, Any] = {
            "headless": not args.headed,
            "args": [
                "--autoplay-policy=no-user-gesture-required",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--window-position=40,40",
                f"--window-size={args.viewport_width},{args.viewport_height}",
            ],
        }
        if browser_channel:
            launch_kwargs["channel"] = browser_channel
        browser = await pw.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            viewport={"width": int(args.viewport_width), "height": int(args.viewport_height)}
        )
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        await page.evaluate(_INSTALL_TELEMETRY_SCRIPT)

        with out_jsonl.open("w", encoding="utf-8") as f:
            while time.monotonic() - started < args.duration_sec and not stop_requested.is_set():
                wall_elapsed = time.monotonic() - started
                try:
                    sample = await page.evaluate(_SAMPLE_SCRIPT)
                    sample["wall_elapsed_sec"] = wall_elapsed
                except Exception as e:  # noqa: BLE001 - preserve in raw telemetry
                    sample = {
                        "event": "sample_error",
                        "wall_elapsed_sec": wall_elapsed,
                        "error_type": type(e).__name__,
                        "error": str(e)[:300],
                    }
                samples.append(sample)
                f.write(json.dumps(sample, sort_keys=True) + "\n")
                f.flush()
                if sample.get("error_type") == "TargetClosedError":
                    break
                await asyncio.sleep(max(0.05, args.sample_interval_ms / 1000))

        await browser.close()

    summary = summarize_media_samples(
        samples,
        config=MediaTelemetryConfig(stall_threshold_sec=max(0.0, args.stall_threshold_sec)),
    )
    summary.update(
        {
            "url": url,
            "out_jsonl": str(out_jsonl),
            "summary": str(summary_path),
            "headed": args.headed,
            "browser_channel": browser_channel or "bundled-chromium",
            "sample_interval_ms": args.sample_interval_ms,
            "clock_mode": args.clock_mode,
            "stop_requested": stop_requested.is_set(),
        }
    )
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary.get("video_sample_count", 0) > 0 else 1


_INSTALL_TELEMETRY_SCRIPT = """
() => {
  const video = document.querySelector('video');
  window.__showrunnerMediaEvents = [];
  window.__showrunnerMediaStartedAt = performance.now();
  function record(eventName) {
    window.__showrunnerMediaEvents.push({
      event: eventName,
      atMs: performance.now() - window.__showrunnerMediaStartedAt,
      currentTime: video && Number.isFinite(video.currentTime) ? video.currentTime : null,
      readyState: video ? video.readyState : null,
      paused: video ? video.paused : null,
    });
    if (window.__showrunnerMediaEvents.length > 5000) {
      window.__showrunnerMediaEvents.splice(0, window.__showrunnerMediaEvents.length - 5000);
    }
  }
  if (!video) {
    record('no_video_element');
    return;
  }
  video.muted = true;
  video.volume = 0;
  for (const eventName of ['loadstart', 'loadedmetadata', 'canplay', 'playing', 'waiting', 'stalled', 'suspend', 'error', 'ended', 'pause']) {
    video.addEventListener(eventName, () => record(eventName));
  }
  video.play().catch((err) => record('play_error:' + (err && err.name ? err.name : 'unknown')));
  record('telemetry_installed');
}
"""


_SAMPLE_SCRIPT = """
() => {
  const video = document.querySelector('video');
  const nowMs = performance.now() - (window.__showrunnerMediaStartedAt || performance.now());
  const events = (window.__showrunnerMediaEvents || []).splice(0);
  function bufferedRanges() {
    if (!video || !video.buffered) return [];
    const out = [];
    for (let i = 0; i < video.buffered.length; i++) {
      out.push({start: video.buffered.start(i), end: video.buffered.end(i)});
    }
    return out;
  }
  function bufferAhead(ranges, currentTime) {
    if (!Number.isFinite(currentTime)) return null;
    let best = 0;
    for (const range of ranges) {
      if (range.end >= currentTime && range.start <= currentTime + 0.05) {
        best = Math.max(best, range.end - currentTime);
      }
    }
    return best;
  }
  if (!video) {
    return {event: 'no_video_element', page_ms: nowMs, drained_events: events};
  }
  const ranges = bufferedRanges();
  const quality = typeof video.getVideoPlaybackQuality === 'function' ? video.getVideoPlaybackQuality() : null;
  const currentTime = Number.isFinite(video.currentTime) ? video.currentTime : null;
  return {
    event: events.length ? 'media_events' : 'sample',
    page_ms: nowMs,
    drained_events: events,
    current_time_sec: currentTime,
    duration_sec: Number.isFinite(video.duration) ? video.duration : null,
    paused: video.paused,
    ended: video.ended,
    ready_state: video.readyState,
    network_state: video.networkState,
    playback_rate: video.playbackRate,
    muted: video.muted,
    buffer_ranges: ranges,
    buffer_ahead_sec: bufferAhead(ranges, currentTime),
    decoded_frames: quality ? quality.totalVideoFrames : null,
    dropped_frames: quality ? quality.droppedVideoFrames : null,
    video_width: video.videoWidth || null,
    video_height: video.videoHeight || null,
    error_code: video.error ? video.error.code : null,
    error_message: video.error ? video.error.message : null,
  };
}
"""


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
