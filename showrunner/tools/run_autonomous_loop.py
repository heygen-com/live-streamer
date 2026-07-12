"""Run the multi-scene autonomous browser-streamer loop against Module 1."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _load_env_from_neighbors() -> None:
    """Fall back to sibling-module .env files when the showrunner shell
    doesn't have ANTHROPIC_API_KEY exported. The showrunner deliberately
    doesn't own its own secrets; it borrows from the modules that already
    have keys provisioned. Existing env vars always win.
    """
    candidates = (
        _REPO_ROOT / ".env",  # canonical single root .env (preferred); per-package below are legacy fallbacks
        _REPO_ROOT / "showrunner" / ".env",
        _REPO_ROOT / "script_producer" / ".env",
        _REPO_ROOT / "stream_orchestrator" / ".env",
    )
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_from_neighbors()

from script_producer.word_tracker import WordTracker

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig
from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.buffer_policy import BufferPolicy
from showrunner.commit_queue import CommitQueue, PlannedSegment
from showrunner.cue_log import CueLog
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.idle_wander import IdleWander
from showrunner.llm_response_log import LLMResponseLog
from showrunner.browser_director import BrowserDirector, DirectorPolicy
from showrunner.llm_scene_planner import AnthropicSceneClient, FailoverScenePlanner, LLMScenePlanner
# NOTE: `produce_episode` is imported lazily inside `_build_episode_producer`
# so the layout tests (which exercise the helper) don't pull Playwright /
# Anthropic at module-load time.
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.safe_fallback import ViewportSafeFallbackSceneClient
from showrunner.scripted_show import demo_surface_uri  # noqa: F401 - kept for explicit fall-back use
from showrunner.sse_client import subscribe_segments
from tools.run_autonomous_scene import FakeSceneClient

import httpx


_LAYOUT_PRESETS = {
    "obs-1080p": (1920, 1080),
    "obs-720p": (1280, 720),
    "laptop-16x9": (1728, 972),
    "custom": (1280, 720),
}


class ShowrunnerDebugSink:
    """Best-effort local bridge into Module 1's /debug page."""

    def __init__(self, base_url: str):
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(connect=1.0, read=1.5, write=1.5, pool=1.0),
        )
        self._tasks: set[asyncio.Task] = set()

    async def post(self, kind: str, payload: dict[str, Any]) -> None:
        try:
            await self._client.post(
                "/debug/showrunner_event",
                json={"kind": kind, "payload": payload, "at_wall_ms": int(time.time() * 1000)},
            )
        except Exception:
            # Debug is operator aid only. Never let it affect the stream.
            return

    def post_nowait(self, kind: str, payload: dict[str, Any]) -> None:
        try:
            task = asyncio.create_task(self.post(kind, payload))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self._client.aclose()


class DebugSceneClient:
    """Wrap an LLM client and mirror sanitized request/response to /debug."""

    def __init__(self, *, inner, sink: ShowrunnerDebugSink, llm_log=None):
        self._inner = inner
        self._sink = sink
        self._counter = 0
        # Optional durable JSONL sink for raw LLM responses (6-day forensics).
        self._llm_log = llm_log

    def _record_raw(self, *, kind: str, raw: str) -> None:
        if self._llm_log is None:
            return
        try:
            self._llm_log.append(kind=kind, raw=raw)
        except Exception:  # noqa: BLE001 - logging must never crash a call
            pass

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        self._counter += 1
        request_id = f"llm-{int(time.time() * 1000)}-{self._counter}"
        phase = "scout" if "You choose the next safe public page" in system else "scene"
        await self._sink.post(
            "llm_request",
            {
                "request_id": request_id,
                "phase": phase,
                "system": system,
                "system_chars": len(system),
                "messages": _sanitize_claude_messages(messages),
                "messages_count": len(messages),
            },
        )
        started = time.monotonic()
        try:
            raw = await self._inner.complete(system=system, messages=messages)
        except Exception as e:
            await self._sink.post(
                "llm_error",
                {
                    "request_id": request_id,
                    "phase": phase,
                    "elapsed_sec": round(time.monotonic() - started, 3),
                    "error_type": type(e).__name__,
                    "error": str(e),
                },
            )
            raise
        await self._sink.post(
            "llm_response",
            {
                "request_id": request_id,
                "phase": phase,
                "elapsed_sec": round(time.monotonic() - started, 3),
                "raw_response": raw,
                "response_chars": len(raw),
            },
        )
        self._record_raw(kind=phase, raw=raw)
        return raw

    async def complete_stream(self, *, system: str, messages: list[dict[str, Any]]):
        """Mirror the streaming LLM call to /debug as a series of events:
        llm_request_stream (open), llm_response_stream_delta (per chunk -
        sampled to avoid flooding), llm_response_stream (close + full raw),
        llm_error (on failure). Without this, episode-mode authoring is
        invisible to /debug; reactive mode keeps full visibility via
        `complete` above."""
        self._counter += 1
        request_id = f"llm-stream-{int(time.time() * 1000)}-{self._counter}"
        phase = "episode_author"  # only streaming caller is the episode author
        await self._sink.post(
            "llm_request_stream",
            {
                "request_id": request_id,
                "phase": phase,
                "system": system,
                "system_chars": len(system),
                "messages": _sanitize_claude_messages(messages),
                "messages_count": len(messages),
            },
        )
        started = time.monotonic()
        first_delta_at: float | None = None
        chunks: list[str] = []
        chunk_count = 0
        try:
            async for delta in self._inner.complete_stream(system=system, messages=messages):
                if first_delta_at is None:
                    first_delta_at = time.monotonic()
                    # First-byte time is the key streaming metric - log it
                    # once, prominently. Subsequent deltas don't get a
                    # per-delta debug post (would flood /debug).
                    await self._sink.post(
                        "llm_response_stream_first_delta",
                        {
                            "request_id": request_id,
                            "phase": phase,
                            "first_delta_sec": round(first_delta_at - started, 3),
                            "delta_chars": len(delta),
                        },
                    )
                chunks.append(delta)
                chunk_count += 1
                yield delta
        except Exception as e:
            await self._sink.post(
                "llm_error",
                {
                    "request_id": request_id,
                    "phase": phase,
                    "elapsed_sec": round(time.monotonic() - started, 3),
                    "first_delta_sec": (
                        round(first_delta_at - started, 3) if first_delta_at else None
                    ),
                    "chunks_so_far": chunk_count,
                    "chars_so_far": sum(len(c) for c in chunks),
                    "error_type": type(e).__name__,
                    "error": str(e),
                },
            )
            raise
        finally:
            # Durable raw record ALWAYS - even when the consumer stops
            # iterating early (parse_episode_stream stops at the JSON's closing
            # brace, so this generator is closed via GeneratorExit before the
            # post-loop below runs). `_record_raw` is a SYNC file append, safe
            # in a finally during GeneratorExit (no await). Without this the
            # episode-author streams never reached llm_responses.jsonl -
            # 2026-05-31: only the non-streaming transition "scene" responses
            # were persisted.
            self._record_raw(kind=phase, raw="".join(chunks))
        # Stream closed normally - post the close event with the full
        # accumulated response (same shape as `llm_response` for the
        # non-streaming path, so /debug renderers can treat them
        # uniformly). Best-effort /debug mirror; skipped on early-close.
        raw = "".join(chunks)
        await self._sink.post(
            "llm_response_stream",
            {
                "request_id": request_id,
                "phase": phase,
                "elapsed_sec": round(time.monotonic() - started, 3),
                "first_delta_sec": (
                    round(first_delta_at - started, 3) if first_delta_at else None
                ),
                "chunks": chunk_count,
                "raw_response": raw,
                "response_chars": len(raw),
            },
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _sanitize_claude_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for message in messages:
        next_message = dict(message)
        content = next_message.get("content")
        if isinstance(content, list):
            next_message["content"] = [_sanitize_claude_block(block) for block in content]
        sanitized.append(next_message)
    return sanitized


def _sanitize_claude_block(block: Any) -> Any:
    if not isinstance(block, dict):
        return block
    if block.get("type") != "image":
        return block
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    data = source.get("data")
    return {
        "type": "image",
        "source": {
            "type": source.get("type"),
            "media_type": source.get("media_type"),
            "data_chars": len(data) if isinstance(data, str) else None,
            "data": "<redacted base64 image>",
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument(
        "--initial-url",
        default="https://github.com/trending",
        help="URL to scout before the first plan. Default points at a real public page so the "
        "LLM has something concrete to browse. Pass file:// or a local URL for offline development.",
    )
    parser.add_argument("--fallback-url", default="https://docs.github.com", help="Safe fallback URL on blockers")
    # Was `/tmp/showrunner_autonomous_loop.sqlite` until 2026-05-29. That
    # path gets wiped on macOS reboot, defeating the event log's purpose
    # as durable timeline memory across restarts. Default now lives next
    # to chat_queue.sqlite + verdicts.sqlite under the project's state/
    # directory so it survives reboots and an operator who pre-creates
    # state/ once is set up for life.
    parser.add_argument(
        "--event-log",
        default=str(Path(__file__).resolve().parent.parent.parent / "state" / "event_log.sqlite"),
        help="SQLite event-log path",
    )
    # Was /tmp/... until 2026-07-11 - /tmp is wiped on reboot, losing the
    # cue-alignment forensic trail (marker_alignment_drift_ms). Now in state/
    # next to event_log.sqlite, so _archive_run_artifact gives it the same
    # per-run archival + retention.
    parser.add_argument(
        "--marker-log",
        default=str(Path(__file__).resolve().parent.parent.parent / "state" / "markers.jsonl"),
        help="WordTracker marker JSONL path",
    )
    parser.add_argument("--screenshot", default="/tmp/showrunner_autonomous_loop.png", help="Final screenshot path")
    parser.add_argument("--max-scenes", type=int, default=3, help="Stop cleanly after this many completed scenes (0 for unbounded)")
    parser.add_argument("--timeout-sec", type=float, default=600.0, help="Hard wall-clock cap on the whole loop")
    parser.add_argument("--real-llm", action="store_true", help="Call Anthropic for the planner; fall back to fake on errors")
    parser.add_argument("--no-llm-fallback", action="store_true", help="Fail instead of using the deterministic fallback scene")
    parser.add_argument(
        "--episode-mode",
        action="store_true",
        default=os.environ.get("SHOWRUNNER_EPISODE_MODE", "").lower() in ("1", "true", "yes"),
        help="Episode v2: serve a pre-grounded episode (capture+1 author call+ground) for the seed repo, "
             "falling back to the reactive planner. Requires --real-llm AND --scout-navigation-mode shadow_preflight.",
    )
    parser.add_argument(
        "--episode-reading-beat",
        action="store_true",
        default=os.environ.get("SHOWRUNNER_EPISODE_READING_BEAT", "").lower() in ("1", "true", "yes"),
        help="Prepend a short 'reading beat' to each episode: the avatar navigates to the repo and the "
             "cursor visibly READS down the page top (read_scan) over a brief murmur before the claim "
             "scene reacts. Opt-in for soak; no effect outside --episode-mode. Env: SHOWRUNNER_EPISODE_READING_BEAT.",
    )
    parser.add_argument(
        "--episode-seed-url",
        default=os.environ.get("SHOWRUNNER_EPISODE_SEED_URL", ""),
        help="Episode v2 v1-scope seed repo to roast in episode mode (e.g. https://github.com/owner/name). "
             "Empty disables episode production. Consumed once when the chat queue is empty (Plan 5).",
    )
    parser.add_argument(
        "--chat-queue-db",
        default=os.environ.get("CHAT_QUEUE_DB", ""),
        help="Path to the chat_ingester SQLite queue. When set, viewer-submitted repos drive the show "
             "(chat-first → seed → reactive filler). Empty disables chat ingestion.",
    )
    parser.add_argument(
        "--verdicts-db",
        default=os.environ.get("VERDICTS_DB", ""),
        help="Plan 7: path to the durable verdict store (repo_scores) backing the leaderboard "
             "OBS overlay. Constructed only when episode production is active. "
             "Default: <repo_root>/state/verdicts.sqlite (matches the orchestrator reader). "
             "Env: VERDICTS_DB.",
    )
    parser.add_argument(
        "--autonomous-trending-on-empty",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=None,
        help="when chat is empty + seed used, navigate to github.com/trending and pick a fresh repo. "
             "Default: ON when --episode-mode, OFF otherwise. Env: SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY.",
    )
    parser.add_argument(
        "--callback-on-duplicates",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=None,
        help="when a chat row submits a repo already in ShowLedger.recent(), collapse into a callback "
             "acknowledgement instead of re-roasting. Default: ON when --episode-mode, OFF otherwise. "
             "Env: SHOWRUNNER_CALLBACK_ON_DUPLICATES.",
    )
    parser.add_argument(
        "--slop-source-first",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=os.environ.get("SHOWRUNNER_SLOP_SOURCE_FIRST", "").lower() in ("1", "true", "yes"),
        help="Force the autonomous slop source (GitHub repo-search slop finder) AHEAD of the trending "
             "ladder for this run, so the show roasts a slop repo immediately instead of waiting for "
             "trending to drain. Default OFF - slop stays the fallback BELOW trending. "
             "Env: SHOWRUNNER_SLOP_SOURCE_FIRST=true.",
    )
    parser.add_argument(
        "--chat-reactor",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=os.environ.get("SHOWRUNNER_CHAT_REACTOR", "true").lower() in ("1", "true", "yes"),
        help="2026-05-29 v2: mid-scene chat reactor. DEFAULTS ON. Watches the unified "
             "chat_events stream (URL drops + chatter), calls the LLM on every tick "
             "with bridge context (last spoken + next queued narration), inserts a "
             "no-cue reaction scene when the LLM chooses to react. No-ops when "
             "chat_event_buffer or episode_client isn't wired. Disable with "
             "--chat-reactor=false or SHOWRUNNER_CHAT_REACTOR=false.",
    )
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument(
        "--layout-preset",
        choices=tuple(_LAYOUT_PRESETS),
        default=os.environ.get("SHOWRUNNER_LAYOUT_PRESET", "obs-1080p"),
        help="Browser viewport preset. obs-1080p is the Twitch/OBS default.",
    )
    parser.add_argument("--viewport-width", type=int, default=None, help="Override viewport width; pairs with --layout-preset custom.")
    parser.add_argument("--viewport-height", type=int, default=None, help="Override viewport height; pairs with --layout-preset custom.")
    parser.add_argument("--fullscreen", action="store_true", help="Launch headed and maximize Chrome to fill the OS screen.")
    parser.add_argument(
        "--emulated-viewport",
        action="store_true",
        help="Deprecated alias. Fixed OBS viewport is now the default for headed live runs.",
    )
    parser.add_argument(
        "--native-viewport",
        action="store_true",
        help="Use Chrome's native OS window viewport instead of the fixed OBS viewport. Useful for manual debugging only.",
    )
    parser.add_argument(
        "--browser-channel",
        default=os.environ.get("SHOWRUNNER_BROWSER_CHANNEL", "auto"),
        help="'auto' uses Google Chrome for headed/fullscreen runs and bundled Chromium for headless tests.",
    )
    parser.add_argument(
        "--browser-user-data-dir",
        default=os.environ.get("SHOWRUNNER_BROWSER_USER_DATA_DIR"),
        help="Optional dedicated Chrome profile directory for persisted logins/cookies. Do not point this at your main Chrome profile.",
    )
    parser.add_argument("--cursor-speed-scale", type=float, default=1.0, help="Cursor sleep multiplier; lower is faster, higher is slower.")
    parser.add_argument("--scroll-step-px", type=int, default=180, help="Wheel pixels per smooth-scroll step.")
    parser.add_argument("--scroll-step-delay-ms", type=int, default=45, help="Delay between smooth-scroll wheel steps.")
    parser.add_argument("--scroll-settle-ms", type=int, default=160, help="Post-scroll settle delay before the next cue.")
    parser.add_argument(
        "--autonomy-mode",
        choices=("focused", "curious", "free"),
        default=os.environ.get("SHOWRUNNER_AUTONOMY_MODE", "curious"),
        help="How much freedom the avatar has to pick safe public-web side quests.",
    )
    parser.add_argument(
        "--show-goal",
        default=os.environ.get(
            "SHOWRUNNER_SHOW_GOAL",
            "Run a live public-web critique show. Review and rate concrete software artifacts - GitHub repos, READMEs, docs, landing pages, and demos - with evidence-first humor and one useful repair note.",
        ),
        help="High-level show direction passed to the planner.",
    )
    parser.add_argument(
        "--heygen-push-below-sec",
        type=float,
        default=float(os.environ.get("SHOWRUNNER_HEYGEN_PUSH_BELOW_SEC", "30")),
        help="Append the next committed segment when estimated HeyGen runway is at/below this many seconds (low-water).",
    )
    parser.add_argument(
        "--heygen-push-above-sec",
        type=float,
        default=float(os.environ.get("SHOWRUNNER_HEYGEN_PUSH_ABOVE_SEC", "55")),
        help="High-water cap: NEVER push when the player-clock runway (real buffered audio) is at/above "
             "this many seconds, even under force (only a session-finalize push is exempt). The band "
             "[push-below, push-above] is the buffer tuning knob; raise toward 60 if freeze-prone.",
    )
    parser.add_argument(
        "--push-poll-interval-sec",
        type=float,
        default=float(os.environ.get("SHOWRUNNER_PUSH_POLL_INTERVAL_SEC", "0.5")),
        help="How often to re-check runway while waiting to push a prepared segment.",
    )
    parser.add_argument(
        "--min-inter-push-sec",
        type=float,
        default=float(os.environ.get("SHOWRUNNER_MIN_INTER_PUSH_SEC", "0.0")),
        help="Minimum seconds between successive HeyGen appends. 0 = no pacing "
             "(reactive default). Set to ~3 for episode mode to mimic reactive's "
             "natural drip cadence and avoid burst-then-silence to HeyGen.",
    )
    parser.add_argument(
        "--max-in-flight-scenes",
        type=int,
        default=int(os.environ.get("SHOWRUNNER_MAX_IN_FLIGHT_SCENES", "2")),
        help="Maximum pushed-but-unresolved browser scenes. Keeps failed browser sync from creating stale speech backlog.",
    )
    parser.add_argument(
        "--one-shot-planner",
        action="store_true",
        help="Disable scout->observe->author planning and use the older single planner call.",
    )
    parser.add_argument(
        "--scout-navigation-mode",
        choices=("shadow_preflight", "timed_handoff", "immediate_observe"),
        default=os.environ.get("SHOWRUNNER_SCOUT_NAVIGATION_MODE", "shadow_preflight"),
        help=(
            "How scout-selected URLs affect the OBS-visible browser. "
            "shadow_preflight loads and screenshots the URL in a hidden browser first; "
            "timed_handoff keeps Chrome still until a spoken navigate cue fires; "
            "immediate_observe navigates before narration so Claude can author from the destination page."
        ),
    )
    parser.add_argument("--compact-every", type=int, default=2, help="Compact memory after every N completed scenes")
    parser.add_argument(
        "--public-interactive-hosts",
        default=os.environ.get("SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS", ""),
        help=(
            "Comma-separated list of public demo/homepage hosts where the avatar may click "
            "benign onboarding/UI buttons (NEXT/GOT IT/CLOSE/DON'T SHOW AGAIN/SKIP/CONTINUE/etc.) "
            "even though the host is YELLOW-tier. Subdomain matching is automatic ("
            "'foo.com' allows 'demo.foo.com'). type/press/hotkey remain GREEN-only on these hosts. "
            "Empty by default; opt in per-domain when a show needs to actually inspect a demo "
            "behind an onboarding modal. Env override: SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS."
        ),
    )
    parser.add_argument(
        "--lock-to-host",
        default=os.environ.get("SHOWRUNNER_LOCK_TO_HOST", ""),
        help=(
            "Comma-separated hard host lock for the show. When non-empty, the director "
            "rejects ANY navigate/new_tab/google_search/scout-handoff with a target outside "
            "the listed hosts (exact or subdomain match). Independent of --public-interactive-hosts: "
            "this controls WHERE the avatar can be; that controls what clicks are allowed on YELLOW. "
            "Default for v1 is 'github.com' (set in scripts/03-run-autonomous-show.sh). "
            "Empty disables the lock. Env override: SHOWRUNNER_LOCK_TO_HOST."
        ),
    )
    # IdleWander is ON by default - a live avatar must never have a
    # still screen, so the background gesture worker runs throughout
    # the show, gated only by the executor's mouse lock so real cues
    # always win. `--no-idle-wander` opts out (tests / dev / debug).
    parser.add_argument("--idle-wander", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-idle-wander", action="store_true", help="Disable background idle gestures between planned cues. Off by default; gestures normally run continuously.")
    parser.add_argument(
        "--no-vision",
        action="store_true",
        help="Disable the per-scene page screenshot sent to the LLM. Saves ~$0.003/scene; the LLM has to plan blind from text alone.",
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


def _resolve_viewport(args: argparse.Namespace) -> tuple[int, int]:
    preset_width, preset_height = _LAYOUT_PRESETS.get(args.layout_preset, _LAYOUT_PRESETS["obs-1080p"])
    width = int(args.viewport_width or preset_width)
    height = int(args.viewport_height or preset_height)
    return max(640, width), max(360, height)


def _resolve_log_path(env_value: str | None, *default_parts: str) -> str:
    """Resolve a log/state path against the REPO ROOT, not the process CWD.

    The run script `cd`s into `showrunner/` before launching, so an env value
    like `SHOWRUNNER_LLM_LOG=logs/live-run/llm_responses.jsonl` (relative)
    previously landed under `showrunner/logs/...` instead of the project
    `logs/...` (2026-05-31). A relative env path is now resolved against the
    repo root; an absolute env path is honored as-is; no env → the default.
    """
    if env_value:
        p = Path(env_value)
        return str(p if p.is_absolute() else (_REPO_ROOT / p))
    return str(_REPO_ROOT.joinpath(*default_parts))


def _archive_run_artifact(path: Path, *, keep_days: float = 30.0, keep_max: int = 1200) -> None:
    """Archive (don't delete) a run artifact and its SQLite sidecars so a
    restart preserves the prior run's forensic trail. Renames
    `event_log.sqlite` → `event_log-<ms>.sqlite` and prunes archives older
    than `keep_days` (2026-07-11: was keep=20 ≈ 18 h - a month of the richest
    forensic data was collected then deleted; 30 d is the retention the
    observability layer queries against). `keep_max` is a runaway backstop.
    SQLite files are WAL-checkpointed first so the archive is a single
    self-contained .sqlite (the 4 MB -wal sidecar folds in - ~5× smaller).
    Falls back to a plain unlink only if the rename fails (boot still needs
    a clean file)."""
    if not path.exists():
        return
    if path.suffix == ".sqlite":
        try:
            conn = sqlite3.connect(str(path))
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
        except sqlite3.Error:
            pass  # archive with sidecars instead
    stamp = int(time.time() * 1000)
    archived = path.with_name(f"{path.stem}-{stamp}{path.suffix}")
    sidecars = ("", "-wal", "-shm")
    try:
        for sfx in sidecars:
            src = path.with_name(path.name + sfx) if sfx else path
            if src.exists():
                dst = archived.with_name(archived.name + sfx) if sfx else archived
                src.rename(dst)
    except OSError as e:
        logging.getLogger("showrunner.run_autonomous_loop").warning(
            "run_artifact.archive_failed path=%s error=%s", path, str(e)[:160]
        )
        try:
            path.unlink()
        except OSError:
            pass
        return
    try:
        cutoff_ms = (time.time() - keep_days * 86400.0) * 1000.0
        archives = sorted(path.parent.glob(f"{path.stem}-*{path.suffix}"))

        def _stamp_ms(p: Path) -> float:
            try:
                return float(p.stem.rsplit("-", 1)[1])
            except (IndexError, ValueError):
                return 0.0  # unparseable → treated as oldest, pruned first

        expired = [a for a in archives if _stamp_ms(a) < cutoff_ms]
        over_cap = archives[: max(0, len(archives) - keep_max)]
        for old in {*expired, *over_cap}:
            for sfx in sidecars:
                comp = old.with_name(old.name + sfx) if sfx else old
                try:
                    comp.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _parse_host_list(raw: str | None) -> frozenset[str]:
    """Parse a CLI/env comma-separated host list into a normalized frozenset.

    Whitespace and surrounding `www.` are stripped. Empty / missing
    returns an empty frozenset. Used for both `--public-interactive-hosts`
    and `--lock-to-host`; semantics of empty differs by caller
    (public-interactive empty = no allowlist; lock empty = no lock).
    """
    if not raw:
        return frozenset()
    hosts: set[str] = set()
    for entry in raw.split(","):
        host = entry.strip().lower()
        if not host:
            continue
        if host.startswith("www."):
            host = host[len("www."):]
        hosts.add(host)
    return frozenset(hosts)


# Backwards-compat alias; older tests pin the old name.
_parse_public_interactive_hosts = _parse_host_list


def _resolve_use_native_viewport(args: argparse.Namespace, *, headed: bool) -> bool:
    """Live runs default to fixed OBS page dimensions, even in headed Chrome.

    The previous native headed default let macOS fullscreen decide the page
    viewport, producing non-16:9 screenshots such as 1700x1342. That breaks
    both the LLM's screenshot input and OBS composition assumptions.
    """
    if not headed:
        return False
    return bool(getattr(args, "native_viewport", False))


def _parse_bool(value) -> bool:
    """Coerce CLI/env strings into booleans. Accepts true/false/1/0/yes/no/on/off."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_autonomous_trending_on_empty(args: argparse.Namespace) -> bool:
    """CLI flag → env var → default-ON-when-episode-mode."""
    if args.autonomous_trending_on_empty is not None:
        return bool(args.autonomous_trending_on_empty)
    env = os.environ.get("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY")
    if env is not None:
        return _parse_bool(env)
    return bool(getattr(args, "episode_mode", False))


def _resolve_callback_on_duplicates(args: argparse.Namespace) -> bool:
    """CLI flag → env var → default-ON-when-episode-mode."""
    if args.callback_on_duplicates is not None:
        return bool(args.callback_on_duplicates)
    env = os.environ.get("SHOWRUNNER_CALLBACK_ON_DUPLICATES")
    if env is not None:
        return _parse_bool(env)
    return bool(getattr(args, "episode_mode", False))


def _resolve_chat_queue_db(args: argparse.Namespace) -> str:
    """The chat queue DB path. CLI flag wins over the CHAT_QUEUE_DB env (the
    parser default already folds the env in). Empty string ⇒ no chat queue
    (the loop runs without chat seeding)."""
    return (getattr(args, "chat_queue_db", "") or "").strip()


def _resolve_verdicts_db(args: argparse.Namespace) -> str:
    """Plan 7 verdict store path. CLI flag > VERDICTS_DB env > default
    `<repo_root>/state/verdicts.sqlite` (matches the orchestrator's
    leaderboard reader default at stream_orchestrator/http_server.py)."""
    flag = (getattr(args, "verdicts_db", "") or "").strip()
    if flag:
        return flag
    env = os.environ.get("VERDICTS_DB", "").strip()
    if env:
        return env
    from pathlib import Path
    return str(Path(__file__).resolve().parent.parent.parent / "state" / "verdicts.sqlite")


def _build_episode_producer(*, preflight_executor, client, on_blocked=None):
    """Bind `produce_episode` to the hidden executor + LLM client.

    The returned callable accepts a `memory=` kwarg that the loop's
    `_compile_next_episode` fills from `ShowLedger.render()` (Plan 6).
    Default empty so old call sites / tests still work. `on_blocked(reason,
    url)` fires when the captured page is a rate-limit / bot-challenge /
    error page (skipped).

    Returns None when episode production is not possible (either the hidden
    preflight executor is missing - there's no browser to capture with - or
    no LLM client was built). None ⇒ the loop runs reactive even when
    `--episode-mode` is set."""
    if preflight_executor is None or client is None:
        return None

    async def _producer(
        url: str, *, memory: str = "", chat_messages=None, submitter: str | None = None,
    ):
        # Imported lazily to keep the layout-tests light (they don't need
        # to load Playwright / Anthropic at import time).
        from showrunner.episode_pipeline import produce_episode

        return await produce_episode(
            url, hidden_executor=preflight_executor, client=client,
            memory=memory, chat_messages=chat_messages, submitter=submitter,
            on_blocked=on_blocked,
        )

    return _producer


def _build_episode_producer_stream(*, preflight_executor, client, on_blocked=None):
    """Bind `produce_episode_stream` to the hidden executor + LLM client.

    Returns an async-generator callable `(url, *, memory, submitter) ->
    AsyncIterator` that the loop iterates as scenes arrive. Returns None
    when the prerequisites are missing - same rule as
    `_build_episode_producer`. `on_blocked(reason, url)` fires when the
    captured page is a rate-limit / bot-challenge / error page (skipped)."""
    if preflight_executor is None or client is None:
        return None

    def _producer_stream(
        url: str, *, memory: str = "", chat_messages=None, submitter: str | None = None,
    ):
        # Imported lazily - `produce_episode_stream` pulls in `author_episode_stream`
        # which pulls in `AnthropicSceneClient.complete_stream`, which the layout
        # tests don't need.
        from showrunner.episode_pipeline import produce_episode_stream

        # Returns the async generator directly; the loop does `async for` over it.
        return produce_episode_stream(
            url, hidden_executor=preflight_executor, client=client,
            memory=memory, chat_messages=chat_messages, submitter=submitter,
            on_blocked=on_blocked,
        )

    return _producer_stream


def _png_size(path: Path) -> dict[str, int] | None:
    try:
        with path.open("rb") as f:
            header = f.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width, height = struct.unpack(">II", header[16:24])
    return {"width": int(width), "height": int(height)}


def _resolve_show_goal(args: argparse.Namespace) -> str:
    base = " ".join(str(args.show_goal or "").split())
    mode = args.autonomy_mode
    if mode == "focused":
        suffix = (
            "Stay close to that focus. Side quests are allowed only when they directly clarify the page on screen."
        )
    elif mode == "free":
        suffix = (
            "You may choose any safe public, read-only web destination that would be interesting to viewers. "
            "Still ground every spoken claim in the current page, screenshot, or a page you have actually opened."
        )
    else:
        suffix = (
            "Be curious. You may compare sources, open a related tab, or follow a promising public link when it improves the show. "
            "Do not drift into pages the viewer cannot understand from the visible browser state."
        )
    return f"{base} {suffix}".strip()


async def _amain() -> int:
    args = _parser().parse_args()
    # Stream progress to stderr so the operator sees what's happening
    # instead of staring at a blank terminal for 30s while Chromium boots
    # and the planner makes its first LLM call.
    # UTC with full date (2026-07-11: was date-less local %H:%M:%S, which made
    # correlating with M1's UTC log require manual date/timezone reconstruction).
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=os.environ.get("SHOWRUNNER_LOG_LEVEL", "INFO"),
        format="%(asctime)s.%(msecs)03dZ %(name)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stderr,
    )
    # Quiet down noisy third-party libs at INFO level
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    event_log_path = Path(args.event_log)
    marker_log_path = Path(args.marker_log)
    screenshot_path = Path(args.screenshot)
    debug_sink = ShowrunnerDebugSink(args.orchestrator)
    # 6-day discipline: a restart must NOT destroy the prior run's forensic
    # trail. Archive the previous event/marker logs (timestamped) instead of
    # deleting them, keeping a bounded number of archives so disk stays sane.
    for path in (event_log_path, marker_log_path):
        _archive_run_artifact(path)

    # Durable raw-LLM JSONL: every scout/scene/episode response on disk for
    # post-hoc voice review and parse-failure forensics. Env-overridable.
    llm_log = LLMResponseLog(
        _resolve_log_path(os.environ.get("SHOWRUNNER_LLM_LOG"), "logs", "live-run", "llm_responses.jsonl")
    )

    # Restart ledger: record this boot and alert if launchd is crash-looping
    # us (≥3 boots in 5 min). Notifier here is stateless config (Slack/Discord
    # webhook from env, missing = stderr only), so building it early is cheap.
    try:
        from showrunner.notify import Notifier as _BootNotifier
        from showrunner.restart_ledger import RestartLedger
        _restart_ledger = RestartLedger(
            _resolve_log_path(os.environ.get("SHOWRUNNER_RESTART_LEDGER"), "state", "restart_ledger.json")
        )
        _restart_ledger.record_boot(notifier=_BootNotifier.from_env())
    except Exception as e:  # noqa: BLE001 - ledger must never block startup
        logging.getLogger("showrunner.run_autonomous_loop").warning(
            "restart_ledger.boot_failed error=%s", str(e)[:160]
        )

    event_log = EventLog(event_log_path)
    event_log.open()
    show_id = f"autonomous-loop-{int(time.time() * 1000)}"
    # Durable conversation log (append-only JSONL): what the avatar said and
    # what chat said, across the whole run. Best-effort; survives bad lines.
    try:
        from showrunner.show_conversation import ShowConversation
        show_conversation = ShowConversation(
            _resolve_log_path(os.environ.get("SHOWRUNNER_CONVERSATION_LOG"), "logs", "live-run", "show_conversation.jsonl"),
            session_id=show_id,
            session_meta={"show_id": show_id},
        )
    except Exception as e:  # noqa: BLE001 - conversation log must not block startup
        logging.getLogger("showrunner.run_autonomous_loop").warning(
            "show_conversation.init_failed error=%s", str(e)[:160]
        )
        show_conversation = None
    public_interactive_hosts = _parse_host_list(
        getattr(args, "public_interactive_hosts", "")
    )
    locked_hosts = _parse_host_list(getattr(args, "lock_to_host", ""))
    event_log.append(
        StreamEvent(
            type=EventType.SHOW_STARTED,
            segment_id=show_id,
            payload={
                "mode": "autonomous_loop",
                "real_llm": args.real_llm,
                "max_scenes": args.max_scenes,
                "layout_preset": args.layout_preset,
                "autonomy_mode": args.autonomy_mode,
                "public_interactive_hosts": sorted(public_interactive_hosts),
                "locked_hosts": sorted(locked_hosts),
            },
        )
    )
    await debug_sink.post(
        "loop_config",
        {
            "show_id": show_id,
            "real_llm": args.real_llm,
            "max_scenes": args.max_scenes,
            "timeout_sec": args.timeout_sec,
            "layout_preset": args.layout_preset,
            "autonomy_mode": args.autonomy_mode,
            "heygen_push_below_sec": max(0.0, args.heygen_push_below_sec),
            "push_poll_interval_sec": max(0.1, args.push_poll_interval_sec),
            "max_in_flight_scenes": max(1, args.max_in_flight_scenes),
            "vision_enabled": not args.no_vision,
            "two_phase_planning": not args.one_shot_planner,
            "scout_navigation_mode": args.scout_navigation_mode,
            # 3c: public demo/homepage hosts opted into benign onboarding
            # clicks. Empty by default. Surfaces in the trace so a
            # consumer can confirm exactly which hosts were permitted
            # for this run.
            "public_interactive_hosts": sorted(public_interactive_hosts),
            # 3d-1: hard host lock for the run. Default 'github.com'
            # per scripts/03-run-autonomous-show.sh. Empty disables
            # the lock (legacy / non-GitHub showrunner).
            "locked_hosts": sorted(locked_hosts),
        },
    )

    async def on_speech_segment_abandoned(segment_id: str, reason: str, details: dict) -> None:
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id=segment_id,
                payload={
                    "source": "word_tracker",
                    "kind": "speech_tracking_abandoned",
                    "reason": reason,
                    **details,
                },
            )
        )

    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=args.orchestrator, marker_events_log_path=marker_log_path),
        persistence=None,
        on_segment_abandoned=on_speech_segment_abandoned,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")
    started_at = time.monotonic()
    report = None
    final_viewport: dict[str, int] | None = None
    screenshot_size: dict[str, int] | None = None

    try:
        headed = args.headed or args.fullscreen
        browser_channel = _resolve_browser_channel(args.browser_channel, headed=headed)
        viewport_w, viewport_h = _resolve_viewport(args)
        use_native_viewport = _resolve_use_native_viewport(args, headed=headed)
        show_goal = _resolve_show_goal(args)
        preflight_executor = None
        if args.scout_navigation_mode == "shadow_preflight":
            preflight_executor = BrowserExecutor(
                BrowserExecutorConfig(
                    headless=True,
                    browser_channel=None,
                    viewport_width=viewport_w,
                    viewport_height=viewport_h,
                    use_native_viewport=False,
                    # Finite - timeout=0 is INFINITE in Playwright and hangs the
                    # loop on a stuck action (see BrowserExecutorConfig comment).
                    nav_timeout_ms=30_000,
                    action_timeout_ms=8_000,
                    cursor_speed_scale=args.cursor_speed_scale,
                    scroll_step_px=args.scroll_step_px,
                    scroll_step_delay_ms=args.scroll_step_delay_ms,
                    scroll_settle_ms=args.scroll_settle_ms,
                )
            )
        async with BrowserExecutor(
            BrowserExecutorConfig(
                headless=not headed,
                browser_channel=browser_channel,
                viewport_width=viewport_w,
                viewport_height=viewport_h,
                use_native_viewport=use_native_viewport,
                start_maximized=args.fullscreen,
                user_data_dir=args.browser_user_data_dir,
                cursor_speed_scale=args.cursor_speed_scale,
                scroll_step_px=args.scroll_step_px,
                scroll_step_delay_ms=args.scroll_step_delay_ms,
                scroll_settle_ms=args.scroll_settle_ms,
                # Episode v2: episode `point` cues smooth-scroll their target to
                # center (the "point-first auto-scroll" model). OFF for reactive.
                point_autoscroll=args.episode_mode,
            )
        ) as executor:
            await executor.execute(BrowserCue(op="navigate", target=args.initial_url))

            # Build a single director instance with the public-interactive
            # host allowlist (3c) and share it between primary + fallback
            # planners. Both planners need the same allowlist so the
            # fallback can also author benign-UI clicks on whitelisted
            # demo hosts. Default empty set → no behavior change unless
            # the operator opts in via flag or SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS.
            director = BrowserDirector(
                policy=DirectorPolicy(
                    public_interactive_hosts=public_interactive_hosts,
                    locked_hosts=locked_hosts,
                )
            )
            # CostCap (daily Anthropic token budget) + Notifier (where the
            # 80%/100% alerts go). Both opt-in via env - when no cap is
            # configured, `should_block()` always returns False and the
            # client behaves exactly as before. Build them ONCE at startup
            # and share across reactive + episode + transition LLM clients
            # so the counter stays consistent.
            from showrunner.cost_cap import CostCap
            from showrunner.notify import Notifier
            _notifier = Notifier.from_env()
            cost_cap = CostCap.from_env(notifier=_notifier)
            if cost_cap.daily_token_cap > 0:
                logging.getLogger("showrunner.run_autonomous_loop").info(
                    "cost_cap_enabled daily_token_cap=%s state_path=%s",
                    cost_cap.daily_token_cap, cost_cap.state_path,
                )

            if args.real_llm:
                _reactive_inner = AnthropicSceneClient.from_env()
                _reactive_inner.cost_cap = cost_cap
                primary = LLMScenePlanner(
                    client=DebugSceneClient(inner=_reactive_inner, sink=debug_sink, llm_log=llm_log),
                    director=director,
                )
                fallback = LLMScenePlanner(
                    client=DebugSceneClient(inner=ViewportSafeFallbackSceneClient(), sink=debug_sink, llm_log=llm_log),
                    director=director,
                )
                planner = primary if args.no_llm_fallback else FailoverScenePlanner(primary=primary, fallback=fallback)
            else:
                planner = LLMScenePlanner(
                    client=DebugSceneClient(inner=FakeSceneClient(url=args.initial_url), sink=debug_sink, llm_log=llm_log),
                    director=director,
                )

            cue_log = CueLog(
                Path(__file__).resolve().parent.parent.parent / "state" / "observability.sqlite"
            )
            pipeline = BrowserPipeline(
                executor=executor,
                event_log=event_log,
                on_debug_event=lambda event: debug_sink.post_nowait("browser_event", {"event": event.to_record()}),
                cue_log=cue_log,
            )

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=args.orchestrator):
                    await pipeline.handle_event(event)

            browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")
            # ON by default - `--no-idle-wander` is the only opt-out.
            # See parser.add_argument block above for the rationale.
            idle_wander = None if args.no_idle_wander else IdleWander(executor=executor)
            if idle_wander is not None:
                idle_wander.start()

            async def on_segment_pushed(segment: PlannedSegment) -> None:
                markers_json = segment.compiled.markers_json()
                try:
                    cue_log.record_authored(segment.segment_id, markers_json)
                except Exception:  # noqa: BLE001 - observability never blocks arming
                    pass
                await word_tracker.set_active_segment(
                    segment_id=segment.segment_id,
                    stripped_text=segment.compiled.word_tracking_text,
                    markers_json=markers_json,
                    repo_url=None,
                )

            episode_client = None  # bound before the try so finally can always close it
            chat_queue = None      # same - close it in finally
            verdict_store = None   # Plan 7 - same; close it in finally
            try:
                async with ProducerClient(base_url=args.orchestrator) as producer:
                    policy = BufferPolicy(
                        heygen_push_below_sec=max(0.0, args.heygen_push_below_sec),
                        heygen_target_high_sec=max(
                            args.heygen_push_below_sec + 1.0, args.heygen_push_above_sec
                        ),
                    )
                    runtime = ShowrunnerRuntime(
                        queue=CommitQueue(event_log=event_log, policy=policy),
                        producer=producer,
                        policy=policy,
                        on_segment_pushed=on_segment_pushed,
                    )
                    # Episode v2: build the episode producer (capture + 1 author
                    # call + ground) ONLY when episode mode is requested AND its
                    # prerequisites are met. Otherwise the loop runs reactive
                    # (episode_producer=None makes the loop's episode branch a
                    # no-op even if config.episode_mode is True).
                    episode_producer = None
                    episode_producer_stream = None
                    episode_client = None
                    if args.episode_mode:
                        if not args.real_llm or preflight_executor is None:
                            logging.getLogger("showrunner.run_autonomous_loop").warning(
                                "episode_mode requested but disabled: real_llm=%s shadow_preflight=%s "
                                "(needs --real-llm AND --scout-navigation-mode shadow_preflight); running reactive",
                                args.real_llm, preflight_executor is not None,
                            )
                        else:
                            # The reactive scene planner's max_tokens default is ~900
                            # (one scene). Episode authoring produces 5-7 scenes +
                            # cue_intents + verdict in one JSON object - easily 3-5k
                            # tokens. Bump it for the author client only; otherwise
                            # the response truncates mid-string and parse fails
                            # (verified live: 20s call, "Unterminated string" error,
                            # episode silently falls back to reactive). Override via
                            # SHOWRUNNER_EPISODE_MAX_TOKENS.
                            _author_inner = AnthropicSceneClient.from_env()
                            # Share the same CostCap so reactive + episode +
                            # transition calls all bill against one daily
                            # counter.
                            _author_inner.cost_cap = cost_cap
                            _author_inner.max_tokens = int(
                                os.environ.get("SHOWRUNNER_EPISODE_MAX_TOKENS", "8000")
                            )
                            # AUTHOR-ONLY model override (2026-06-04). Episode
                            # authoring carries the full SHOW_VOICE persona - a
                            # no-mercy-roast + HARD cursing directive that fights a
                            # model's default politeness/safety bias. The base
                            # model (Sonnet) under-complies: measured ~0.6
                            # curses/episode against a 4-8 requirement, and a
                            # fair/clever "balanced review" tone instead of the
                            # brief's roast. A stronger model follows the directive
                            # far more faithfully. Point ONLY the author here;
                            # cheap reactive/transition/chat calls stay on
                            # SHOWRUNNER_LLM_MODEL. DEFAULT IS OPUS (2026-06-04) so
                            # the roast quality works with ZERO env setup; drop to
                            # SHOWRUNNER_EPISODE_MODEL=claude-sonnet-4-6 only if cost
                            # ever matters more than the bite. The author runs once
                            # per episode (~once/60-90s), so Opus here is far cheaper
                            # than putting the high-frequency reactive calls on it.
                            _author_inner.model = os.environ.get(
                                "SHOWRUNNER_EPISODE_MODEL", "claude-opus-4-8"
                            )
                            # AUTHOR-ONLY temperature (2026-06-04). DEFAULT IS
                            # UNSET (None => the param is OMITTED from the API
                            # call): Opus 4.8 - the default author model above -
                            # DEPRECATES `temperature` and returns HTTP 400 if it's
                            # sent (verified live 2026-06-04: 12 author + 13
                            # transition calls died with "`temperature` is
                            # deprecated"). Omitting it lets Opus author cleanly and
                            # isolates the model swap (no temperature change to
                            # confound it). Set SHOWRUNNER_EPISODE_TEMPERATURE only
                            # on a model that still accepts it (e.g. Sonnet) for a
                            # freshness dial.
                            _episode_temp = os.environ.get("SHOWRUNNER_EPISODE_TEMPERATURE")
                            _author_inner.temperature = (
                                float(_episode_temp) if _episode_temp else None
                            )
                            # Web search (2026-06-03) - AUTHOR ONLY (never the
                            # reactive client above), default OFF. When set >0 the
                            # author may verify fresh facts (does a model/lib the
                            # repo names actually exist?) instead of roasting from
                            # its stale training cutoff. Adds first-delta latency
                            # (search runs before the JSON), so keep N small.
                            _author_inner.web_search_max_uses = int(
                                os.environ.get("SHOWRUNNER_AUTHOR_WEB_SEARCH_MAX_USES", "0")
                            )
                            # max_tokens=8000 means the author can generate for
                            # 30-60s; the reactive 30s timeout fires mid-response
                            # → APITimeoutError (verified live: 92s elapsed = 3x
                            # 30s retries). Give the author more time, and DON'T
                            # retry a long timeout (reactive fallback is right
                            # there). Override via SHOWRUNNER_EPISODE_TIMEOUT_SEC.
                            _author_inner.timeout_sec = float(
                                os.environ.get("SHOWRUNNER_EPISODE_TIMEOUT_SEC", "120")
                            )
                            _author_inner.max_retries = int(
                                os.environ.get("SHOWRUNNER_EPISODE_MAX_RETRIES", "0")
                            )
                            episode_client = DebugSceneClient(inner=_author_inner, sink=debug_sink, llm_log=llm_log)

                            # Blocked-page alert (2026-06-04): when capture lands a
                            # rate-limit / Cloudflare / error page (not a repo), the
                            # producer skips authoring AND calls this so a multi-day
                            # hands-off run gets a webhook instead of silently
                            # narrating a broken page. Best-effort + rate-limited by
                            # the Notifier; never raises into the producer.
                            def _on_page_blocked(reason: str, blocked_url: str) -> None:
                                if _notifier is None:
                                    return
                                try:
                                    from showrunner.notify import Severity
                                    _notifier.alert(
                                        kind="page_blocked",
                                        title="Repo Roast: blocked page captured",
                                        body=(
                                            f"Captured a {reason} page instead of a repo; "
                                            f"skipped authoring and fell back to safe content. "
                                            f"GitHub may be rate-limiting/challenging us. url={blocked_url}"
                                        ),
                                        severity=Severity.ERROR,
                                        fields={"reason": reason, "url": blocked_url},
                                    )
                                except Exception:  # noqa: BLE001 - alerting must never crash the show
                                    pass

                            episode_producer = _build_episode_producer(
                                preflight_executor=preflight_executor, client=episode_client,
                                on_blocked=_on_page_blocked,
                            )
                            # Streaming producer (the default for episode mode). Cuts
                            # time-to-first-spoken-word from ~46s to ~12-15s by
                            # grounding + pushing scene 1 while scenes 2..N are still
                            # being authored. The non-streaming `episode_producer`
                            # stays passed in for compatibility - the loop picks
                            # streaming when both are present.
                            episode_producer_stream = _build_episode_producer_stream(
                                preflight_executor=preflight_executor, client=episode_client,
                                on_blocked=_on_page_blocked,
                            )

                    # Plan 5: chat-queue reader. When --chat-queue-db points at
                    # the chat_ingester's SQLite file, viewer-submitted repos
                    # drive the show. Empty path ⇒ None ⇒ no chat (preserves
                    # the reactive-only path exactly).
                    chat_db = _resolve_chat_queue_db(args)
                    chat_vibe_buffer = None
                    chat_event_buffer = None
                    if chat_db:
                        from showrunner.chat_request_queue import ChatEventBuffer, ChatRequestQueue, ChatVibeBuffer

                        chat_queue = ChatRequestQueue(chat_db)
                        chat_queue.open()
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "chat_queue_opened db=%s", chat_db,
                        )
                        # 2026-05-28: chat-vibe buffer reads the SAME SQLite
                        # file (parallel `chat_vibe` table). When set, the
                        # autonomous loop flushes it before each new episode
                        # compile and surfaces a one-word audience mood to
                        # the next author payload. Opened eagerly so a missing
                        # table at boot logs cleanly (the buffer's flush
                        # handles "no such table" by returning empty).
                        chat_vibe_buffer = ChatVibeBuffer(chat_db)
                        chat_vibe_buffer.open()
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "chat_vibe_buffer_opened db=%s", chat_db,
                        )
                        # 2026-05-29: unified chat_events buffer - the
                        # reactor's source. URL drops + chatter share one
                        # ordered feed; the reactor calls the LLM on every
                        # tick that has unconsumed events and the LLM
                        # decides narration-or-NONE.
                        chat_event_buffer = ChatEventBuffer(chat_db)
                        chat_event_buffer.open()
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "chat_event_buffer_opened db=%s", chat_db,
                        )

                    # Plan 7: durable verdict store. Only built when episode
                    # production is active - reactive-only runs don't have
                    # an `_episode_verdict` to record. The store is opened
                    # eagerly so a schema error surfaces at startup rather
                    # than mid-episode. Closed in `finally:` alongside
                    # chat_queue.
                    hydrated_ledger = None  # Plan 8 - None ⇒ use the default ShowLedger
                    if episode_producer is not None or episode_producer_stream is not None:
                        from showrunner.verdict_store import VerdictStore
                        from showrunner.show_ledger import ShowLedger

                        verdicts_db = _resolve_verdicts_db(args)
                        verdict_store = VerdictStore(verdicts_db)
                        verdict_store.open()
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "verdict_store_opened db=%s", verdicts_db,
                        )

                        # Plan 8 - cross-session anti-repeat. Read up to
                        # ShowLedger.max_history recent verdicts and pre-
                        # populate an in-process ledger so a process bounce
                        # doesn't reset the anti-repeat window. Best-effort:
                        # a DB read failure logs and the loop starts with
                        # an empty ledger (pre-Plan-8 behavior).
                        hydrated_ledger = ShowLedger()
                        try:
                            recent = verdict_store.recent_summaries(n=hydrated_ledger.max_history)
                            count = hydrated_ledger.hydrate_at_boot(recent)
                            logging.getLogger("showrunner.run_autonomous_loop").info(
                                "show_ledger.hydrated count=%s max_history=%s",
                                count, hydrated_ledger.max_history,
                            )
                        except Exception as e:  # noqa: BLE001 - boot must succeed
                            logging.getLogger("showrunner.run_autonomous_loop").warning(
                                "show_ledger.hydrate_failed error=%s", str(e)[:160],
                            )
                            hydrated_ledger = ShowLedger()

                    loop = AutonomousLoop(
                        executor=executor,
                        preflight_executor=preflight_executor,
                        planner=planner,
                        runtime=runtime,
                        event_log=event_log,
                        chat_queue=chat_queue,
                        episode_producer=episode_producer,
                        episode_producer_stream=episode_producer_stream,
                        # Same text client the streaming author uses;
                        # the loop hands it to author_transition / produce_trending_pick
                        # for trending-browse and other LLM-authored transitions.
                        episode_client=episode_client,
                        # Plan 7 - durable verdict store. None when episode
                        # production is off (the loop skips the persist call).
                        verdict_store=verdict_store,
                        show_conversation=show_conversation,
                        # Plan 8 - pre-hydrated cross-session anti-repeat
                        # ledger. None ⇒ AutonomousLoop default-constructs
                        # an empty one (same as pre-Plan-8).
                        show_ledger=hydrated_ledger,
                        # Notifier - the loop dispatches alerts from its
                        # planner_failure_alarm / browser_failure_alarm
                        # sites when wired. Reuses the same instance
                        # CostCap already uses, so all loud signals share
                        # one rate-limited sink (Slack / Discord / macOS).
                        notifier=_notifier,
                        # 2026-05-28: optional chat-vibe buffer. None when
                        # chat is not configured (chat_db is empty).
                        chat_vibe_buffer=chat_vibe_buffer,
                        # 2026-05-29: unified chat_events buffer (reactor source).
                        chat_event_buffer=chat_event_buffer,
                        # 2026-05-29 Plan 9: durable anti-repeat snapshot
                        # path. Hydrates _recently_visited and
                        # _recent_spoken_texts at boot, atomically saves
                        # after every scene completion. Lives alongside
                        # chat_queue.sqlite + verdicts.sqlite in state/.
                        anti_repeat_state_path=(
                            Path(__file__).resolve().parent.parent.parent
                            / "state" / "anti_repeat.json"
                        ),
                        # 2026-05-29 Plan 11: published "currently roasting"
                        # snapshot. Loop writes this file at every
                        # episode_stream_opened; orchestrator reads it to
                        # render an accurate now-roasting chip in the
                        # queue overlay (instead of the stale "last fired
                        # chat URL" signal it had before).
                        now_roasting_state_path=(
                            Path(__file__).resolve().parent.parent.parent
                            / "state" / "now_roasting.json"
                        ),
                        # Written at verdict speak-time; M1's /overlay/score_stamp
                        # reads it to slam the verdict card in on the spoken number.
                        score_reveal_state_path=(
                            Path(__file__).resolve().parent.parent.parent
                            / "state" / "score_reveal.json"
                        ),
                        config=AutonomousLoopConfig(
                            episode_mode=args.episode_mode,
                            episode_reading_beat=args.episode_reading_beat,
                            episode_seed_url=args.episode_seed_url,
                            max_scenes=args.max_scenes if args.max_scenes > 0 else None,
                            timeout_sec=args.timeout_sec if args.timeout_sec > 0 else None,
                            fallback_url=args.fallback_url,
                            show_goal=show_goal,
                            heygen_push_below_sec=max(0.0, args.heygen_push_below_sec),
                            heygen_target_high_sec=max(
                                args.heygen_push_below_sec + 1.0, args.heygen_push_above_sec
                            ),
                            push_poll_interval_sec=max(0.1, args.push_poll_interval_sec),
                            min_inter_push_sec=max(0.0, args.min_inter_push_sec),
                            max_in_flight_scenes=max(1, args.max_in_flight_scenes),
                            memory_compact_every_n_scenes=max(1, args.compact_every),
                            vision_enabled=not args.no_vision,
                            two_phase_planning=not args.one_shot_planner,
                            scout_navigation_mode=args.scout_navigation_mode,
                            locked_hosts=locked_hosts,
                            # Reactor is always spawned now (2026-05-29 v2);
                            # the field is kept for backward compatibility with
                            # older test configs. The worker self-no-ops when
                            # chat_event_buffer or episode_client is missing.
                            chat_reactor_enabled=True,
                            # Engage regular chat more, but bounded (2026-06-01):
                            # up to 3 reactions per episode, spaced by a 20s
                            # cooldown so it batches and never becomes a reply
                            # thread. The loosened skip rule lives in the
                            # reactor prompt; these knobs cap the volume.
                            chat_reactor_max_reactions_per_episode=3,
                            chat_reactor_cooldown_sec=20.0,
                        ),
                        # Diff C observability bridge: every scene_planned /
                        # scene_pushed / planning_blocked event lands in
                        # M1's /debug/showrunner_event, where trace_live_e2e
                        # picks it up as a `showrunner_debug` timeline entry.
                        # That's where scene_attempt_count, repair_reasons,
                        # slot_ready_age, time_waiting_for_runway, and
                        # planning_blocked_reason become readable post-run.
                        on_debug_event=lambda kind, payload: debug_sink.post_nowait(kind, payload),
                    )
                    # Wire resolved flags onto the loop instance.
                    loop._autonomous_trending_on_empty = _resolve_autonomous_trending_on_empty(args)
                    loop._callback_enabled = _resolve_callback_on_duplicates(args)
                    # Slop source: the never-go-silent autonomous fuel BELOW
                    # trending. Built only when a GITHUB_TOKEN is present (else
                    # `enabled` is False and the loop degrades to standby exactly
                    # as before). `--slop-source-first` forces it ahead of
                    # trending for this run so the operator can watch the full
                    # pipeline on a slop repo right away.
                    _github_token = os.environ.get("GITHUB_TOKEN", "").strip()
                    if _github_token and preflight_executor is not None:
                        from showrunner.slop_source import SlopSource

                        loop._slop_source = SlopSource(token=_github_token)
                        loop._slop_source_first = bool(args.slop_source_first)
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "slop_source_wired enabled=%s slop_source_first=%s",
                            loop._slop_source.enabled, loop._slop_source_first,
                        )
                    else:
                        logging.getLogger("showrunner.run_autonomous_loop").info(
                            "slop_source_skipped github_token=%s preflight_executor=%s",
                            bool(_github_token), preflight_executor is not None,
                        )
                    report = await loop.run()
            finally:
                await planner.aclose()
                if episode_client is not None:
                    await episode_client.aclose()
                if chat_queue is not None:
                    try:
                        chat_queue.close()
                    except Exception:  # noqa: BLE001 - shutdown must not crash
                        pass
                if chat_vibe_buffer is not None:
                    try:
                        chat_vibe_buffer.close()
                    except Exception:  # noqa: BLE001 - shutdown must not crash
                        pass
                if chat_event_buffer is not None:
                    try:
                        chat_event_buffer.close()
                    except Exception:  # noqa: BLE001 - shutdown must not crash
                        pass
                if verdict_store is not None:
                    try:
                        verdict_store.close()
                    except Exception:  # noqa: BLE001 - shutdown must not crash
                        pass
                if show_conversation is not None:
                    try:
                        show_conversation.close(session_meta={"stop_reason": getattr(report, "stop_reason", None)})
                    except Exception:  # noqa: BLE001 - shutdown must not crash
                        pass
                if preflight_executor is not None:
                    await preflight_executor.aclose()
                if idle_wander is not None:
                    await idle_wander.stop()
                browser_task.cancel()
                await asyncio.gather(browser_task, return_exceptions=True)

            final_viewport = await executor.viewport_size()
            await executor.screenshot(screenshot_path)
            screenshot_size = _png_size(screenshot_path)

        marker_lines = marker_log_path.read_text(encoding="utf-8").splitlines() if marker_log_path.exists() else []
        browser_actions = event_log.by_type(EventType.BROWSER_ACTION, limit=500)
        assert report is not None
        output = {
            "ok": report.ok,
            "stop_reason": report.stop_reason,
            "elapsed_sec": report.elapsed_sec,
            "scenes_completed": report.state.scenes_completed,
            "scenes_failed": report.state.scenes_failed,
            "browser_actions_total": len(browser_actions),
            "marker_events_total": len(marker_lines),
            "state": report.state.to_payload(),
            "runtime_status": report.runtime_status.to_payload() if report.runtime_status is not None else None,
            "memory_recent": report.memory_recent,
            "event_log": str(event_log_path),
            "marker_log": str(marker_log_path),
            "screenshot": str(screenshot_path),
            "show_id": show_id,
            "browser": {
                "headed": headed,
                "channel": browser_channel or "bundled-chromium",
                "layout_preset": args.layout_preset,
                "viewport_width": viewport_w,
                "viewport_height": viewport_h,
                "actual_viewport": final_viewport,
                "screenshot_size": screenshot_size,
                "native_viewport": use_native_viewport,
            },
            "autonomy_mode": args.autonomy_mode,
            "two_phase_planning": not args.one_shot_planner,
            "heygen_push_below_sec": max(0.0, args.heygen_push_below_sec),
            "push_poll_interval_sec": max(0.1, args.push_poll_interval_sec),
            "max_in_flight_scenes": max(1, args.max_in_flight_scenes),
            "scout_navigation_mode": args.scout_navigation_mode,
            "public_interactive_hosts": sorted(public_interactive_hosts),
            "locked_hosts": sorted(locked_hosts),
            "wall_elapsed_sec": round(time.monotonic() - started_at, 2),
        }
        print(json.dumps(output, indent=2))
        return 0 if output["ok"] else 1
    finally:
        word_tracker.stop()
        await word_tracker.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        await debug_sink.aclose()
        event_log.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
