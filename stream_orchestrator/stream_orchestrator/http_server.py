"""Local HTTP server — wrapper page + control endpoints + activity surface.

  GET  /                       → wrapper.html (hls.js + SSE on /control/sessions)
  GET  /control/sessions       → SSE push of session changes; the wrapper subscribes
                                  here. Emits one initial `session_change` event on
                                  connect (carries current session if available),
                                  then one per rotation. Replaces /current_hls
                                  polling — that endpoint is kept for fallback.
  GET  /current_hls            → DEPRECATED. Same payload as /control/sessions but
                                  poll-based. Wrapper falls back to this if SSE
                                  disconnects. Remove once /control/sessions has
                                  run a clean 4h soak.
  GET  /healthz                → supervisor + current-session snapshot
                                  (incl. content_source, queue_depth — Module 2)

  POST /producer/append        → enqueue a script (legacy Module 2 → Module 1)
  POST /producer/direct_mode   → pause/resume placeholder feeder for an
                                  external producer that directly pushes text
  POST /producer/push_segment  → append a script directly to the active
                                  HeyGen session; used by showrunner so marker
                                  tracking starts after the real API send
  GET  /producer/runway        → backpressure poll for Module 2
  GET  /producer/words         → SSE proxy of the active session's word stream;
                                  survives recovery via `event: swap` (see
                                  MODULE_2_ARCHITECTURE.md §9)
  POST /producer/marker_fired  → receive marker events from Module 2's
                                  word_tracker. See MODULE_3_ARCHITECTURE.md §3.

  GET  /activity               → static activity-screen HTML (Module 3 OBS source)
  GET  /activity/segments      → SSE push of segment events for the activity screen
  GET  /activity/screenshot/{key}.png → serves a Playwright-rendered PNG written
                                  by Module 3 to the shared cache dir

  GET  /captions               → captions OBS source. Subscribes to
                                  /producer/session_clock + /producer/words and
                                  renders word-by-word captions scheduled on the
                                  same player anchor that drives marker fires.
                                  Transparent background; overlay on the avatar
                                  source in OBS. `?bg=1` solid black for preview,
                                  `?debug=1` for a scheduling diagnostic overlay.

  GET  /debug                  → timing-debug UI. Side-by-side view of the
                                  HLS video, video.currentTime vs wall_elapsed
                                  counters, drift indicator, and the live
                                  /producer/words stream with per-word
                                  status (pending/active/spoken). Visible proof
                                  of whether the alignment math is right —
                                  intended for human eye-checks, not OBS.

  POST /debug/rotate_session   → operational testing. Finalizes the current
                                  session and lets the supervisor's recovery
                                  path rotate. Used to validate the
                                  /control/sessions SSE end-to-end without
                                  waiting for HeyGen's 30-min natural expiry.

Integration-surface note (per MODULE_3_ARCHITECTURE.md §2 signoff): this file
is the *explicit* shared integration surface across all three modules. Module
1's frozen-except-for-bug-fixes rule still applies to every other Module 1
file (supervisor, session, client, poller, pacing, producer_queue) — adding
fields to those still requires the bug-fix carve-out. This file is the only
place where Module 3 and additional cross-module endpoints land without that
restriction.

The /producer/* namespace is the Module 1 ↔ Module 2 contract — adding fields
or endpoints there requires updating MODULE_2_ARCHITECTURE.md §2.2.
The /activity/* namespace is the Module 1 ↔ Module 3 contract — see
MODULE_3_ARCHITECTURE.md §3.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .activity_state import ActivityState
from .config import Config
from .obslog import ObsLog
from .pacing_v2 import RegimeTracker, build_inputs
from .producer_queue import ScriptIngestor
from .session_clock import ClockAnchor, SessionClock, direct_runway_snapshot as _direct_runway_snapshot
from .supervisor import SessionSupervisor


logger = logging.getLogger(__name__)


_WRAPPER_HTML_PATH = Path(__file__).parent / "wrapper.html"
# The runway-snapshot constants (_PLAYER_CLOCK_READY_MAX_AGE_MS, _WORDS_STALE_SEC,
# _FUSE_CLAMP_SEC) and _direct_runway_snapshot() they configure moved to
# session_clock.py (2026-06-07) so /healthz, /debug/state, the push gate, AND
# supervisor.audit all share ONE runway number. Imported above as
# _direct_runway_snapshot.

# Cache-key shape pinned for /activity/screenshot/{cache_key}.png to prevent
# path traversal. sha1-prefix-16-hex per MODULE_3_ARCHITECTURE.md §5.
_CACHE_KEY_PATTERN = re.compile(r"^[0-9a-f]{16}$")


# ─── /producer/append request shape ────────────────────────────────────────


class _ProducerAppendRequest(BaseModel):
    """Body of POST /producer/append. Module 2 strips markers from the script
    text before posting and ships them as a parallel list; Module 1 doesn't
    need to know the marker semantics, just records them for the words SSE
    correlation."""

    script: str = Field(..., min_length=1, description="Script with markers already stripped.")
    markers: list[dict[str, Any]] = Field(default_factory=list, description="Parsed markers with char_offset in stripped text.")
    segment_id: str = Field(..., min_length=1, description="UUID for this script segment; used by /producer/words correlation.")


class _ProducerPushSegmentRequest(_ProducerAppendRequest):
    """Body of POST /producer/push_segment.

    This is intentionally separate from /producer/append. /append means
    "accepted into Module 1's local sentence queue"; /push_segment means the
    text was sent to the active HeyGen stream before we returned.
    """

    max_runway_sec: float = Field(
        default=30.0,
        ge=0.0,
        le=300.0,
        description="Reject the direct push if current runway is above this many seconds.",
    )


class _ProducerDirectModeRequest(BaseModel):
    enabled: bool = Field(default=True, description="When enabled, pause Module 1's placeholder feeder.")


class _MarkerFiredRequest(BaseModel):
    """Body of POST /producer/marker_fired. Module 2's word_tracker fires
    this when a script marker crosses the playback-timed audio cursor.
    Module 1 buffers the latest event in ActivityState and broadcasts to
    /activity/segments SSE subscribers (Module 3 + activity/browser UI).
    See MODULE_3_ARCHITECTURE.md §3."""

    marker_type: str = Field(..., pattern=r"^(SEG_START|SEG_END|VIEW|HIGHLIGHT|CUE|SEG_FIRST_WORD)$")
    payload: str | None = Field(default=None, description="Marker payload, if any. CUE payload is strict JSON.")
    repo_url: str | None = Field(default=None, description="Full GitHub URL on SEG_START; otherwise optional context.")
    segment_id: str = Field(..., min_length=1)
    at_wall_ms: float | None = Field(default=None, description="Wall-clock fire instant (ms) from word_tracker; lets the browser pipeline compute a real marker→exec lag.")


class _VideoStartedRequest(BaseModel):
    """Body of POST /control/video_started. Wrapper page POSTs an audio-
    anchor sample so Module 2's word_tracker can schedule marker fires
    at the precise wall-clock moment the avatar speaks the anchor word.

    All times in epoch milliseconds (browser's Date.now() at sample),
    EXCEPT sample_video_current_time_sec which is the video element's
    currentTime at sample (seconds, session-timeline). The two together
    let Module 1 derive `wall_time_at_session_t0_ms` = `sampled_at_wall_ms
    - sample_video_current_time_sec * 1000` — but the wrapper computes
    it browser-side and POSTs the derived value directly so any wall-clock
    skew between browser and Module 1 doesn't show up here (we don't
    use Module 1's clock for any of the math)."""

    session_id: str = Field(..., min_length=1)
    wall_time_at_session_t0_ms: int = Field(..., description="Browser-derived: Date.now() - currentTime*1000 at sample.")
    sampled_at_wall_ms: int = Field(..., description="Browser's Date.now() at sample (for staleness checks).")
    sample_video_current_time_sec: float = Field(..., ge=0.0)
    client_id: str = Field(
        default="legacy",
        min_length=1,
        description="Browser-generated player id. Used to ignore side-viewer clocks when a primary wrapper is active.",
    )
    buffer_ahead_sec: float | None = Field(
        default=None,
        ge=0.0,
        description="Decoded HLS buffer ahead of the playhead (buffered.end - currentTime), seconds. Real playback buffer, distinct from script-runway. None on older wrappers / before any buffered range exists.",
    )


class _DebugShowrunnerEventRequest(BaseModel):
    """Local operator-only debug event from showrunner.

    This is intentionally schema-light. The payload may include sanitized
    Claude requests/responses, loop config snapshots, or browser executor
    outcomes. It is not part of the production API contract.
    """

    kind: str = Field(..., min_length=1, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)
    at_wall_ms: int | None = None


def _read_now_roasting_published(state_path: str, *, max_age_sec: float = 600.0) -> dict | None:
    """Plan 11 (2026-05-29): read the loop-published "currently roasting"
    snapshot if fresh.

    Returns the overlay-shaped dict `{user, repo}` when the file exists
    AND was rewritten within `max_age_sec`. Otherwise returns None and
    the caller falls back to the chat_requests-based heuristic.

    Why a separate file: `_episode_repo_url` lives in the showrunner
    process; the orchestrator can't see it. The loop atomically writes
    `state/now_roasting.json` after every `episode_stream_opened`; this
    reader uses file mtime (not `started_at`) for freshness so a long
    episode that keeps re-publishing the SAME data still looks fresh.

    Fail-safe — any error returns None and the caller proceeds.
    """
    p = Path(state_path)
    if not p.exists():
        return None
    try:
        import time as _t
        age = max(0.0, _t.time() - p.stat().st_mtime)
        if age > max_age_sec:
            return None
        import json as _j
        data = _j.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != 1:
        return None
    repo_url = str(data.get("repo_url") or "")
    if not repo_url:
        return None
    # repo_slug is preferred for display ("astral-sh/ruff" reads better
    # than the full URL). Fall back to deriving from the URL.
    repo = str(data.get("repo_slug") or "").strip()
    if not repo:
        # https://github.com/astral-sh/ruff → astral-sh/ruff
        repo = repo_url.rstrip("/").rsplit("github.com/", 1)[-1]
    submitter_raw = data.get("submitter")
    submitter = submitter_raw if isinstance(submitter_raw, str) and submitter_raw else None
    return {"user": submitter, "repo": repo}


def _read_score_reveal(state_path: str, *, max_age_sec: float = 8.0) -> dict:
    """Read the loop-published verdict-score reveal for the score-stamp overlay.

    Returns the overlay-shaped dict `{reveal_id, repo, score}`. `reveal_id` is
    null when the file is missing, malformed, or older than `max_age_sec` — the
    IDLE RESET: the loop writes this at verdict speak-time, the overlay fires once
    per new reveal_id, and after the short window it goes idle so a stale verdict
    can't re-fire on an overlay reload. Fail-safe — any error → idle.
    """
    idle = {"reveal_id": None, "repo": "", "score": 0}
    p = Path(state_path)
    if not p.exists():
        return idle
    try:
        import time as _t
        if max(0.0, _t.time() - p.stat().st_mtime) > max_age_sec:
            return idle
        import json as _j
        data = _j.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return idle
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return idle
    reveal_id = str(data.get("reveal_id") or "")
    if not reveal_id:
        return idle
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError):
        return idle
    return {"reveal_id": reveal_id, "repo": str(data.get("repo") or ""), "score": score}


def _read_chat_queue_overlay(db_path: str, *, now_roasting_state_path: str | None = None) -> dict[str, Any]:
    """Read the chat_ingester queue READ-ONLY for the OBS overlay.

    Fail-safe by construction: any error (no file, no table, locked,
    corrupt) returns an empty queue. The overlay must never 500 or the
    OBS browser source shows an error page on stream.

    - now_roasting: PREFERRED — the showrunner's published current-episode
      snapshot (loop-driven, accurate for seed/trending/chat). When that
      file is absent or stale, FALLBACK to the most-recently-fired chat
      request (legacy behavior; only accurate for chat-driven episodes).
    - up_next: pending chat requests in FIFO order (what viewers watch climb).
    """
    empty: dict[str, Any] = {"now_roasting": None, "up_next": [], "queue_depth": 0}

    # Plan 11: prefer the published snapshot when available + fresh.
    # Stale or missing → fall through to chat_requests-based reading.
    now_roasting = None
    if now_roasting_state_path:
        now_roasting = _read_now_roasting_published(now_roasting_state_path)

    if not Path(db_path).exists():
        # No chat queue DB — return whatever the published file gave us
        # (still possibly None) with no up_next list.
        return {
            "now_roasting": now_roasting,
            "up_next": [],
            "queue_depth": 1 if now_roasting else 0,
        }
    conn: sqlite3.Connection | None = None
    try:
        # Read-only URI + immutable-friendly; short timeout so a busy
        # writer never stalls the overlay poll.
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        # Only consult chat_requests for now_roasting when the published
        # snapshot was absent/stale.
        if now_roasting is None:
            now_row = conn.execute(
                """
                SELECT twitch_user, github_repo FROM chat_requests
                WHERE status = 'fired'
                ORDER BY fired_at DESC, id DESC LIMIT 1
                """
            ).fetchone()
            if now_row:
                now_roasting = {"user": now_row[0], "repo": now_row[1]}
        next_rows = conn.execute(
            """
            SELECT twitch_user, github_repo FROM chat_requests
            WHERE status = 'pending'
            ORDER BY enqueued_at ASC, id ASC LIMIT 8
            """
        ).fetchall()
    except sqlite3.Error:
        return empty
    finally:
        if conn is not None:
            conn.close()
    up_next = [{"user": r[0], "repo": r[1]} for r in next_rows]
    return {
        "now_roasting": now_roasting,
        "up_next": up_next,
        "queue_depth": (1 if now_roasting else 0) + len(up_next),
    }


def _read_leaderboard_overlay(db_path: str, *, mode: str = "top", limit: int = 5) -> dict[str, Any]:
    """Read the verdict store READ-ONLY for the leaderboard OBS overlay.

    Fail-safe by construction (same discipline as the chat queue): any
    error — no file, no table, locked, corrupt — returns an empty board.
    The overlay must never 500 or OBS shows an error page on stream.

    - mode="top"   → highest scores first (Top Verdicts).
    - mode="shame" → lowest scores first (Hall of Shame).
    - Latest verdict per repo (MAX(id) — a re-roast supersedes the old
      score), ranked, capped at `limit` (1-6).
    """
    mode = "shame" if str(mode).lower() == "shame" else "top"
    try:
        limit = max(1, min(int(limit), 6))
    except (TypeError, ValueError):
        limit = 5
    empty: dict[str, Any] = {"mode": mode, "entries": []}
    if not Path(db_path).exists():
        return empty
    order = "ASC" if mode == "shame" else "DESC"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        rows = conn.execute(
            "SELECT repo, score, submitter FROM repo_scores "
            "WHERE id IN (SELECT MAX(id) FROM repo_scores GROUP BY repo) "
            f"ORDER BY score {order}, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.Error:
        return empty
    finally:
        if conn is not None:
            conn.close()
    return {
        "mode": mode,
        "entries": [
            {"rank": i + 1, "repo": r[0], "score": r[1], "submitter": r[2]}
            for i, r in enumerate(rows)
        ],
    }


def _read_show_stats(db_path: str) -> dict[str, Any]:
    """Read summary counters from the verdict store for the show-stats
    OBS overlay. READ-ONLY. Fail-safe: any error → zero counters (never
    raise to the HTTP handler, never 500 a live overlay).

    Returns:
      - roasts:        total verdict records (includes re-roasts)
      - repos:         unique repos roasted (DISTINCT repo)
      - avg_score:     average score across all verdicts (rounded int; 0 if empty)
      - today:         verdicts ruled in the current UTC date (count)
      - highest_score: max score (or null when empty)
      - lowest_score:  min score (or null when empty)
      - submitted:     count where submitter IS NOT NULL (chat-submitted repos)
      - autonomous:    count where submitter IS NULL (host's own picks)
    """
    empty: dict[str, Any] = {
        "roasts": 0, "repos": 0, "avg_score": 0, "today": 0,
        "highest_score": None, "lowest_score": None,
        "submitted": 0, "autonomous": 0,
    }
    if not Path(db_path).exists():
        return empty
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        row = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT repo), "
            "       COALESCE(ROUND(AVG(score)), 0), "
            "       MAX(score), MIN(score), "
            "       SUM(CASE WHEN submitter IS NOT NULL AND submitter != '' THEN 1 ELSE 0 END), "
            "       SUM(CASE WHEN submitter IS NULL OR submitter = '' THEN 1 ELSE 0 END) "
            "FROM repo_scores"
        ).fetchone()
        today_row = conn.execute(
            "SELECT COUNT(*) FROM repo_scores "
            "WHERE substr(ruled_at, 1, 10) = strftime('%Y-%m-%d', 'now')"
        ).fetchone()
    except sqlite3.Error:
        return empty
    finally:
        if conn is not None:
            conn.close()
    if not row:
        return empty
    return {
        "roasts": int(row[0] or 0),
        "repos": int(row[1] or 0),
        "avg_score": int(row[2] or 0),
        "today": int((today_row or (0,))[0] or 0),
        "highest_score": int(row[3]) if row[3] is not None else None,
        "lowest_score": int(row[4]) if row[4] is not None else None,
        "submitted": int(row[5] or 0),
        "autonomous": int(row[6] or 0),
    }


# _direct_runway_snapshot moved to session_clock.direct_runway_snapshot
# (2026-06-07); imported at module top as _direct_runway_snapshot so /healthz,
# /debug/state, /producer/push_segment and supervisor.audit share one calc.


# ─── Builder ───────────────────────────────────────────────────────────────


def build_app(
    supervisor: SessionSupervisor,
    ingestor: ScriptIngestor,
    cfg: Config,
    activity_state: ActivityState,
    session_clock: SessionClock,
    obslog: ObsLog | None = None,
    pacing_tracker: RegimeTracker | None = None,
) -> FastAPI:
    app = FastAPI(title="stream-orchestrator", version="0.1.0")

    # Load wrapper.html once at startup. Template substitutions are static
    # (config doesn't change during a run) so a single render is enough.
    wrapper_template = _WRAPPER_HTML_PATH.read_text(encoding="utf-8")
    wrapper_rendered = wrapper_template.replace("{{POLL_MS}}", str(cfg.current_hls_poll_interval_ms))

    # Activity-screen HTML — served fresh from disk on each request.
    # No template substitution (unlike wrapper.html) so the read is cheap
    # and on-disk edits show up on the next refresh without bouncing M1.
    activity_html_path = Path(__file__).parent / "activity.html"
    if not activity_html_path.is_file():
        logger.warning(
            "activity.html_not_found",
            extra={"expected_path": str(activity_html_path)},
        )

    # Captions OBS source — same fresh-from-disk pattern as /activity so
    # caption styling can be iterated without restarting M1.
    captions_html_path = Path(__file__).parent / "captions.html"
    if not captions_html_path.is_file():
        logger.warning(
            "captions.html_not_found",
            extra={"expected_path": str(captions_html_path)},
        )

    # Timing-debug UI — fresh-from-disk same as the others, so the eye-check
    # tool can be iterated freely without bouncing M1.
    debug_html_path = Path(__file__).parent / "debug.html"
    if not debug_html_path.is_file():
        logger.warning(
            "debug.html_not_found",
            extra={"expected_path": str(debug_html_path)},
        )

    # Chat-queue OBS overlay (Module 4 → visible half). Served fresh from
    # disk like the other overlays. The {{POLL_MS}} substitution reuses
    # the same poll cadence as the wrapper so styling/cadence tweaks land
    # on the next OBS refresh without bouncing M1.
    queue_html_path = Path(__file__).parent / "queue.html"
    if not queue_html_path.is_file():
        logger.warning(
            "queue.html_not_found",
            extra={"expected_path": str(queue_html_path)},
        )
    # Orientation ticker overlay — static branded tagline bar, no data.
    ticker_html_path = Path(__file__).parent / "ticker.html"
    if not ticker_html_path.is_file():
        logger.warning(
            "ticker.html_not_found",
            extra={"expected_path": str(ticker_html_path)},
        )
    leaderboard_html_path = Path(__file__).parent / "leaderboard.html"
    if not leaderboard_html_path.is_file():
        logger.warning(
            "leaderboard.html_not_found",
            extra={"expected_path": str(leaderboard_html_path)},
        )
    # Score-stamp overlay — slams the verdict card in on the spoken score.
    score_stamp_html_path = Path(__file__).parent / "score_stamp.html"
    if not score_stamp_html_path.is_file():
        logger.warning(
            "score_stamp.html_not_found",
            extra={"expected_path": str(score_stamp_html_path)},
        )
    # Where the chat_ingester writes its SQLite queue. Env override mirrors
    # the ingester's CHAT_QUEUE_DB; default is <repo_root>/state/chat_queue.sqlite
    # (this file is stream_orchestrator/stream_orchestrator/http_server.py,
    # so parent.parent.parent is the repo root). Read-only — the overlay
    # endpoint never writes.
    _chat_queue_db_path = os.environ.get("CHAT_QUEUE_DB") or str(
        Path(__file__).resolve().parent.parent.parent / "state" / "chat_queue.sqlite"
    )
    # Where the verdict store lives (written by the episode engine on each
    # ruling; read-only here). Default <repo_root>/state/verdicts.sqlite.
    _verdicts_db_path = os.environ.get("VERDICTS_DB") or str(
        Path(__file__).resolve().parent.parent.parent / "state" / "verdicts.sqlite"
    )
    # Plan 11 (2026-05-29): path to the loop's published "currently
    # roasting" snapshot. Used by the queue overlay to render the
    # accurate current repo + submitter (not the most-recently-fired
    # chat row, which is stale during seed/trending episodes).
    _now_roasting_path = os.environ.get("NOW_ROASTING_STATE_PATH") or str(
        Path(__file__).resolve().parent.parent.parent / "state" / "now_roasting.json"
    )
    # Score-stamp reveal (2026-06-01): the loop writes this at verdict speak-time;
    # /overlay/score_stamp_data reads it with a short freshness window (idle reset).
    _score_reveal_path = os.environ.get("SCORE_REVEAL_STATE_PATH") or str(
        Path(__file__).resolve().parent.parent.parent / "state" / "score_reveal.json"
    )
    debug_recent_pushes: list[dict[str, Any]] = []
    debug_showrunner_events: list[dict[str, Any]] = []

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse(wrapper_rendered)

    @app.get("/current_hls")
    async def current_hls():  # type: ignore[no-untyped-def]
        # DEPRECATED. The wrapper subscribes to /control/sessions for push
        # notifications now. This endpoint remains as a poll-based fallback
        # for clients that can't keep an SSE connection open. Slated for
        # removal once the SSE path has run a clean 4h soak.
        session = supervisor.current_session
        if session is None or session.last_status != "streaming" or not session.hls_url:
            # 503 so the wrapper page can show a "warming up" state cleanly
            # rather than racing with a half-defined response shape.
            return Response(status_code=503)
        return JSONResponse(
            {
                "session_id": session.stream_id,
                "hls_url": session.hls_url,
                "version": supervisor.hls_version,
            }
        )

    @app.get("/control/sessions")
    async def control_sessions():  # type: ignore[no-untyped-def]
        """SSE push of session changes — replaces /current_hls polling.

        Emits exactly two event types:
          - `event: session_change` with
              `data: {"hls_url","session_id","version"}` — fires once on
              connect with the current session (or waits for one), then
              once per session rotation thereafter.
          - SSE comments (lines starting with `:`) as 15-second keep-alives
              so intermediate proxies don't close the connection during
              quiet periods.

        The wrapper page consumes this stream and calls `attach()` on
        every `session_change`. EventSource handles auto-reconnect on
        transport errors, so we don't need backoff logic on the
        server side."""
        return StreamingResponse(
            _control_sessions_sse(supervisor),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/control/video_started")
    async def control_video_started(body: _VideoStartedRequest):  # type: ignore[no-untyped-def]
        """Wrapper → Module 1 audio-anchor channel. The wrapper computes
        `wall_time_at_session_t0_ms = Date.now() - currentTime*1000` at
        the `playing` event and re-anchors every ~10s. Module 1 buffers
        the latest sample and broadcasts via /producer/session_clock SSE
        to Module 2's word_tracker. See session_clock.py docstring."""
        # The browser/player anchor is the only timing sample taken from the
        # same clock OBS viewers actually see. Do not replace it with
        # supervisor-derived status timing: first `status=streaming` is an API
        # milestone, not the moment this HLS player began presenting frames.
        session = supervisor.current_session
        if session is None or body.session_id != session.stream_id:
            return Response(status_code=202)
        session_clock.record(ClockAnchor(
            session_id=body.session_id,
            wall_time_at_session_t0_ms=body.wall_time_at_session_t0_ms,
            sampled_at_wall_ms=body.sampled_at_wall_ms,
            sample_video_current_time_sec=body.sample_video_current_time_sec,
            wall_time_at_heygen_audio_t0_ms=None,
            client_id=body.client_id,
            buffer_ahead_sec=body.buffer_ahead_sec,
        ))
        return Response(status_code=202)

    @app.get("/producer/session_clock")
    async def producer_session_clock():  # type: ignore[no-untyped-def]
        """SSE push of audio-timeline anchors. Subscribed-to by Module 2's
        word_tracker for marker scheduling. Same generator pattern as the
        other SSE endpoints in this file.

        Emits one `clock_anchor` event on connect if an anchor exists,
        then one per subsequent re-anchor. Keep-alive comments every 15s."""
        return StreamingResponse(
            _session_clock_sse(session_clock, stop_event=supervisor._stop),  # noqa: SLF001
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/debug/rotate_session")
    async def debug_rotate_session():  # type: ignore[no-untyped-def]
        """Operational testing: finalize the current session and let the
        supervisor's recovery path rotate to a fresh one. Returns
        immediately; the rotation happens asynchronously. Inspect logs or
        /control/sessions to confirm the swap.

        Used by the SSE integration test — forces a rotation without
        waiting for HeyGen's natural 30-min session expiry."""
        session = supervisor.current_session
        if session is None or session.last_status != "streaming":
            return JSONResponse(
                {"accepted": False, "reason": "no streaming session"},
                status_code=503,
            )
        # final=True marks the session finalized at HeyGen; the supervisor's
        # _run_until_terminal watcher detects the finalized state on the next
        # health pass and raises SessionDeath, triggering the existing
        # recovery → new session creation → /control/sessions emit chain.
        try:
            await session.append_text("", final=True)
        except Exception as e:  # noqa: BLE001 — propagate intent in body
            return JSONResponse(
                {"accepted": False, "reason": str(e)},
                status_code=500,
            )
        logger.info(
            "debug.rotate_session_requested",
            extra={"stream_id": session.stream_id},
        )
        return JSONResponse(
            {"accepted": True, "previous_session_id": session.stream_id}
        )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        session = supervisor.current_session
        source = supervisor.sentence_source
        current = session.to_health_dict() if session else None
        # Even without an active session, surface the queue state so a
        # human watching can see whether Module 2 has scripts staged.
        if current is None:
            current_payload = None
        else:
            # Override the legacy wall-clock runway estimate (Session.runway_sec,
            # carried in `current`) with the REAL player_backlog the push gate
            # uses, so /healthz, /debug/state and supervisor.audit all report one
            # number. Keep the legacy value as producer_estimate_runway_sec.
            runway_snapshot = _direct_runway_snapshot(session, session_clock)
            current_payload = {
                **current,
                "runway_sec": runway_snapshot["runway_sec"],
                "runway_clock_source": runway_snapshot["runway_clock_source"],
                "producer_estimate_runway_sec": current["runway_sec"],
                "content_source": source.last_source,
                "content_source_age_sec": round(source.last_source_age_sec(), 2),
                "queue_depth_sentences": source.queue_depth(),
            }
        return JSONResponse(
            {
                "uptime_sec": round(supervisor.uptime_sec, 2),
                "hls_version": supervisor.hls_version,
                "external_producer_mode": supervisor.external_producer_mode,
                "current": current_payload,
                # Top-level mirror so /healthz | jq .queue_depth_sentences works
                # whether or not a session is up.
                "queue_depth_sentences": source.queue_depth(),
            }
        )

    @app.get("/debug/state")
    async def debug_state() -> JSONResponse:
        """Operator snapshot for the timing/debug UI.

        This intentionally includes exact pushed text and marker payloads.
        It is served only by the local dev orchestrator and exists so the
        operator can answer "what did we send, when, and with which cues?"
        without digging through logs.
        """
        session = supervisor.current_session
        source = supervisor.sentence_source
        current = None
        if session is not None:
            runway_snapshot = _direct_runway_snapshot(session, session_clock)
            current = {
                **session.to_health_dict(),
                **runway_snapshot,
                "content_source": source.last_source,
                "content_source_age_sec": round(source.last_source_age_sec(), 2),
                "queue_depth_sentences": source.queue_depth(),
            }
        return JSONResponse(
            {
                "now_wall_ms": int(time.time() * 1000),
                "uptime_sec": round(supervisor.uptime_sec, 2),
                "hls_version": supervisor.hls_version,
                "external_producer_mode": supervisor.external_producer_mode,
                "current": current,
                "session_clock": (
                    session_clock.anchor.to_payload()
                    if getattr(session_clock, "anchor", None) is not None
                    else None
                ),
                "activity_version": activity_state.version,
                "activity_events": [
                    {
                        "version": item.version,
                        **item.event.to_payload(),
                    }
                    for item in activity_state.recent_events(limit=25)
                ],
                "recent_pushes": list(debug_recent_pushes[-25:]),
                "showrunner_events": list(debug_showrunner_events[-100:]),
            }
        )

    @app.post("/debug/showrunner_event")
    async def debug_showrunner_event(body: _DebugShowrunnerEventRequest):  # type: ignore[no-untyped-def]
        """Receive local showrunner debug events for /debug.

        The showrunner process owns the LLM and controlled browser. Module 1
        owns the operator debug page. This tiny bridge lets the debug page show
        the actual Claude request/response and browser executor outcomes
        without coupling M1 to showrunner's SQLite event log.
        """
        item = {
            "kind": body.kind,
            "payload": body.payload,
            "at_wall_ms": body.at_wall_ms or int(time.time() * 1000),
        }
        # Persist player-side diagnostics to the log. The in-memory list below
        # is GET-only and lost on process exit, so wrapper stall/rewind events
        # (the only signal we get for diagnosing a visible freeze) used to
        # vanish. Log just `wrapper.*` kinds — the showrunner posts other,
        # higher-volume debug events here that we don't want flooding the log.
        if str(body.kind).startswith("wrapper."):
            logger.warning(
                "wrapper.event kind=%s payload=%s", body.kind, str(body.payload)[:1000]
            )
            # Also durable (Phase 2): wrapper stall/rewind/hls-error events are
            # the only in-page signal for a visible freeze; the log line above
            # is greppable but unjoinable — this row carries the session key.
            if obslog is not None:
                _sess = supervisor.current_session
                await obslog.event(
                    str(body.kind),
                    severity="warning",
                    session_id=_sess.stream_id if _sess is not None else None,
                    attrs=body.payload if isinstance(body.payload, dict) else {"payload": str(body.payload)[:500]},
                )
        debug_showrunner_events.append(item)
        if len(debug_showrunner_events) > 200:
            del debug_showrunner_events[:-200]
        return Response(status_code=202)

    # ─── /producer/* — the Module 2 contract ──────────────────────────

    @app.post("/producer/append")
    async def producer_append(body: _ProducerAppendRequest):  # type: ignore[no-untyped-def]
        session = supervisor.current_session
        # Per MODULE_2_ARCHITECTURE.md §2.2: 503 if no streaming session.
        # Module 2 backs off and retries; the placeholder corpus handles
        # the gap on the orchestrator side.
        if session is None or session.last_status != "streaming":
            return Response(status_code=503)
        result = ingestor.ingest(
            script=body.script,
            markers=body.markers,
            segment_id=body.segment_id,
        )
        return JSONResponse(
            {
                "accepted": True,
                "runway_sec": round(session.runway_sec(), 2),
                "queue_depth_sentences": result["queue_depth_sentences"],
                "sentences_enqueued": result["sentences_enqueued"],
                "session_id": session.stream_id,
            }
        )

    @app.post("/producer/direct_mode")
    async def producer_direct_mode(body: _ProducerDirectModeRequest):  # type: ignore[no-untyped-def]
        """Enable/disable external-producer mode.

        For the showrunner path, this must be enabled before runway polling.
        Otherwise Module 1's placeholder feeder keeps topping up the avatar
        while the showrunner waits for a low runway, and the avatar speaks
        stale filler ahead of the browser-controlled segment.
        """
        supervisor.set_external_producer_mode(body.enabled)
        session = supervisor.current_session
        return JSONResponse(
            {
                "accepted": True,
                "external_producer_mode": supervisor.external_producer_mode,
                **(_direct_runway_snapshot(session, session_clock) if session is not None else {"runway_sec": 0.0}),
                "session_id": session.stream_id if session is not None else None,
                "queue_depth_sentences": supervisor.sentence_source.queue_depth(),
            }
        )

    @app.post("/producer/push_segment")
    async def producer_push_segment(body: _ProducerPushSegmentRequest):  # type: ignore[no-untyped-def]
        """Directly append a showrunner segment to the active HeyGen stream.

        This endpoint is the timing-safe path for browser-synced demos. It
        pauses the placeholder feeder, checks runway one last time, calls the
        real session append, then returns only after HeyGen accepted the text.
        The caller may arm word tracking after this response.
        """
        supervisor.set_external_producer_mode(True)
        session = supervisor.current_session
        if session is None or session.last_status != "streaming":
            return Response(status_code=503)
        # RC-1: a session HeyGen has destroyed keeps last_status="streaming" until
        # the poller sees terminal, so it passes the gate above. Signal it
        # distinctly (409 session_remote_gone) so the showrunner treats it as a
        # transient readiness state — pause + retry until M1 swaps in a fresh
        # session — instead of hammering it: every append re-raises the 404 →
        # generic 500 → ProducerClientError → browser_failure_alarm escalation.
        async def _shadow_decide(actual: str, snapshot: dict | None) -> None:
            # Pacing v2 SHADOW: record what the v2 state machine WOULD do for
            # this push attempt, next to what v1 actually did. Log-only —
            # cutover diffing happens offline (PACING_REDESIGN.md §3.4).
            if pacing_tracker is None or obslog is None:
                return
            snap = snapshot or _direct_runway_snapshot(session, session_clock)
            d = pacing_tracker.decide(build_inputs(session, snap, now=time.monotonic()))
            await obslog.event(
                "pacing.v2_shadow_decision",
                session_id=session.stream_id,
                segment_id=body.segment_id,
                attrs={
                    "regime": d.regime.value, "b_sec": d.b_sec,
                    "invalid_reason": d.invalid_reason,
                    "would_push": d.would_push, "why": d.why,
                    "v1_actual": actual, "epoch": d.epoch,
                },
            )

        async def _obs_reject(reason: str, snapshot: dict | None = None) -> None:
            # Rejections previously left no M1-side record beyond the HTTP
            # response body — a one-sided gap when reconstructing pacing
            # stalls (OBSERVABILITY_DESIGN.md §1.3). ObsLog is fail-soft.
            await _shadow_decide(f"rejected:{reason}", snapshot)
            if obslog is not None:
                await obslog.record_segment(
                    body.segment_id,
                    session.stream_id,
                    accepted=False,
                    reject_reason=reason,
                    script_chars=len(body.script),
                    marker_count=len(body.markers),
                    runway_before=float(snapshot["runway_sec"]) if snapshot else None,
                    clock_source=snapshot.get("runway_clock_source") if snapshot else None,
                )

        if getattr(session, "remote_gone", False):
            await _obs_reject("session_remote_gone")
            return JSONResponse(
                {"accepted": False, "reason": "session_remote_gone", "session_id": session.stream_id},
                status_code=409,
            )

        runway_before_snapshot = _direct_runway_snapshot(session, session_clock)
        if not runway_before_snapshot.get("player_clock_ready"):
            await _obs_reject("player_clock_not_ready", runway_before_snapshot)
            return JSONResponse(
                {
                    "accepted": False,
                    "reason": "player_clock_not_ready",
                    **runway_before_snapshot,
                    "max_runway_sec": body.max_runway_sec,
                    "queue_depth_sentences": supervisor.sentence_source.queue_depth(),
                    "sentences_enqueued": 0,
                    "session_id": session.stream_id,
                },
                status_code=409,
            )

        runway_before = float(runway_before_snapshot["runway_sec"])
        if runway_before > body.max_runway_sec:
            await _obs_reject("runway_above_direct_push_threshold", runway_before_snapshot)
            return JSONResponse(
                {
                    "accepted": False,
                    "reason": "runway_above_direct_push_threshold",
                    **runway_before_snapshot,
                    "max_runway_sec": body.max_runway_sec,
                    "queue_depth_sentences": supervisor.sentence_source.queue_depth(),
                    "sentences_enqueued": 0,
                    "session_id": session.stream_id,
                },
                status_code=409,
            )

        # Prepend a single space to the script. Each /push_segment call is a
        # discrete append to HeyGen's running TTS input; when consecutive
        # pushes share no whitespace at the boundary (e.g. one ends with
        # `... later.` and the next starts with `'Graphs ...`), HeyGen's
        # tokenizer can glue them into a single word token like
        # `later.'Graphs`, which makes the per-word stream impossible to
        # align with our per-segment narration. word_tracker would
        # consume the next-segment sub-token against the previous
        # segment's char_cursor, then never see the prefix tokens of the
        # new segment, then time out 45 s later and drop all the new
        # segment's markers.
        #
        # The leading space is invisible in audio (TTS treats it as a
        # word-boundary signal) and the showrunner-side marker char_offsets
        # don't shift because the showrunner tracks against its own
        # per-segment script, not the concatenated server-side stream.
        if body.script and not body.script[:1].isspace():
            wire_script = " " + body.script
        else:
            wire_script = body.script
        append_started = time.perf_counter()
        try:
            buffered_bytes = await session.append_text(wire_script)
        except Exception as e:  # noqa: BLE001 — preserve HTTP boundary with reason
            logger.exception(
                "producer.push_segment_failed",
                extra={
                    "segment_id": body.segment_id,
                    "session_id": session.stream_id,
                    "error_type": type(e).__name__,
                    "error": str(e)[:200],
                },
            )
            if getattr(session, "remote_gone", False):
                # append_text just marked the session remote_gone (HeyGen 404) —
                # same RC-1 path as the early guard above: 409, not a generic 500,
                # so the showrunner defers-and-retries instead of escalating.
                await _obs_reject("session_remote_gone", runway_before_snapshot)
                return JSONResponse(
                    {"accepted": False, "reason": "session_remote_gone", "session_id": session.stream_id},
                    status_code=409,
                )
            await _obs_reject(f"append_failed: {str(e)[:120]}", runway_before_snapshot)
            return JSONResponse(
                {"accepted": False, "reason": str(e)[:200], "session_id": session.stream_id},
                status_code=500,
            )

        append_latency_ms = round((time.perf_counter() - append_started) * 1000.0, 1)
        runway_after_snapshot = _direct_runway_snapshot(session, session_clock)
        runway_after = float(runway_after_snapshot["runway_sec"])
        debug_recent_pushes.append(
            {
                "at_wall_ms": int(time.time() * 1000),
                "segment_id": body.segment_id,
                "session_id": session.stream_id,
                "script": body.script,
                "script_chars": len(body.script),
                "marker_count": len(body.markers),
                "markers": body.markers,
                "runway_before_sec": round(runway_before, 2),
                "runway_after_sec": round(runway_after, 2),
                "runway_clock_source": runway_after_snapshot.get("runway_clock_source"),
                "player_clock_current_time_sec": runway_after_snapshot.get("player_clock_current_time_sec"),
                "buffered_bytes": buffered_bytes,
            }
        )
        if len(debug_recent_pushes) > 100:
            del debug_recent_pushes[:-100]

        logger.info(
            "producer.push_segment_ok",
            extra={
                "segment_id": body.segment_id,
                "session_id": session.stream_id,
                "script_chars": len(body.script),
                "markers": len(body.markers),
                "runway_before": round(runway_before, 2),
                "runway_after": round(runway_after, 2),
                "buffered_bytes": buffered_bytes,
            },
        )
        await _shadow_decide("accepted", runway_after_snapshot)
        if obslog is not None:
            await obslog.record_segment(
                body.segment_id,
                session.stream_id,
                accepted=True,
                script_chars=len(body.script),
                marker_count=len(body.markers),
                runway_before=round(runway_before, 2),
                runway_after=round(runway_after, 2),
                clock_source=runway_after_snapshot.get("runway_clock_source"),
                buffered_bytes=buffered_bytes,
                append_latency_ms=append_latency_ms,
            )
        return JSONResponse(
            {
                "accepted": True,
                **runway_after_snapshot,
                "runway_before_sec": round(runway_before, 2),
                "buffered_bytes": buffered_bytes,
                "queue_depth_sentences": supervisor.sentence_source.queue_depth(),
                "sentences_enqueued": 0,
                "session_id": session.stream_id,
            }
        )

    @app.get("/producer/runway")
    async def producer_runway() -> JSONResponse:
        session = supervisor.current_session
        source = supervisor.sentence_source
        if session is None or session.last_status != "streaming":
            return JSONResponse(
                {
                    "runway_sec": 0.0,
                    "queue_depth_sentences": source.queue_depth(),
                    "content_source": source.last_source,
                    "session_id": None,
                }
            )
        return JSONResponse(
            {
                **_direct_runway_snapshot(session, session_clock),
                "queue_depth_sentences": source.queue_depth(),
                "content_source": source.last_source,
                "session_id": session.stream_id,
            }
        )

    @app.post("/producer/marker_fired")
    async def producer_marker_fired(body: _MarkerFiredRequest):  # type: ignore[no-untyped-def]
        """Module 2 → Module 1 push channel for marker events. Best-effort
        fire-and-forget on Module 2's side; Module 1 buffers the latest
        event and broadcasts to /activity/segments SSE subscribers.

        Returns 202 immediately — the receiver doesn't wait for SSE
        delivery. Module 2's word_tracker treats this as a side channel;
        avatar pipeline keeps running regardless of this endpoint's
        availability. See MODULE_3_ARCHITECTURE.md §3."""
        if body.marker_type == "SEG_FIRST_WORD":
            # Observability-only marker (2026-07-12): the word_tracker heard
            # the segment's FIRST spoken word. push→spoken latency =
            # first_word_utc − pushed_utc on the segments row. Not an
            # activity event — don't broadcast to the activity screen.
            if obslog is not None:
                await obslog.record_segment_first_word(
                    body.segment_id,
                    at_wall_ms=body.at_wall_ms,
                )
            return Response(status_code=202)
        activity_state.record(
            marker_type=body.marker_type,
            payload=body.payload,
            repo_url=body.repo_url,
            segment_id=body.segment_id,
            at_wall_ms=body.at_wall_ms,
        )
        return Response(status_code=202)

    # ─── /activity/* — the Module 3 contract ──────────────────────────

    @app.get("/activity")
    async def activity_page():  # type: ignore[no-untyped-def]
        """Returns the activity-screen HTML, read fresh from disk on each
        request. Loaded once by OBS's Browser Source pointed at this URL;
        everything else flows over the SSE + image refresh paths below.

        Reading fresh on each request lets us iterate on activity.html
        without restarting Module 1. The file is small (~10KB) so the
        per-request read cost is negligible."""
        if not activity_html_path.is_file():
            return Response(
                status_code=404,
                content="activity.html not found — Module 3 not installed",
                media_type="text/plain",
            )
        return HTMLResponse(activity_html_path.read_text(encoding="utf-8"))

    @app.get("/captions")
    async def captions_page():  # type: ignore[no-untyped-def]
        """Captions OBS source — transparent overlay rendering word-by-word
        captions scheduled against the wrapper's playback-clock anchor.
        See `captions.html` docstring for the page-side design.

        Served fresh from disk on each request (same pattern as /activity)
        so styling/timing tweaks land on the next OBS refresh without
        bouncing M1."""
        if not captions_html_path.is_file():
            return Response(
                status_code=404,
                content="captions.html not found",
                media_type="text/plain",
            )
        return HTMLResponse(captions_html_path.read_text(encoding="utf-8"))

    @app.get("/debug")
    async def debug_page():  # type: ignore[no-untyped-def]
        """Timing-debug UI — eye-check view showing the avatar video,
        live video.currentTime vs wall_elapsed counters, drift indicator,
        and the /producer/words stream with per-word status (pending/
        active/spoken). Has its own <video> element + hls.js attach, so
        it uses video.currentTime directly rather than the wrapper-derived
        anchor — this makes it useful for diagnosing the anchor itself."""
        if not debug_html_path.is_file():
            return Response(
                status_code=404,
                content="debug.html not found",
                media_type="text/plain",
            )
        return HTMLResponse(debug_html_path.read_text(encoding="utf-8"))

    @app.get("/overlay/queue")
    async def overlay_queue_page():  # type: ignore[no-untyped-def]
        """Chat-queue OBS overlay — transparent floating panel showing the
        chat-driven repo queue (NOW ROASTING / UP NEXT). Add to OBS as a
        full-canvas browser source; the panel positions itself top-right.
        Fresh-from-disk like the other overlays."""
        if not queue_html_path.is_file():
            return Response(
                status_code=404,
                content="queue.html not found",
                media_type="text/plain",
            )
        html = queue_html_path.read_text(encoding="utf-8").replace(
            "{{POLL_MS}}", str(cfg.current_hls_poll_interval_ms)
        )
        return HTMLResponse(html)

    @app.get("/overlay/ticker")
    async def overlay_ticker_page():  # type: ignore[no-untyped-def]
        """Orientation ticker — thin branded tagline bar (no data). Add
        to OBS as a 1920x56 browser source at the top or bottom edge."""
        if not ticker_html_path.is_file():
            return Response(
                status_code=404,
                content="ticker.html not found",
                media_type="text/plain",
            )
        return HTMLResponse(ticker_html_path.read_text(encoding="utf-8"))

    @app.get("/overlay/score_stamp")
    async def overlay_score_stamp_page():  # type: ignore[no-untyped-def]
        """Score-stamp overlay — full-canvas transparent source that slams the
        verdict card in on the spoken score, then lifts off. Add to OBS as a
        1920x1080 browser source on top of the scene. Polls fast (~600ms) so the
        reveal lands tight on the number. `?demo=72&repo=owner/name` previews it."""
        if not score_stamp_html_path.is_file():
            return Response(status_code=404, content="score_stamp.html not found", media_type="text/plain")
        html = score_stamp_html_path.read_text(encoding="utf-8").replace("{{POLL_MS}}", "600")
        return HTMLResponse(html)

    @app.get("/overlay/score_stamp_data")
    async def overlay_score_stamp_data():  # type: ignore[no-untyped-def]
        """Current verdict reveal for the score-stamp overlay:
        `{reveal_id, repo, score}`. reveal_id is null when idle (no fresh reveal)
        — the overlay fires once per new reveal_id. Read-only; fail-safe to idle."""
        return JSONResponse(_read_score_reveal(_score_reveal_path))

    @app.get("/overlay/repo_card")
    async def overlay_repo_card_page():  # type: ignore[no-untyped-def]
        """Repo-card OBS overlay — persistent corner card showing the CURRENT
        repo being roasted, with a verdict-score slot that slams in when the
        avatar speaks the score and fades after the reveal window. Add to OBS
        as a 1920x1080 browser source. Tune via URL:
            ?pos=top-left|top-right|bottom-left|bottom-right  (default top-left)
            ?demo=84&repo=astral-sh/ruff&user=alice            preview without the loop
        Fresh-from-disk like the other overlays."""
        repo_card_html_path = Path(__file__).parent / "repo_card.html"
        if not repo_card_html_path.is_file():
            return Response(status_code=404, content="repo_card.html not found", media_type="text/plain")
        return HTMLResponse(repo_card_html_path.read_text(encoding="utf-8"))

    @app.get("/overlay/repo_card_data")
    async def overlay_repo_card_data():  # type: ignore[no-untyped-def]
        """Combined data feed for the repo-card overlay:
            {
              "current": {"repo_slug": "...", "submitter": "..."|null} | null,
              "reveal":  {"reveal_id": "...", "repo": "...", "score": N} | null
            }
        Wraps the existing now_roasting + score_reveal state files so the
        overlay only needs ONE poll per tick. Read-only; fail-safe (both halves
        independently degrade to None on missing/stale/corrupt state)."""
        now = _read_now_roasting_published(_now_roasting_path)
        reveal = _read_score_reveal(_score_reveal_path)
        current = None
        if now is not None and now.get("repo"):
            current = {"repo_slug": now["repo"], "submitter": now.get("user")}
        reveal_out = None
        if reveal.get("reveal_id"):
            reveal_out = {
                "reveal_id": reveal["reveal_id"],
                "repo": reveal.get("repo", ""),
                "score": int(reveal.get("score", 0)),
            }
        return JSONResponse({"current": current, "reveal": reveal_out})

    @app.get("/overlay/chat_queue")
    async def overlay_chat_queue_data():  # type: ignore[no-untyped-def]
        """JSON feed for the queue overlay. Reads the chat_ingester's
        SQLite queue READ-ONLY. Fail-safe: a missing DB / missing table /
        any sqlite error returns an empty queue (never 500, never breaks
        the OBS source). The autonomous show runs fine with no chat
        queue — the overlay just stays hidden.

        Shape:
          {
            "now_roasting": {"user": ..., "repo": ...} | null,  # last fired
            "up_next":      [{"user": ..., "repo": ...}, ...],   # pending, FIFO
            "queue_depth":  int
          }
        """
        return JSONResponse(_read_chat_queue_overlay(
            _chat_queue_db_path,
            now_roasting_state_path=_now_roasting_path,
        ))

    @app.get("/overlay/leaderboard")
    async def overlay_leaderboard_page():  # type: ignore[no-untyped-def]
        """Leaderboard OBS overlay — podium of the top (or bottom) repo
        verdicts. Full-canvas browser source; the panel positions itself.
        Tune from the URL: ?mode=top|shame, ?pos=left|right|center, ?n=,
        ?title=. Fresh-from-disk like the other overlays."""
        if not leaderboard_html_path.is_file():
            return Response(
                status_code=404,
                content="leaderboard.html not found",
                media_type="text/plain",
            )
        html = leaderboard_html_path.read_text(encoding="utf-8").replace(
            "{{POLL_MS}}", str(cfg.current_hls_poll_interval_ms)
        )
        return HTMLResponse(html)

    @app.get("/overlay/leaderboard_data")
    async def overlay_leaderboard_data(mode: str = "top", n: int = 5):  # type: ignore[no-untyped-def]
        """JSON feed for the leaderboard overlay. Reads the verdict store
        (verdicts.sqlite) READ-ONLY. Fail-safe: missing/empty/corrupt → an
        empty board (never 500). mode=top|shame; n=1..6 (latest per repo)."""
        return JSONResponse(
            _read_leaderboard_overlay(_verdicts_db_path, mode=mode, limit=n)
        )

    @app.get("/overlay/show_stats")
    async def overlay_show_stats_page():  # type: ignore[no-untyped-def]
        """Show-stats OBS overlay — running counters of the session
        (roasts so far, repos covered, average score, today's count).
        Full-canvas browser source; the strip positions itself."""
        stats_html_path = Path(__file__).parent / "show_stats.html"
        if not stats_html_path.is_file():
            return Response(
                status_code=404,
                content="show_stats.html not found",
                media_type="text/plain",
            )
        html = stats_html_path.read_text(encoding="utf-8").replace(
            "{{POLL_MS}}", str(cfg.current_hls_poll_interval_ms)
        )
        return HTMLResponse(html)

    @app.get("/overlay/show_stats_data")
    async def overlay_show_stats_data():  # type: ignore[no-untyped-def]
        """JSON feed for the show-stats overlay. Reads the verdict store
        (verdicts.sqlite) READ-ONLY. Fail-safe — missing/empty/corrupt →
        zero counters (never 500)."""
        return JSONResponse(_read_show_stats(_verdicts_db_path))

    @app.get("/activity/segments")
    async def activity_segments():  # type: ignore[no-untyped-def]
        """SSE push of segment events for the activity screen + Module 3.

        On connect: if a marker has been recorded since boot, emit that
        as the initial event so a refreshed activity page (or a
        restarted Module 3) picks up the current state immediately. Then
        emit one `segment_change` event per new marker.

        Keep-alive comments every 15s, same pattern as /control/sessions."""
        return StreamingResponse(
            _activity_segments_sse(activity_state, stop_event=supervisor._stop),  # noqa: SLF001
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/activity/screenshot/{cache_key}.png")
    async def activity_screenshot(cache_key: str):  # type: ignore[no-untyped-def]
        """Serves a Playwright PNG written by Module 3 to the shared cache
        dir. 404 if not in cache — the activity HTML's <img> onerror
        handler falls through to the "Reviewing: {url}" card."""
        # Strict key shape — cache keys are 16 hex chars from sha1-prefix.
        # Reject anything else so we don't enable path traversal.
        if not _CACHE_KEY_PATTERN.match(cache_key):
            return Response(status_code=400)
        path = cfg.activity_cache_dir / f"{cache_key}.png"
        if not path.is_file():
            return Response(status_code=404)
        return Response(
            content=path.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=60"},
        )

    @app.get("/producer/words")
    async def producer_words():  # type: ignore[no-untyped-def]
        """SSE proxy of the active session's HeyGen word stream.

        Survives recovery: when supervisor.current_session changes mid-flight,
        emits a structured SSE event
            event: swap
            data: {"new_session_id":"...","previous_session_id":"...","reason":"recovery"}
        before re-subscribing to the new session's upstream. Module 2's
        word_tracker listens for `swap` events to reset its cursor.
        """
        return StreamingResponse(
            _proxy_words_sse(supervisor, cfg),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


# ─── /control/sessions SSE implementation ──────────────────────────────────


# How often the SSE generator wakes to check `supervisor.hls_version`. Faster
# than 1s would catch rotations sooner but spin CPU during quiet periods.
# 500ms keeps perceived swap latency under 1s in the worst case.
_CONTROL_SESSIONS_POLL_INTERVAL_SEC = 0.5

# How often to emit `:` keep-alive comments when no events are firing.
# Long enough that the bytes/sec impact is negligible during a 4h soak;
# short enough that intermediate proxies / OBS CEF don't drop the socket.
_CONTROL_SESSIONS_KEEPALIVE_INTERVAL_SEC = 15.0


async def _control_sessions_sse(supervisor: SessionSupervisor):
    """SSE generator for /control/sessions. Tracks (session_id, hls_version)
    and emits one `session_change` event per real transition. Initial
    iteration emits the current session if one is up (or waits — the
    wrapper page handles the gap gracefully).

    Loop runs until supervisor stop fires or the client disconnects
    (asyncio.CancelledError surfaces from the consumer awaiting the
    generator)."""
    last_session_id: str | None = None
    last_version: int | None = None
    last_keepalive_at = time.monotonic()

    while not supervisor._stop.is_set():  # noqa: SLF001 — internal stop flag is intentional here
        session = supervisor.current_session
        if session is not None and session.last_status == "streaming" and session.hls_url:
            current_id = session.stream_id
            current_version = supervisor.hls_version
            if current_id != last_session_id or current_version != last_version:
                payload = json.dumps({
                    "session_id": current_id,
                    "hls_url": session.hls_url,
                    "version": current_version,
                })
                yield f"event: session_change\ndata: {payload}\n\n"
                logger.info(
                    "control_sessions.session_change_emitted",
                    extra={
                        "session_id": current_id,
                        "version": current_version,
                        "previous_session_id": last_session_id,
                        "previous_version": last_version,
                    },
                )
                last_session_id = current_id
                last_version = current_version
                last_keepalive_at = time.monotonic()

        # Keep-alive comment during quiet periods. Prevents idle-timeout
        # disconnects in intermediate proxies (Cloudflare, nginx default
        # config) and in OBS Browser Source CEF.
        if time.monotonic() - last_keepalive_at >= _CONTROL_SESSIONS_KEEPALIVE_INTERVAL_SEC:
            yield ": keepalive\n\n"
            last_keepalive_at = time.monotonic()

        try:
            await asyncio.wait_for(
                supervisor._stop.wait(),  # noqa: SLF001
                timeout=_CONTROL_SESSIONS_POLL_INTERVAL_SEC,
            )
            return  # stop fired
        except asyncio.TimeoutError:
            continue


# ─── /producer/session_clock SSE implementation ──────────────────────────


_SESSION_CLOCK_POLL_INTERVAL_SEC = 0.25
_SESSION_CLOCK_KEEPALIVE_INTERVAL_SEC = 15.0


async def _session_clock_sse(session_clock: SessionClock, stop_event: asyncio.Event | None = None):
    """SSE generator for /producer/session_clock. Same shape as the other
    SSE generators: track last emitted version, poll for changes, emit on
    advance.

    Polls faster than the other generators (250ms vs 500ms) because the
    anchor is timing-sensitive — word_tracker uses it for wall-clock
    scheduling, so the longer the lag between wrapper POST and Module 2
    receive, the more anchor staleness creeps into early marker fires."""
    last_version = -1
    last_keepalive_at = time.monotonic()

    while not _sse_stop_requested(stop_event):
        current_version = session_clock.version
        if current_version > last_version and session_clock.anchor is not None:
            payload = json.dumps(session_clock.anchor.to_payload())
            yield f"event: clock_anchor\ndata: {payload}\n\n"
            logger.debug(
                "session_clock.event_emitted",
                extra={
                    "version": current_version,
                    "session_id": session_clock.anchor.session_id,
                },
            )
            last_version = current_version
            last_keepalive_at = time.monotonic()

        if time.monotonic() - last_keepalive_at >= _SESSION_CLOCK_KEEPALIVE_INTERVAL_SEC:
            yield ": keepalive\n\n"
            last_keepalive_at = time.monotonic()

        if await _sleep_or_stop(stop_event, _SESSION_CLOCK_POLL_INTERVAL_SEC):
            return


# ─── /activity/segments SSE implementation ────────────────────────────────


# Poll cadence and keep-alive cadence for the activity-segments SSE. Same
# tuning rationale as /control/sessions: faster than 1s wastes CPU during
# quiet periods; 500ms keeps perceived segment-change latency under 1s.
_ACTIVITY_SEGMENTS_POLL_INTERVAL_SEC = 0.5
_ACTIVITY_SEGMENTS_KEEPALIVE_INTERVAL_SEC = 15.0


async def _activity_segments_sse(activity_state: ActivityState, stop_event: asyncio.Event | None = None):
    """SSE generator for /activity/segments. Tracks the last marker
    `version` we emitted; when the buffered version advances (Module 2
    POSTed a new marker_fired), emit each queued `segment_change` event
    in order.

    Initial event: if a marker has already been recorded since boot,
    fire it on connect so the activity HTML picks up current state on
    refresh. Otherwise wait quietly until the first marker arrives.

    Pattern mirrors _control_sessions_sse for consistency."""
    last_version = activity_state.version
    last_keepalive_at = time.monotonic()

    if activity_state.last_event is not None:
        payload = json.dumps(activity_state.last_event.to_payload())
        yield f"event: segment_change\ndata: {payload}\n\n"
        logger.info(
            "activity_segments.initial_event_emitted",
            extra={
                "version": last_version,
                "marker_type": activity_state.last_event.marker_type,
                "cache_key": activity_state.last_event.cache_key,
            },
        )
        last_keepalive_at = time.monotonic()

    while not _sse_stop_requested(stop_event):
        for versioned_event in activity_state.events_after(last_version):
            payload = json.dumps(versioned_event.event.to_payload())
            yield f"event: segment_change\ndata: {payload}\n\n"
            logger.info(
                "activity_segments.event_emitted",
                extra={
                    "version": versioned_event.version,
                    "marker_type": versioned_event.event.marker_type,
                    "cache_key": versioned_event.event.cache_key,
                },
            )
            last_version = versioned_event.version
            last_keepalive_at = time.monotonic()

        if time.monotonic() - last_keepalive_at >= _ACTIVITY_SEGMENTS_KEEPALIVE_INTERVAL_SEC:
            yield ": keepalive\n\n"
            last_keepalive_at = time.monotonic()

        if await _sleep_or_stop(stop_event, _ACTIVITY_SEGMENTS_POLL_INTERVAL_SEC):
            return


def _sse_stop_requested(stop_event: asyncio.Event | None) -> bool:
    return stop_event is not None and stop_event.is_set()


async def _sleep_or_stop(stop_event: asyncio.Event | None, seconds: float) -> bool:
    if stop_event is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


# ─── /producer/words SSE proxy implementation ──────────────────────────────


# How often to re-check for an active session when none is available, and how
# often to reconnect after an upstream error. Short enough that recovery (~15s)
# is responsive without spinning when canary is down.
_WORDS_PROXY_POLL_INTERVAL_SEC = 1.0
_WORDS_PROXY_RECONNECT_BACKOFF_SEC = 1.0


# Voice-control bracket tags the showrunner sends in spoken_text. If HeyGen
# emits them as word events (rather than interpreting them as prosody hints),
# the captions overlay would render "[deadpan]" as visible text. This regex
# matches any word that consists ENTIRELY of one bracket token (optionally
# punctuated). Keeping it intentionally broad — any "[whatever]" word slips
# through and we'd rather drop a few stray tokens from captions than have
# them visible.
_CAPTION_BRACKET_WORD_RE = re.compile(r'^\[[^\]\[]+\][.!?,;:]*$')


def _max_word_end_in_chunk(chunk: str) -> float:
    """The largest word `end` (media-time sec) in an SSE words chunk, or 0.0.
    Used to track the REAL buffered-audio top for the runway (2026-06-03) — the
    words stream is HeyGen's actual TTS timing, which the words/2.5 estimate
    under-counts. Parse-tolerant: any unparseable frame contributes nothing."""
    if "data:" not in chunk:
        return 0.0
    best = 0.0
    for line in chunk.split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[len("data:"):].lstrip())
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        for w in payload.get("words") or ():
            if isinstance(w, dict) and isinstance(w.get("end"), (int, float)):
                best = max(best, float(w["end"]))
    return best


def _strip_bracket_words_from_chunk(chunk: str) -> str:
    """Filter bracket-only `tag.word` events out of an SSE chunk.

    The upstream `/v3/avatar-realtime/{id}/words` stream emits JSON
    objects shaped like `{"words":[{"word":"[deadpan]","start":..,"end":..}]}`
    when HeyGen pronounces a tag literally. Captions clients subscribe to
    this stream verbatim, so we filter on the proxy side instead of
    asking every client to know about bracket words.

    The chunk is one or more SSE frames (`event: x\\ndata: y\\n\\n`). We parse
    each `data:` payload as JSON, remove any word whose `word` field
    matches `_CAPTION_BRACKET_WORD_RE`, and re-serialize. Frames we can't
    parse pass through untouched (so we never accidentally swallow
    non-words events like `event: swap`).
    """
    if "data:" not in chunk:
        return chunk
    out_frames: list[str] = []
    for frame in chunk.split("\n\n"):
        if not frame.strip():
            out_frames.append("")
            continue
        # An SSE frame: optional `event:` line + one or more `data:` lines.
        lines = frame.split("\n")
        rebuilt_lines: list[str] = []
        modified = False
        for line in lines:
            if not line.startswith("data:"):
                rebuilt_lines.append(line)
                continue
            data_str = line[len("data:"):].lstrip()
            try:
                payload = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                rebuilt_lines.append(line)
                continue
            if not isinstance(payload, dict) or "words" not in payload:
                rebuilt_lines.append(line)
                continue
            words = payload.get("words")
            if not isinstance(words, list):
                rebuilt_lines.append(line)
                continue
            filtered = [
                w for w in words
                if not (isinstance(w, dict)
                        and isinstance(w.get("word"), str)
                        and _CAPTION_BRACKET_WORD_RE.match(w["word"].strip()))
            ]
            if len(filtered) == len(words):
                rebuilt_lines.append(line)
                continue
            modified = True
            new_payload = {**payload, "words": filtered}
            rebuilt_lines.append("data: " + json.dumps(new_payload))
        if modified:
            logger.debug(
                "producer_words.bracket_words_stripped",
                extra={"removed_count": len(lines) - len(rebuilt_lines)},
            )
        out_frames.append("\n".join(rebuilt_lines))
    return "\n\n".join(out_frames)


async def _proxy_words_sse(supervisor: SessionSupervisor, cfg: Config):
    """Generator that yields SSE bytes/strings to the client. Outer loop
    handles session swaps and upstream reconnects; inner loop streams
    upstream chunks while the current session is unchanged.

    Stops when the supervisor stops (graceful daemon shutdown).
    """
    last_session_id: str | None = None
    headers = {"x-api-key": cfg.api_key, "Accept": "text/event-stream"}

    while not supervisor._stop.is_set():  # noqa: SLF001  — internal stop flag is safe here
        session = supervisor.current_session
        if session is None or session.last_status != "streaming":
            # No active session right now. Send a comment keep-alive so the
            # client connection doesn't time out, then re-poll.
            yield ": waiting-for-session\n\n"
            await asyncio.sleep(_WORDS_PROXY_POLL_INTERVAL_SEC)
            continue

        current_id = session.stream_id
        if current_id != last_session_id:
            # Emit the swap on EVERY (re)connect's first session, not just on a
            # mid-stream rotation. `last_session_id` is None on a fresh
            # connection, so a client that RECONNECTED after an M1 PROCESS
            # restart (new session, brand-new SSE) used to get NO swap event —
            # the word_tracker then stayed pinned to the dead session_id and
            # never fired another cue (verified 2026-06-04: the browser froze
            # for the rest of the run after an M1 restart while speech kept
            # flowing). Emitting on connect lets the client re-sync. The
            # word_tracker no-ops a swap whose new_session_id == its current id,
            # so a same-session reconnect doesn't needlessly abandon segments.
            payload = json.dumps(
                {
                    "new_session_id": current_id,
                    "previous_session_id": last_session_id,
                    "reason": "recovery" if last_session_id is not None else "connect",
                }
            )
            yield f"event: swap\ndata: {payload}\n\n"
            logger.info(
                "producer_words.swap_emitted",
                extra={
                    "new_session_id": current_id,
                    "previous_session_id": last_session_id,
                    "reason": "recovery" if last_session_id is not None else "connect",
                },
            )
        last_session_id = current_id

        upstream_url = f"{cfg.api_base_url}/v3/avatar-realtime/{current_id}/words"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)) as upstream:
                async with upstream.stream("GET", upstream_url, headers=headers) as resp:
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode("utf-8", errors="replace")[:200]
                        logger.warning(
                            "producer_words.upstream_non_200",
                            extra={"status": resp.status_code, "stream_id": current_id, "body": body},
                        )
                        await asyncio.sleep(_WORDS_PROXY_RECONNECT_BACKOFF_SEC)
                        continue

                    async for chunk in resp.aiter_text():
                        if supervisor._stop.is_set():  # noqa: SLF001
                            return
                        # Session may have rolled over between chunks; if so,
                        # discard this chunk (it belongs to the dead session)
                        # and break out so the outer loop emits `event: swap`
                        # before any further bytes flow.
                        live = supervisor.current_session
                        if live is None or live.stream_id != current_id:
                            logger.info(
                                "producer_words.session_changed_mid_stream",
                                extra={"was": current_id, "now": live.stream_id if live else None},
                            )
                            break
                        if chunk:
                            # Track the REAL buffered-audio top for the runway
                            # (2026-06-03): the max word `end` is HeyGen's actual
                            # TTS'd position, which the words/2.5 estimate
                            # under-counts → over-push. Stored on the live session;
                            # the runway uses max(estimate, this). Monotonic max.
                            we = _max_word_end_in_chunk(chunk)
                            if we > 0:
                                # Stream is alive — stamp freshness for the
                                # backlog-gate fuse (any word, not just a new max).
                                live.latest_word_end_at_monotonic = time.monotonic()
                            if we > live.latest_word_end_sec:
                                live.latest_word_end_sec = we
                            # Strip bracket-only word events ("[deadpan]" etc.)
                            # from the captions stream — they're voice-control
                            # tags the showrunner sends in the script and HeyGen
                            # may emit as literal words if it doesn't interpret
                            # them. See _strip_bracket_words_from_chunk above.
                            yield _strip_bracket_words_from_chunk(chunk)
        except (httpx.NetworkError, httpx.TimeoutException) as e:
            logger.warning(
                "producer_words.upstream_network_error",
                extra={"error_type": type(e).__name__, "error": str(e), "stream_id": current_id},
            )
            await asyncio.sleep(_WORDS_PROXY_RECONNECT_BACKOFF_SEC)
        except asyncio.CancelledError:
            # Client disconnected or supervisor stopping. Clean exit.
            return
        except Exception:
            logger.exception("producer_words.unexpected_error", extra={"stream_id": current_id})
            await asyncio.sleep(_WORDS_PROXY_RECONNECT_BACKOFF_SEC)
