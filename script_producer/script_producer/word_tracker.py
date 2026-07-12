"""Word tracker — subscribes to Module 1's /producer/words SSE, fires markers.

Per MODULE_2_ARCHITECTURE.md §7:
- Each incoming word advances a `char_cursor` over the *stripped* script text.
- When the cursor crosses a marker's `char_offset`, fire the marker.
- Phase 1: marker firings are appended to a JSONL log. Module 3's eventual
  visual layer will replace the JSONL sink with a WebSocket broadcaster.
- Phase 2 wires `[SEG_END]` to the SQLite state transition + covered_repos
  insertion. Phase 1 just records the event in the log.

The SSE format Module 1 exposes:
- Default `data:` frames carry WordBatch JSON: `{"words":[{"word","start","end"},...]}`
- `event: swap` frames signal a session swap; payload is JSON with
  `{new_session_id, previous_session_id, reason}` — our cursor resets and
  the current segment, if any, is abandoned (Phase 2 will record this in SQLite).

For alignment we operate on the accepted-script FIFO. Module 1 speaks pushed
segments in order, so the tracker promotes the next segment only after the
current segment's text and markers have been consumed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import cues, markers
from .config import Config
from .persistence import Persistence


logger = logging.getLogger(__name__)


# Lookahead window for the word-to-character cursor advance (per §7).
_LOOKAHEAD_CHARS = 200
_START_CONFIRM_TOKENS = 3
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9']+")
_SSML_TOKEN_RE = re.compile(r"^<[^>]+>$")
_VOICE_CONTROL_TOKEN_RE = re.compile(
    r"^\[(?:"
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|sarcastic|curious|excited|mischievously|"
    r"snorts?|hesitates|pause"
    r")\]$",
    re.IGNORECASE,
)

# Module 3 integration: word_tracker pushes SEG_START / SEG_END events
# to Module 1's /producer/marker_fired so the activity-screen daemon can
# react. Fire-and-forget — failures don't block the word-tracking path.
#
# Alarm-grade counter per MODULE_3_ARCHITECTURE.md §7 signoff:
# WARNING on every failure; escalate to ERROR if the failure rate
# exceeds 5 failures in any rolling 10-minute window. Same pattern as
# Module 1's corpus_fallback_alarm and tier_router's last_resort_alarm.
_MARKER_FIRE_ALARM_THRESHOLD = 5
_MARKER_FIRE_ALARM_WINDOW_SEC = 600.0
_MARKER_FIRE_TIMEOUT_SEC = 2.0

# Playback-anchor scheduling (path A). The wrapper page POSTs an anchor sample
# at `playing` and every ~10s; Module 1 broadcasts via /producer/session_clock
# SSE. We use the browser/player anchor to compute the wall-clock fire time
# for each marker so the activity-screen swap aligns with the avatar in OBS,
# instead of firing when HeyGen's word SSE emits ahead of playback.
#
# If no matching player anchor is available, markers do not fire. The browser
# action must be driven by the HLS player clock or reported as a sync failure;
# fixed wall-clock fallbacks make the stream look "successful" while lying
# about speech/video alignment.
# Drift threshold for log severity. Below: INFO. Above: WARNING. >1s suggests
# the anchor mapping has gone wrong or asyncio scheduler is severely backlogged.
_MARKER_ALIGNMENT_DRIFT_WARN_MS = 100.0
_MARKER_ALIGNMENT_DRIFT_ALARM_MS = 1000.0
_PLAYER_CLOCK_POLL_SEC = 0.05
_PLAYER_CLOCK_STALL_EPSILON_SEC = 0.05
_PLAYER_CLOCK_ANCHOR_MAX_AGE_MS = 2_000.0
_MARKER_PUNCTUATION_GAP_TOLERANCE_CHARS = 3
_PREFIX_CONFIRM_TIMEOUT_SEC = 45.0
_TRACKING_WATCHDOG_POLL_SEC = 1.0

# Blind cue fallback. When word-alignment fails but the avatar is demonstrably
# speaking the active segment (words have arrived since it became active) and
# the prefix gate still hasn't confirmed after this many seconds, fire the
# segment's cues best-effort instead of letting _PREFIX_CONFIRM_TIMEOUT_SEC
# drop ALL of them. A mistimed cue keeps the browser on the right repo/section;
# a dropped cue freezes the browser while the avatar keeps talking.
#
# Verified 2026-06-04 soak: 96 prefix_timeouts dropped every cue for their
# segments → frozen browser while the avatar narrated on. Must comfortably
# exceed normal prefix-confirm latency (the first ~3 spoken tokens, a few
# seconds of speech + pipeline lag) so healthy segments never hit this path.
_SEGMENT_CUE_FALLBACK_SEC = 8.0


def _compute_marker_schedule(
    *,
    anchor: dict | None,
    current_session_id: str | None,
    word_start_sec: object,
    now_ms: float,
) -> tuple[float | None, str]:
    """Return `(scheduled_wall_ms, path)` for a marker fire.

    The primary path intentionally uses `wall_time_at_session_t0_ms`, the
    browser/player-derived anchor from the HLS element. A supervisor-derived
    "HeyGen t0" estimate may exist in older payloads, but it is not precise
    enough for OBS-visible sync because `status=streaming` is not playback.
    """
    if (
        anchor is not None
        and current_session_id is not None
        and anchor.get("session_id") == current_session_id
        and isinstance(word_start_sec, (int, float))
    ):
        try:
            player_t0_ms = float(anchor["wall_time_at_session_t0_ms"])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            return player_t0_ms + float(word_start_sec) * 1000.0, "A-player"

    return None, "no-player-clock"


def _player_time_sec_from_anchor(*, anchor: dict | None, current_session_id: str | None, now_ms: float) -> float | None:
    """Return the latest wrapper-observed media time for the current session.

    Prefer the sampled video.currentTime itself. During an HLS stall the wrapper
    keeps posting fresh samples with the same currentTime, so this value freezes
    exactly like the OBS-visible player. Older anchor payloads can still be
    interpreted through wall_time_at_session_t0_ms, but only when no sampled
    currentTime is present.
    """
    if anchor is None or current_session_id is None or anchor.get("session_id") != current_session_id:
        return None

    sampled_at = anchor.get("sampled_at_wall_ms")
    if isinstance(sampled_at, (int, float)):
        age_ms = now_ms - float(sampled_at)
        if age_ms < -1_000.0 or age_ms > _PLAYER_CLOCK_ANCHOR_MAX_AGE_MS:
            return None

    sample_current_time = anchor.get("sample_video_current_time_sec")
    if isinstance(sample_current_time, (int, float)):
        return float(sample_current_time)

    try:
        player_t0_ms = float(anchor["wall_time_at_session_t0_ms"])
    except (KeyError, TypeError, ValueError):
        return None
    return (now_ms - player_t0_ms) / 1000.0


def _marker_lead_ms(m: markers.Marker) -> int:
    """Return cue-specific schedule offset in milliseconds.

    Negative values make visual prep actions, like cursor movement, start
    slightly before the anchor word. Invalid cue payloads fall back to zero:
    the marker still fires, and the downstream event can decide whether to
    ignore the malformed payload.
    """
    if m.type != "CUE" or not m.payload:
        return 0
    try:
        return cues.parse_payload(m.payload).lead_ms
    except cues.CuePayloadError:
        logger.warning(
            "word_tracker.cue_payload_invalid",
            extra={"payload": m.payload[:200]},
        )
        return 0


@dataclass
class _WordToken:
    text: str
    start: int
    end: int


def _word_tokens(text: str) -> list[_WordToken]:
    return [_WordToken(m.group(0), m.start(), m.end()) for m in _WORD_TOKEN_RE.finditer(text)]


def _is_alignment_control_token(word: str) -> bool:
    """Provider control tokens should not advance the spoken-text cursor."""
    stripped = word.strip()
    return bool(_SSML_TOKEN_RE.match(stripped) or _VOICE_CONTROL_TOKEN_RE.match(stripped))


@dataclass
class _ActiveSegment:
    """The script the avatar is currently speaking, from this tracker's POV."""

    segment_id: str
    stripped_text: str
    markers: list[markers.Marker]  # sorted by char_offset
    repo_url: str | None = None    # None for patter segments
    char_cursor: int = 0
    next_marker_idx: int = 0
    started_at: float = field(default_factory=time.monotonic)
    start_tokens: list[_WordToken] = field(default_factory=list)
    start_token_idx: int = 0
    prefix_confirmed: bool = False
    last_word_at: float = field(default_factory=time.monotonic)
    # True once any word event has been routed to this segment (matched or
    # not). Distinguishes "the avatar is speaking this but the prefix won't
    # confirm" (→ blind cue fallback) from "no words ever arrived, session
    # died / never spoken" (→ abandon). Set in _advance_cursor_token.
    saw_words: bool = False

    def __post_init__(self) -> None:
        self.start_tokens = _word_tokens(self.stripped_text)[:_START_CONFIRM_TOKENS]
        self.prefix_confirmed = not self.start_tokens


def _segment_tracking_complete(seg: _ActiveSegment) -> bool:
    tokens = _word_tokens(seg.stripped_text)
    end_cursor = tokens[-1].end if tokens else len(seg.stripped_text)
    return (
        seg.prefix_confirmed
        and seg.char_cursor >= end_cursor
        and seg.next_marker_idx >= len(seg.markers)
    )


def _marker_crossed(seg: _ActiveSegment, marker: markers.Marker) -> bool:
    if marker.char_offset <= seg.char_cursor:
        return True
    gap = seg.stripped_text[seg.char_cursor:marker.char_offset]
    if not gap or len(gap) > _MARKER_PUNCTUATION_GAP_TOLERANCE_CHARS:
        return False
    return any(not ch.isspace() for ch in gap) and all(not ch.isalnum() for ch in gap)


class WordTracker:
    """SSE consumer + marker correlator. One instance per producer process.

    It consumes word SSE, fires markers as crossed, writes JSONL, and tracks
    pushed segments as a FIFO. Module 1 can accept the next script before the
    avatar speaks the previous one; replacing the active tracker at append time
    drops browser cues. Queueing preserves spoken order while still allowing a
    small HeyGen runway.
    """

    def __init__(
        self,
        *,
        cfg: Config,
        persistence: Persistence | None = None,
        on_segment_abandoned: Callable[[str, str, dict[str, Any]], Awaitable[None] | None] | None = None,
    ):
        self._cfg = cfg
        self._persistence = persistence
        self._stop = asyncio.Event()
        # Marker-fire failure tracking (Module 3 integration). Window-keyed
        # counter so the alarm fires at the right rate even on session-long
        # runs. Deque of failure-times-monotonic; we evict entries older
        # than _MARKER_FIRE_ALARM_WINDOW_SEC before each check.
        from collections import deque
        self._marker_fire_failures: deque[float] = deque()
        self._marker_fire_alarm_active: bool = False
        # Long read timeouts: SSE is intentionally long-lived. We rely on
        # Module 1's keep-alive comment frames to keep the socket alive
        # during quiet periods.
        self._http = httpx.AsyncClient(
            base_url=cfg.orchestrator_base_url,
            timeout=httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0),
        )
        self._active: _ActiveSegment | None = None
        self._pending_segments: deque[_ActiveSegment] = deque()
        self._active_lock = asyncio.Lock()
        self._on_segment_abandoned = on_segment_abandoned
        # JSONL sink for marker events. Lazily opened on first event.
        self._marker_log_path = cfg.marker_events_log_path
        # Audio-anchor state. Updated by the /producer/session_clock SSE
        # subscriber task; read at marker-schedule time. None until first
        # matching-session anchor lands. Keep a small per-session map because
        # stale wrapper/player tabs can still
        # post old-session anchors while the active stream has moved on.
        self._latest_anchor: dict | None = None
        self._anchors_by_session: dict[str, dict] = {}
        # Current HeyGen session_id, as seen via /producer/words swap events.
        # The anchor is only valid when its session_id matches this.
        self._current_session_id: str | None = None
        # Pending scheduled marker tasks (one per marker not yet fired).
        # Cancelled on session swap. The set is mutated only on the event
        # loop, so no lock needed.
        self._pending_marker_tasks: set[asyncio.Task] = set()

    async def aclose(self) -> None:
        await self._http.aclose()

    def stop(self) -> None:
        self._stop.set()

    # ─── Public: producer feeds active segment in ───────────────────────

    async def set_active_segment(
        self,
        segment_id: str,
        stripped_text: str,
        markers_json: str,
        repo_url: str | None = None,
    ) -> None:
        """Called when a new script is accepted by Module 1.

        Module 1 speaks accepted segments in append order. Keep that same
        order here instead of replacing the active tracker immediately.
        """
        ms = markers.from_json(markers_json) if markers_json else []
        ms_sorted = sorted(ms, key=lambda m: m.char_offset)
        segment = _ActiveSegment(
            segment_id=segment_id,
            stripped_text=stripped_text,
            markers=ms_sorted,
            repo_url=repo_url,
            char_cursor=0,
            next_marker_idx=0,
        )
        async with self._active_lock:
            if self._active is None:
                self._active = segment
                logger.info(
                    "word_tracker.segment_activated",
                    extra={"segment_id": segment_id, "pending_segments": len(self._pending_segments)},
                )
                return
            if self._active.segment_id == segment_id:
                self._active = segment
                logger.info(
                    "word_tracker.segment_replaced",
                    extra={"segment_id": segment_id, "pending_segments": len(self._pending_segments)},
                )
                return
            for pending in self._pending_segments:
                if pending.segment_id == segment_id:
                    logger.info(
                        "word_tracker.segment_already_pending",
                        extra={"segment_id": segment_id, "pending_segments": len(self._pending_segments)},
                    )
                    return
            self._pending_segments.append(segment)
            logger.info(
                "word_tracker.segment_queued",
                extra={
                    "segment_id": segment_id,
                    "active_segment_id": self._active.segment_id,
                    "pending_segments": len(self._pending_segments),
                },
            )

    # ─── Main loop ──────────────────────────────────────────────────────

    async def run(self) -> None:
        logger.info(
            "word_tracker.start",
            extra={
                "orchestrator": self._cfg.orchestrator_base_url,
                "marker_log_path": str(self._marker_log_path),
            },
        )
        self._marker_log_path.parent.mkdir(parents=True, exist_ok=True)
        # Run the session-clock subscriber in parallel with the words SSE
        # consumer. Both end when stop fires.
        clock_task = asyncio.create_task(
            self._run_session_clock_subscriber(),
            name="word_tracker.session_clock",
        )
        watchdog_task = asyncio.create_task(
            self._run_tracking_watchdog(),
            name="word_tracker.tracking_watchdog",
        )
        try:
            while not self._stop.is_set():
                try:
                    await self._connect_and_consume()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if self._stop.is_set():
                        break
                    logger.exception("word_tracker.connection_failed")
                if self._stop.is_set():
                    break
                # Reconnect backoff.
                await self._sleep(1.0)
        except asyncio.CancelledError:
            pass
        finally:
            for task in (clock_task, watchdog_task):
                task.cancel()
            for task in (clock_task, watchdog_task):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            logger.info("word_tracker.stop")

    async def _connect_and_consume(self) -> None:
        async with self._http.stream("GET", "/producer/words") as resp:
            if resp.status_code != 200:
                logger.warning(
                    "word_tracker.upstream_non_200",
                    extra={"status": resp.status_code},
                )
                return
            await self._consume(resp)

    async def _consume(self, resp: httpx.Response) -> None:
        """Parse the SSE byte stream. We do our own minimal SSE framing
        rather than pull in a dependency. Frames are separated by `\\n\\n`;
        each frame is a set of `field: value` lines."""
        buf = ""
        async for chunk in resp.aiter_text():
            if self._stop.is_set():
                return
            buf += chunk
            while "\n\n" in buf:
                frame, _, buf = buf.partition("\n\n")
                await self._handle_frame(frame)

    async def _handle_frame(self, frame: str) -> None:
        event_type = "message"
        data_parts: list[str] = []
        for line in frame.splitlines():
            if line.startswith(":"):
                continue  # comment / keepalive
            if line.startswith("event:"):
                event_type = line[len("event:"):].strip() or "message"
            elif line.startswith("data:"):
                data_parts.append(line[len("data:"):].lstrip())
        if not data_parts:
            return
        data = "\n".join(data_parts)

        if event_type == "swap":
            await self._handle_swap(data)
            return
        if event_type in ("end", "error"):
            logger.info("word_tracker.upstream_terminal", extra={"event": event_type, "data": data[:200]})
            return
        # Default frame — a WordBatch.
        await self._handle_word_batch(data)

    async def _handle_swap(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except Exception:
            logger.warning("word_tracker.swap_bad_json", extra={"data": data[:200]})
            return
        new_session_id = payload.get("new_session_id")
        if new_session_id is not None and new_session_id == self._current_session_id:
            # Same-session reconnect — NOT a real swap. M1 now emits an
            # on-connect swap for the CURRENT session too (so a client that
            # reconnected after an M1 process restart re-syncs); a words-SSE
            # network blip also reconnects to the same session. In both cases
            # nothing actually changed, so just refresh the anchor and return —
            # do NOT cancel pending cues or abandon the active/pending segments.
            self._latest_anchor = self._anchors_by_session.get(
                new_session_id, self._latest_anchor
            )
            logger.debug(
                "word_tracker.swap_same_session_noop",
                extra={"session_id": new_session_id},
            )
            return
        logger.info(
            "word_tracker.swap_received",
            extra={
                "new_session_id": new_session_id,
                "previous_session_id": payload.get("previous_session_id"),
                "reason": payload.get("reason"),
                "pending_marker_tasks_cancelled": len(self._pending_marker_tasks),
            },
        )
        # Cancel any marker fires scheduled for the dying session — their
        # wall-clock anchor was tied to the old session's audio timeline,
        # so firing them now would land mid-new-session and misalign.
        for task in list(self._pending_marker_tasks):
            task.cancel()
        self._pending_marker_tasks.clear()
        self._current_session_id = new_session_id
        self._latest_anchor = self._anchors_by_session.get(new_session_id)
        async with self._active_lock:
            if self._active is not None:
                # The script we were tracking is gone with the dead session.
                # Notify the owning showrunner so it can fail the scene
                # immediately instead of waiting for marker timeout.
                logger.info(
                    "word_tracker.active_segment_abandoned_on_swap",
                    extra={
                        "segment_id": self._active.segment_id,
                        "chars_consumed": self._active.char_cursor,
                        "markers_remaining": len(self._active.markers) - self._active.next_marker_idx,
                    },
                )
                await self._notify_segment_abandoned(
                    self._active.segment_id,
                    "session_swap",
                    {
                        "previous_session_id": payload.get("previous_session_id"),
                        "new_session_id": new_session_id,
                        "swap_reason": payload.get("reason"),
                        "chars_consumed": self._active.char_cursor,
                        "markers_remaining": len(self._active.markers) - self._active.next_marker_idx,
                        "active": True,
                    },
                )
                self._active = None
            abandoned_pending = len(self._pending_segments)
            for pending in list(self._pending_segments):
                await self._notify_segment_abandoned(
                    pending.segment_id,
                    "session_swap_pending",
                    {
                        "previous_session_id": payload.get("previous_session_id"),
                        "new_session_id": new_session_id,
                        "swap_reason": payload.get("reason"),
                        "chars_consumed": pending.char_cursor,
                        "markers_remaining": len(pending.markers) - pending.next_marker_idx,
                        "active": False,
                    },
                )
            self._pending_segments.clear()
            if abandoned_pending:
                logger.info(
                    "word_tracker.pending_segments_abandoned_on_swap",
                    extra={"pending_segments": abandoned_pending},
                )

    async def _notify_segment_abandoned(
        self,
        segment_id: str,
        reason: str,
        details: dict[str, Any],
    ) -> None:
        callback = getattr(self, "_on_segment_abandoned", None)
        if callback is None:
            return
        try:
            result = callback(segment_id, reason, details)
            if result is not None:
                await result
        except Exception:
            logger.exception(
                "word_tracker.segment_abandon_callback_failed",
                extra={"segment_id": segment_id, "reason": reason},
            )

    async def _handle_word_batch(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except Exception:
            return
        words = payload.get("words") or []
        if not words:
            return

        # ─── Sync diagnostic (transient) ────────────────────────────
        # For each batch, log how far in the future the first word
        # *should* play vs when we received the event. If the anchor +
        # word.start arithmetic is correct (per Jiajun: word.start is
        # video-relative), `lookahead_ms` should be roughly constant
        # across batches — that constant is the SSE lookahead the
        # pipeline ships with. If it varies wildly, the timestamps
        # aren't actually in the same clock space as our anchor.
        anchor = self._latest_anchor
        first_word = words[0]
        ws = first_word.get("start")
        if (
            anchor is not None
            and isinstance(ws, (int, float))
            and self._current_session_id is not None
            and anchor.get("session_id") == self._current_session_id
        ):
            now_wall_ms = time.time() * 1000.0
            player_anchor_ms = float(anchor["wall_time_at_session_t0_ms"])
            lookahead_player_ms = (player_anchor_ms + ws * 1000.0) - now_wall_ms
            logger.debug(
                "word_tracker.sync_diag",
                extra={
                    "first_word": first_word.get("word"),
                    "word_start_sec": round(ws, 3),
                    "lookahead_player_ms": round(lookahead_player_ms, 1),
                },
            )

        async with self._active_lock:
            for word_entry in words:
                self._advance_active_or_pending(word_entry)

    def _advance_active_or_pending(self, word_entry: dict) -> None:
        if self._active is None:
            self._promote_next_segment()
        if self._active is None:
            # No segment active. Either the script is the seed text from
            # Module 1 or a placeholder fallback sentence.
            return
        if _segment_tracking_complete(self._active):
            self._promote_next_segment()
        if self._active is None:
            return
        # 2026-05-28: peek-promote. When the active segment's cursor is at
        # or near its end, the next word may BELONG TO the next pending
        # segment but get consumed by the active seg via approximate-
        # advance (line 681). That eats the next segment's first prefix
        # token; the next segment then waits 45s for a prefix it will
        # never see, then prefix_timeout drops ALL of its markers.
        #
        # Verified live 2026-05-28 (ruff episode): seg 0001 cursor at 170
        # of 179 chars; word "Installation" (the first word of seg 0002)
        # arrived, didn't match seg 0001's last 9-char lookahead window,
        # was approx-advanced under seg 0001, and seg 0002's prefix gate
        # ("Installation"/"section"/"and") never confirmed → 13 markers
        # silently dropped across 4 downstream segments.
        #
        # Same class of bug as the merged-token fix in `_advance_cursor`
        # (line 604+); that handled the case where one word_entry's
        # sub-tokens straddle a boundary. This handles the case where
        # a SEPARATE word_entry's word belongs to the next segment.
        word = (word_entry.get("word") or "").strip()
        if word and self._word_belongs_to_next_segment(self._active, word):
            self._promote_next_segment()
            # `_promote_next_segment` is a no-op if pending is empty; we
            # already guarded that in `_word_belongs_to_next_segment`.
            if self._active is None:
                return
        self._advance_cursor(self._active, word_entry)

    def _word_belongs_to_next_segment(self, seg: "_ActiveSegment", word: str) -> bool:
        """True iff this word should advance the NEXT pending segment's
        prefix-gate rather than be consumed by the active segment.

        Triggers only when:
          (a) a pending segment exists,
          (b) the active segment's prefix has confirmed (we're not still
              hunting for the active's first words; the prefix-gate has
              its own reset/retry logic),
          (c) the active segment's char_cursor is at or past its last
              alphanumeric token's end (the avatar has spoken everything
              the active segment was supposed to say),
          (d) the word does NOT still appear in the active segment's
              remaining lookahead window (otherwise the avatar might be
              repeating one of the active seg's own words),
          (e) the next pending segment's first start_token EXACTLY
              matches this word.

        Conservative on purpose: we'd rather miss a peek-promote
        opportunity (falling back to the existing approx-advance +
        prefix_timeout 45s safety net) than promote prematurely and
        cut the active segment's tail short."""
        pending = getattr(self, "_pending_segments", None)
        if not pending:
            return False
        if not seg.prefix_confirmed:
            return False
        # Active seg is far from its end → word almost certainly belongs here.
        tokens = _word_tokens(seg.stripped_text)
        end_cursor = tokens[-1].end if tokens else len(seg.stripped_text)
        if seg.char_cursor < end_cursor:
            return False
        # Word still in active seg's lookahead? Prefer active.
        haystack_end = min(len(seg.stripped_text), seg.char_cursor + _LOOKAHEAD_CHARS)
        window = seg.stripped_text[seg.char_cursor:haystack_end].lower()
        if word.lower() in window:
            return False
        next_seg = pending[0]
        if not next_seg.start_tokens:
            return False
        return word.lower() == next_seg.start_tokens[0].text.lower()

    def _promote_next_segment(self) -> None:
        previous_id = self._active.segment_id if self._active is not None else None
        if not self._pending_segments:
            return
        self._active = self._pending_segments.popleft()
        self._active.started_at = time.monotonic()
        self._active.last_word_at = self._active.started_at
        logger.info(
            "word_tracker.segment_swapped",
            extra={
                "previous_segment_id": previous_id,
                "new_segment_id": self._active.segment_id,
                "pending_segments": len(self._pending_segments),
            },
        )

    def _advance_cursor(self, seg: _ActiveSegment, word_entry: dict) -> None:
        """Advance `char_cursor` for one word; fire any markers crossed.

        Promotes the active segment BETWEEN sub-tokens, not just between
        word entries. HeyGen can emit one raw word entry that straddles a
        segment boundary — for example, when seg N ends with `"... later."`
        and seg N+1 starts with `"'Graphs ..."`, the TTS may glue them into
        a single token `"later.'Graphs"`. Before this fix, all sub-tokens
        of that one word entry were routed to whichever segment was active
        at function-entry time. The next-segment sub-token (`Graphs`) got
        burned against the previous segment's char_cursor, then when the
        next word entry arrived the prefix-gate of seg N+1 was already
        expecting the *second* prefix token (`that`), so `Graphs` never
        confirmed the prefix and the segment timed out 45 s later — all
        of seg N+1's markers were dropped.

        The fix: after each sub-token, re-check whether the *current*
        active segment is complete, and if so promote BEFORE routing the
        next sub-token. The new-segment sub-token then reaches its own
        prefix-gate and confirms in order.

        The `seg` parameter is kept for call-site compatibility; we route
        each sub-token to `self._active` because the active segment may
        change mid-loop. Initial alignment with `seg` is preserved by the
        caller passing the current `self._active`.
        """
        raw_word = (word_entry.get("word") or "").strip()
        if not raw_word:
            return
        if _is_alignment_control_token(raw_word):
            return
        spoken_tokens = [token.text for token in _word_tokens(raw_word)]
        if not spoken_tokens:
            spoken_tokens = [raw_word]
        # Tracker-managed path uses `self._active` so promotion can happen
        # between sub-tokens. White-box test path (which calls this directly
        # without binding `self._active`) keeps single-segment semantics by
        # falling back to the passed `seg`.
        tracker_managed = getattr(self, "_active", None) is seg
        for sub_token in spoken_tokens:
            if tracker_managed:
                active = self._active
                if active is None:
                    return
                if _segment_tracking_complete(active):
                    if getattr(self, "_pending_segments", None):
                        self._promote_next_segment()
                        active = self._active
                        if active is None:
                            return
            else:
                active = seg
            self._advance_cursor_token(active, sub_token, word_entry)

    def _advance_cursor_token(self, seg: _ActiveSegment, word: str, word_entry: dict) -> None:
        word = word.strip()
        if not word:
            return
        seg.last_word_at = time.monotonic()
        if not seg.saw_words:
            # First spoken word of this segment — the viewer-facing
            # "avatar started saying it" moment. Reported to M1 so the
            # observability layer can compute push→spoken latency
            # (segments.first_word_utc − pushed_utc). Fire-and-forget;
            # reuses the marker_fired side channel. Only schedulable from
            # inside the tracker's loop — sync callers (unit tests) skip.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(self._post_marker_fired(
                    marker_type="SEG_FIRST_WORD",
                    payload=None,
                    repo_url=None,
                    segment_id=seg.segment_id,
                    at_wall_ms=time.time() * 1000.0,
                ))
        seg.saw_words = True
        if not seg.prefix_confirmed:
            if not self._advance_prefix_gate(seg, word):
                return
            self._schedule_crossed_markers(seg, word_entry)
            return

        # Skip ahead in seg.stripped_text starting at char_cursor; find this
        # word case-insensitively within the lookahead window. If not
        # found, approximate-advance by the word's character length to
        # avoid getting stuck.
        haystack_start = seg.char_cursor
        haystack_end = min(len(seg.stripped_text), seg.char_cursor + _LOOKAHEAD_CHARS)
        window = seg.stripped_text[haystack_start:haystack_end].lower()
        idx = window.find(word.lower())
        if idx >= 0:
            seg.char_cursor = haystack_start + idx + len(word)
        else:
            # Word elided / TTS contracted / SSML boundary token. Advance
            # by character length to keep the cursor moving. Markers within
            # the gap will still fire when the cursor crosses them on the
            # next match.
            seg.char_cursor = min(
                len(seg.stripped_text),
                seg.char_cursor + len(word),
            )

        # Schedule (don't fire yet) any markers whose char_offset is at or
        # before the new cursor. The actual fire happens via an asyncio
        # task that sleeps until the anchor-derived wall-clock fire time
        # — so the activity-screen swap (and other downstream effects)
        # land in sync with the avatar's mouth opening, not 5-10s ahead.
        self._schedule_crossed_markers(seg, word_entry)

    def _advance_prefix_gate(self, seg: _ActiveSegment, word: str) -> bool:
        """Ignore upstream words until the active segment's prefix appears.

        HeyGen can still be emitting word events for already-buffered filler
        after we arm a new segment. Advancing the cursor on those words makes
        visual cues fire against stale speech. Requiring the first few words
        of the new segment to arrive in order gives us a cheap segment-start
        confirmation without server-side segment ids.
        """
        if not seg.start_tokens:
            seg.prefix_confirmed = True
            return True

        # 2026-05-28: punctuation-only word events (em dash "—", ellipsis,
        # bare commas, etc.) must NOT participate in the prefix-gate. They
        # don't appear in `start_tokens` (which comes from `_word_tokens`
        # = `[A-Za-z0-9']+` matches) and otherwise would mismatch the
        # expected token and trigger a full reset.
        #
        # Verified live 2026-05-28: seg 0002 was "Installation section —
        # and here's where most repos fumble." The avatar correctly said
        # "Installation" → idx=1, "section" → idx=2 — then HeyGen emitted
        # the em dash as a separate word entry, the gate compared "—" to
        # expected "and", failed, full-reset cursor=0/idx=0, and the gate
        # could never re-confirm because "Installation" wouldn't repeat.
        # 45s later prefix_timeout dropped all of seg 0002's markers.
        # Same pattern then repeated for every downstream segment that
        # started with a sentence containing punctuation in the first
        # ~5 tokens — 13 of 14 markers in the run silently dropped.
        if not _WORD_TOKEN_RE.search(word):
            return False  # don't advance, don't reset — just skip

        normalized = word.lower()
        expected = seg.start_tokens[seg.start_token_idx]
        if normalized == expected.text.lower():
            seg.char_cursor = expected.end
            seg.start_token_idx += 1
            if seg.start_token_idx >= len(seg.start_tokens):
                seg.prefix_confirmed = True
                logger.info(
                    "word_tracker.segment_prefix_confirmed",
                    extra={"segment_id": seg.segment_id, "chars_consumed": seg.char_cursor},
                )
                return True
            return False

        first = seg.start_tokens[0]
        if normalized == first.text.lower():
            seg.char_cursor = first.end
            seg.start_token_idx = 1
            return False

        if seg.start_token_idx > 0:
            logger.debug(
                "word_tracker.segment_prefix_reset",
                extra={"segment_id": seg.segment_id, "word": word[:40]},
            )
        seg.char_cursor = 0
        seg.start_token_idx = 0
        return False

    def _schedule_crossed_markers(self, seg: _ActiveSegment, word_entry: dict) -> None:
        while (
            seg.next_marker_idx < len(seg.markers)
            and _marker_crossed(seg, seg.markers[seg.next_marker_idx])
        ):
            m = seg.markers[seg.next_marker_idx]
            self._schedule_marker_fire(seg, m, word_entry)
            seg.next_marker_idx += 1

    def _schedule_marker_fire(
        self,
        seg: _ActiveSegment,
        m: markers.Marker,
        word_entry: dict,
    ) -> None:
        """Spawn a marker-fire task.

        Path A follows the latest wrapper/player anchor until video.currentTime
        reaches the marker's word timestamp. There is deliberately no wall-
        clock fallback: if we cannot map speech to the player clock, firing
        the cue would fake sync instead of proving it.

        We don't fire synchronously here; the SSE loop must stay
        responsive so that subsequent word events advance the cursor."""
        now_ms = time.time() * 1000.0
        _scheduled_wall_ms, path = _compute_marker_schedule(
            anchor=self._latest_anchor,
            current_session_id=self._current_session_id,
            word_start_sec=word_entry.get("start"),
            now_ms=now_ms,
        )

        word_start = word_entry.get("start")
        if not isinstance(word_start, (int, float)):
            logger.error(
                "word_tracker.marker_unmappable",
                extra={
                    "segment_id": seg.segment_id,
                    "marker_type": m.type,
                    "reason": "missing_word_timestamp",
                },
            )
            return

        target_player_sec = float(word_start) + (_marker_lead_ms(m) / 1000.0)
        if path != "A-player":
            logger.warning(
                "word_tracker.marker_waiting_for_player_clock",
                extra={
                    "segment_id": seg.segment_id,
                    "marker_type": m.type,
                    "reason": path,
                    "target_player_sec": round(target_player_sec, 3),
                },
            )
        task = asyncio.create_task(
            self._fire_marker_on_player_clock(seg, m, word_entry, target_player_sec),
            name=f"marker_fire:{seg.segment_id[:8]}:{m.type}",
        )
        self._pending_marker_tasks.add(task)
        task.add_done_callback(self._pending_marker_tasks.discard)

    async def _fire_marker_on_player_clock(
        self,
        seg: _ActiveSegment,
        m: markers.Marker,
        word_entry: dict,
        target_player_sec: float,
    ) -> None:
        """Fire when the latest wrapper anchor says video.currentTime reached target.

        This is intentionally a small polling loop, not a precomputed sleep:
        anchor updates after a stall move wall_time_at_session_t0_ms forward,
        so the correct wall-clock fire time can change after scheduling.
        """
        last_player_time_sec: float | None = None
        try:
            while not self._stop.is_set():
                now_ms = time.time() * 1000.0
                anchor = self._latest_anchor
                player_time_sec = _player_time_sec_from_anchor(
                    anchor=anchor,
                    current_session_id=self._current_session_id,
                    now_ms=now_ms,
                )
                if player_time_sec is not None and player_time_sec >= target_player_sec:
                    scheduled_wall_ms = float(anchor["wall_time_at_session_t0_ms"]) + target_player_sec * 1000.0
                    drift_ms = now_ms - scheduled_wall_ms
                    self._fire_marker(
                        seg,
                        m,
                        word_entry,
                        scheduled_wall_ms=scheduled_wall_ms,
                        drift_ms=drift_ms,
                        path="A-player",
                    )
                    return
                if player_time_sec is not None:
                    if (
                        last_player_time_sec is None
                        or player_time_sec > last_player_time_sec + _PLAYER_CLOCK_STALL_EPSILON_SEC
                    ):
                        last_player_time_sec = player_time_sec
                await asyncio.sleep(_PLAYER_CLOCK_POLL_SEC)
        except asyncio.CancelledError:
            return

    def _fire_marker(
        self,
        seg: _ActiveSegment,
        m: markers.Marker,
        word_entry: dict,
        *,
        scheduled_wall_ms: float | None = None,
        drift_ms: float | None = None,
        path: str | None = None,
    ) -> None:
        """Append a JSONL event for the fired marker.

        On SEG_END, also schedules a fire-and-forget persistence call to
        mark_covered so the patter tier can build callbacks against real
        coverage history.

        `scheduled_wall_ms`, `drift_ms`, and `path` are set when called
        from the player-clock scheduled-fire path. They're None when
        someone calls _fire_marker directly (e.g., a test) — in that
        case we treat the call as "fired now with no scheduling."
        """
        event = {
            "segment_id": seg.segment_id,
            "marker_type": m.type,
            "payload": m.payload,
            "char_offset": m.char_offset,
            "audio_sec_word_start": word_entry.get("start"),
            "audio_sec_word_end": word_entry.get("end"),
            "fired_at_chars": seg.char_cursor,
            "fired_at_wall": time.time(),
            "scheduled_wall_ms": scheduled_wall_ms,
            "marker_alignment_drift_ms": drift_ms,
            "fire_path": path,
        }
        # Drift severity: a few ms is normal asyncio scheduler jitter;
        # >100ms suggests scheduler backlog or anchor mismatch; >1s is
        # a real problem (clock jump, severe stall).
        log_level = logging.INFO
        if drift_ms is not None:
            if abs(drift_ms) >= _MARKER_ALIGNMENT_DRIFT_ALARM_MS:
                log_level = logging.ERROR
            elif abs(drift_ms) >= _MARKER_ALIGNMENT_DRIFT_WARN_MS:
                log_level = logging.WARNING
        logger.log(
            log_level,
            "word_tracker.marker_fired",
            extra={
                "segment_id": seg.segment_id,
                "marker_type": m.type,
                "payload": m.payload,
                "audio_sec": word_entry.get("start"),
                "marker_alignment_drift_ms": drift_ms,
                "fire_path": path,
            },
        )
        try:
            with self._marker_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("word_tracker.marker_log_write_failed")

        # Phase 3: on SEG_END, record covered_repos so the patter tier
        # can build callbacks. Fire-and-forget: persistence errors don't
        # block the word-tracking path. Patter segments (repo_url=None)
        # are not repo coverage; skip them.
        if m.type == "SEG_END" and self._persistence is not None and seg.repo_url:
            asyncio.ensure_future(
                self._persistence.mark_covered(
                    url=seg.repo_url,
                    last_segment_id=seg.segment_id,
                )
            )

        # Module 3 integration: notify Module 1 of every actionable marker
        # so the activity-screen/browser executor can react on the same
        # playback clock as the avatar's speech.
        # Fire-and-forget; failures count toward the alarm-grade rate
        # limiter but don't block the word-tracking loop.
        if m.type in markers.ACTIONABLE_MARKER_TYPES:
            asyncio.ensure_future(self._post_marker_fired(
                marker_type=m.type,
                payload=m.payload,
                repo_url=seg.repo_url,
                segment_id=seg.segment_id,
                # Wall-clock fire instant (ms). Plumbed through M1's SSE so the
                # browser pipeline can compute a REAL marker→exec lag instead of
                # logging lag_ms=? (2026-06-01: the lag metric was only derivable
                # from the secondary trace SSE, which reconnects/replays).
                at_wall_ms=event["fired_at_wall"] * 1000.0,
            ))

    async def _post_marker_fired(
        self,
        *,
        marker_type: str,
        payload: str | None,
        repo_url: str | None,
        segment_id: str,
        at_wall_ms: float | None = None,
    ) -> None:
        """Fire-and-forget POST to Module 1's /producer/marker_fired. On
        any failure (network, HTTP non-2xx, timeout), log at WARNING and
        bump the rolling-window counter; escalate to ERROR alarm when
        the threshold is crossed."""
        # self._http has base_url set + read-timeout=None (for SSE);
        # override timeout here so a hung Module 1 can't block the
        # word_tracker forever.
        try:
            resp = await self._http.post(
                "/producer/marker_fired",
                json={
                    "marker_type": marker_type,
                    "payload": payload,
                    "repo_url": repo_url,
                    "segment_id": segment_id,
                    "at_wall_ms": at_wall_ms,
                },
                timeout=httpx.Timeout(connect=2.0, read=_MARKER_FIRE_TIMEOUT_SEC,
                                      write=2.0, pool=2.0),
            )
            if resp.status_code >= 400:
                self._record_marker_fire_failure(reason=f"http_{resp.status_code}",
                                                 marker_type=marker_type)
                return
            # Success path: recovery from the alarm condition if we were in it.
            if self._marker_fire_alarm_active and not self._marker_fire_failures:
                self._marker_fire_alarm_active = False
                logger.info("producer.marker_fire.recovered",
                            extra={"marker_type": marker_type})
        except (httpx.NetworkError, httpx.TimeoutException) as e:
            self._record_marker_fire_failure(
                reason=type(e).__name__, marker_type=marker_type,
            )
        except Exception as e:  # noqa: BLE001 — fire-and-forget by contract
            self._record_marker_fire_failure(
                reason=f"unexpected:{type(e).__name__}:{str(e)[:60]}",
                marker_type=marker_type,
            )

    def _record_marker_fire_failure(self, *, reason: str, marker_type: str) -> None:
        """Append a failure to the rolling window, evict old entries,
        decide alarm severity. WARNING for every failure;
        ERROR (alarm-grade, single transition) when count in window
        exceeds _MARKER_FIRE_ALARM_THRESHOLD."""
        now = time.monotonic()
        self._marker_fire_failures.append(now)
        # Evict entries outside the rolling window.
        cutoff = now - _MARKER_FIRE_ALARM_WINDOW_SEC
        while self._marker_fire_failures and self._marker_fire_failures[0] < cutoff:
            self._marker_fire_failures.popleft()

        window_count = len(self._marker_fire_failures)
        logger.warning(
            "producer.marker_fire.failed",
            extra={
                "reason": reason,
                "marker_type": marker_type,
                "window_failures": window_count,
                "window_threshold": _MARKER_FIRE_ALARM_THRESHOLD,
                "window_sec": _MARKER_FIRE_ALARM_WINDOW_SEC,
            },
        )

        if (
            window_count > _MARKER_FIRE_ALARM_THRESHOLD
            and not self._marker_fire_alarm_active
        ):
            self._marker_fire_alarm_active = True
            logger.error(
                "producer.marker_fire.alarm",
                extra={
                    "alarm_text": (
                        f"marker_fire failures exceeded threshold "
                        f"({_MARKER_FIRE_ALARM_THRESHOLD} per "
                        f"{int(_MARKER_FIRE_ALARM_WINDOW_SEC)}s) — "
                        f"activity screen may be frozen on stale state"
                    ),
                    "window_failures": window_count,
                    "window_threshold": _MARKER_FIRE_ALARM_THRESHOLD,
                    "window_sec": _MARKER_FIRE_ALARM_WINDOW_SEC,
                },
            )

    # ─── /producer/session_clock SSE subscriber (audio-anchor channel) ──

    async def _run_session_clock_subscriber(self) -> None:
        """Subscribe to Module 1's audio-anchor broadcast and keep
        `self._latest_anchor` current. Runs for the lifetime of the
        word_tracker; cancelled by the parent run() on stop."""
        backoff_sec = 1.0
        while not self._stop.is_set():
            try:
                async with self._http.stream("GET", "/producer/session_clock") as resp:
                    if resp.status_code != 200:
                        logger.warning(
                            "word_tracker.session_clock.non_200",
                            extra={"status": resp.status_code},
                        )
                        await self._sleep(backoff_sec)
                        backoff_sec = min(backoff_sec * 2, 30.0)
                        continue
                    logger.info("word_tracker.session_clock.connected")
                    backoff_sec = 1.0
                    await self._consume_session_clock(resp)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self._stop.is_set():
                    break
                logger.warning(
                    "word_tracker.session_clock.transport_error",
                    extra={"error_type": type(e).__name__, "error": str(e),
                           "next_backoff_sec": backoff_sec},
                )
            if not self._stop.is_set():
                await self._sleep(backoff_sec)
                backoff_sec = min(backoff_sec * 2, 30.0)

    async def _consume_session_clock(self, resp: httpx.Response) -> None:
        """Same minimal SSE framing as _consume(). One event type to
        handle: `clock_anchor`."""
        buf = ""
        async for chunk in resp.aiter_text():
            if self._stop.is_set():
                return
            buf += chunk
            while "\n\n" in buf:
                frame, _, buf = buf.partition("\n\n")
                self._handle_clock_frame(frame)

    def _handle_clock_frame(self, frame: str) -> None:
        event_type = "message"
        data_parts: list[str] = []
        for line in frame.splitlines():
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_type = line[len("event:"):].strip() or "message"
            elif line.startswith("data:"):
                data_parts.append(line[len("data:"):].lstrip())
        if event_type != "clock_anchor" or not data_parts:
            return
        try:
            payload = json.loads("\n".join(data_parts))
        except Exception:
            logger.warning("word_tracker.session_clock.bad_json")
            return
        # Sanity: payload must have the keys we use.
        if "session_id" not in payload or "wall_time_at_session_t0_ms" not in payload:
            logger.warning("word_tracker.session_clock.malformed_payload",
                           extra={"keys": list(payload.keys())})
            return
        session_id = payload["session_id"]
        self._anchors_by_session[session_id] = payload
        # If we don't have a current_session_id yet (cold start before
        # any swap event), seed it from the anchor — better than nothing.
        if self._current_session_id is None:
            self._current_session_id = session_id
        if session_id == self._current_session_id:
            self._latest_anchor = payload
        logger.debug(
            "word_tracker.session_clock.anchor_received",
            extra={
                "session_id": session_id,
                "wall_time_at_session_t0_ms": payload["wall_time_at_session_t0_ms"],
                "matches_current_session": session_id == self._current_session_id,
            },
        )

    def _fire_segment_cues_fallback(self, seg: _ActiveSegment) -> None:
        """Best-effort fire of an unconfirmed-but-speaking segment's markers.

        Called when the avatar is demonstrably speaking ``seg`` (words have
        arrived) but the prefix gate hasn't confirmed within
        ``_SEGMENT_CUE_FALLBACK_SEC``. Rather than wait for
        ``_PREFIX_CONFIRM_TIMEOUT_SEC`` and drop EVERY cue (a frozen browser
        while the avatar keeps talking), fire the remaining markers in author
        order, now. They land without per-word sync — a mistimed cue beats a
        dropped one. Then mark the segment tracked so the watchdog won't also
        abandon it and subsequent word events won't double-fire its markers.
        """
        markers_fired = len(seg.markers) - seg.next_marker_idx
        while seg.next_marker_idx < len(seg.markers):
            m = seg.markers[seg.next_marker_idx]
            self._fire_marker(seg, m, {}, path="fallback-blind")
            seg.next_marker_idx += 1
        tokens = _word_tokens(seg.stripped_text)
        seg.char_cursor = tokens[-1].end if tokens else len(seg.stripped_text)
        seg.prefix_confirmed = True
        logger.warning(
            "word_tracker.cue_fallback_fired",
            extra={
                "segment_id": seg.segment_id,
                "markers_fired": markers_fired,
                "reason": "prefix_unconfirmed_but_speaking",
            },
        )

    async def _run_tracking_watchdog(self) -> None:
        while not self._stop.is_set():
            await self._sleep(_TRACKING_WATCHDOG_POLL_SEC)
            if self._stop.is_set():
                return
            await self._check_tracking_timeouts_once()

    async def _check_tracking_timeouts_once(self) -> None:
        async with self._active_lock:
            active = self._active
            if active is None:
                return
            if active.prefix_confirmed:
                return
            elapsed_sec = time.monotonic() - active.started_at
            # Blind cue fallback (2026-06-04): the avatar is speaking this
            # segment (words arrived since it became active) but the prefix
            # gate hasn't confirmed. Fire its cues best-effort instead of
            # dropping them all at the abandon below — a mistimed cue beats a
            # frozen browser. Segments that never receive words (session died,
            # never spoken) keep saw_words=False and still abandon.
            if active.saw_words and elapsed_sec >= _SEGMENT_CUE_FALLBACK_SEC:
                self._fire_segment_cues_fallback(active)
                return
            if elapsed_sec < _PREFIX_CONFIRM_TIMEOUT_SEC:
                return
            logger.warning(
                "word_tracker.prefix_timeout",
                extra={
                    "segment_id": active.segment_id,
                    "elapsed_sec": round(elapsed_sec, 2),
                    "start_token_idx": active.start_token_idx,
                    "pending_segments": len(self._pending_segments),
                },
            )
            await self._notify_segment_abandoned(
                active.segment_id,
                "prefix_timeout",
                {
                    "elapsed_sec": round(elapsed_sec, 2),
                    "chars_consumed": active.char_cursor,
                    "markers_remaining": len(active.markers) - active.next_marker_idx,
                    "active": True,
                },
            )
            self._active = None
            self._promote_next_segment()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
