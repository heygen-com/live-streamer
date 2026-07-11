"""Captions OBS source — file presence + SSE-contract pinning.

The captions page is the visible playback-clock layer: it renders word-by-word
captions in OBS scheduled against the wrapper-derived anchor. If it drifts
from the SSE contract (renames an endpoint, misreads payload fields), every
caption either de-syncs or never renders, and OBS viewers immediately notice.

These tests don't run a browser — they pin the file-on-disk contract:

  - the page ships with M1 (so the FastAPI route doesn't 404 in prod)
  - it subscribes to the three SSE endpoints whose contracts it depends on
  - it consumes the anchor payload field names defined in session_clock.py
  - it never sets innerHTML with string-derived word content (defense-in-depth
    against TTS-leaked HTML)

Anything richer (timing, scheduling math) is a browser concern; covered by
the live smoke against the HeyGen API and the user's by-eye verification on OBS.
"""

from __future__ import annotations

from pathlib import Path

import pytest


_CAPTIONS_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "captions.html"


@pytest.fixture(scope="module")
def captions_html() -> str:
    assert _CAPTIONS_HTML.is_file(), f"captions.html missing at {_CAPTIONS_HTML}"
    return _CAPTIONS_HTML.read_text(encoding="utf-8")


def test_captions_page_subscribes_to_session_clock(captions_html: str) -> None:
    """word_tracker's anchor + captions must share one SSE source so the same
    re-anchor sample drives both. If this drifts, captions sync to the API
    clock and markers sync to the player clock, and they desync visibly."""
    assert "EventSource('/producer/session_clock')" in captions_html
    assert "clock_anchor" in captions_html


def test_captions_page_subscribes_to_words(captions_html: str) -> None:
    """The /producer/words proxy is the only place HeyGen word timestamps
    reach the browser. Without this subscription nothing renders."""
    assert "EventSource('/producer/words')" in captions_html
    # Must handle session rotation — late timers from the old session
    # would otherwise push stale words into the new line.
    assert "'swap'" in captions_html


def test_captions_page_subscribes_to_control_sessions(captions_html: str) -> None:
    """Active-session tracking — required so the anchor's session_id filter
    can reject anchors from a previous (now-dead) session_id."""
    assert "EventSource('/control/sessions')" in captions_html


def test_captions_page_uses_anchor_payload_fields(captions_html: str) -> None:
    """The captions page reads `wall_time_at_session_t0_ms` directly off
    the clock_anchor payload — same field session_clock.ClockAnchor.to_payload()
    emits. Renaming the field would silently break scheduling.

    Also pins `sample_video_current_time_sec` (debug overlay) and
    `sampled_at_wall_ms` (anchor-age display)."""
    assert "wall_time_at_session_t0_ms" in captions_html
    assert "sample_video_current_time_sec" in captions_html
    assert "sampled_at_wall_ms" in captions_html


def test_captions_page_uses_word_event_fields(captions_html: str) -> None:
    """word.start drives scheduling; word.word is the rendered glyph.
    These match avatar_realtime_v3_dto.WordEvent — drift here desyncs
    every caption."""
    assert "word.start" in captions_html
    assert "word.word" in captions_html


def test_captions_page_renders_words_via_textcontent_not_innerhtml(captions_html: str) -> None:
    """Word text comes from upstream TTS — if a leaked SSML/HTML fragment
    landed in a word event and we set it via innerHTML, it would execute.
    Defense in depth: pin the safe-render path (textContent + replaceChildren)."""
    assert ".textContent" in captions_html
    assert "replaceChildren" in captions_html
    # No `innerHTML = ` assignments anywhere — clearing also goes through
    # replaceChildren(). One `innerHTML` mention is OK in comments; an
    # assignment isn't.
    assert ".innerHTML" not in captions_html


def test_captions_page_has_session_id_anchor_scoping(captions_html: str) -> None:
    """Anchors are session-scoped: an anchor from session A must not be used
    to schedule words from session B. Pins the guard. If this lapses, every
    rotation causes a one-shot caption desync until the next re-anchor."""
    assert "latestAnchor.session_id === currentSessionId" in captions_html


def test_captions_page_filters_ssml_and_punctuation_tokens(captions_html: str) -> None:
    """ElevenLabs leaks `<start>`/`<end>` SSML tokens through the alignment
    payload. Emitter filters most internal ones; we defend in depth.
    Punctuation-only entries get appended to the previous word's chip
    rather than rendered as standalone words."""
    assert "SSML_TOKEN_RE" in captions_html
    assert "PUNCT_ONLY_RE" in captions_html
    assert "NONVERBAL_TOKEN_RE" in captions_html
    assert "curious" in captions_html


def test_captions_page_uses_raf_scheduling_not_settimeout(captions_html: str) -> None:
    """Rendering must be driven by requestAnimationFrame + a pending queue
    that re-evaluates the latest anchor each frame — never a precomputed
    setTimeout per word.

    Why this matters: HLS live streams stall 1-2s on regular cadence. When
    a stall happens, the player's currentTime freezes while wall clock
    keeps going, so the wrapper-derived anchor's wall_time_at_session_t0_ms
    shifts later by the stall duration. A setTimeout scheduled before the
    stall would fire too early relative to the new anchor. The rAF design
    consults the latest anchor every frame, so stall-induced anchor
    updates take effect on the very next render with no stale in-flight
    timers to cancel.

    Pins the architecture so this regression is loud."""
    assert "requestAnimationFrame(tickRender)" in captions_html
    assert "pendingQueue" in captions_html
    # No setTimeout-per-word scheduling. (setTimeout on idleFadeTimer is
    # fine — that's the fade-out animation, not word scheduling.)
    assert "setTimeout(fire," not in captions_html


def test_captions_page_drops_stale_words_before_rendering_ready_queue(captions_html: str) -> None:
    """Late /words replay should not render old entries for one frame before
    dropping them. The stale-drop pass must run before ready-word popping."""
    stale_drop_idx = captions_html.index("Step 1: discard words")
    ready_pop_idx = captions_html.index("Step 3: pop newly-ready words")
    assert stale_drop_idx < ready_pop_idx


def test_captions_page_pending_queue_has_fallback_anchor(captions_html: str) -> None:
    """Until the wrapper posts its first anchor (~3-5s after session
    create), we synthesize a fallback anchor from the first received
    word's start so something renders. Real anchor supersedes."""
    assert "fallbackAnchorWallT0" in captions_html
    assert "firstReceiveWallMs" in captions_html


def test_captions_page_clears_queue_on_swap(captions_html: str) -> None:
    """Session swap mid-stream — the new session's word timestamps restart
    from 0, so any pending queue entries from the old session would render
    at completely wrong moments. Pin that swap clears the queue."""
    # clearAll() resets both the queue and the fallback memo. The swap
    # handler calls clearAll(...). Pin both pieces.
    assert "pendingQueue.length = 0" in captions_html
    assert "fallbackAnchorWallT0 = null" in captions_html


def test_captions_page_phrase_grouping_caps_at_four_words(captions_html: str) -> None:
    """Phrase-based captions cap at 4 words per group, matching the
    hyperframes-3 caption-weight-shift convention. More than 4 words in
    a single phrase becomes a wall of text and breaks the 'whole-phrase
    replace' UX (long phrases would force multi-line wrapping)."""
    import re
    match = re.search(r"const MAX_WORDS_PER_PHRASE\s*=\s*(\d+)", captions_html)
    assert match, "MAX_WORDS_PER_PHRASE constant not found"
    assert int(match.group(1)) <= 4, (
        f"MAX_WORDS_PER_PHRASE={match.group(1)} exceeds the 4-word cap"
    )


def test_captions_page_uses_editorial_typography(captions_html: str) -> None:
    """Editorial/subtitle register for sustained 24/7 viewing — lowercase,
    Montserrat 400-ish, soft shadow, no ALL-CAPS, no thick stroke, no
    color highlight on the active word. The Hormozi style (Bebas + caps +
    stroke + yellow highlight) measurably wins short-form watch time but
    fatigues viewers over hours.

    Pinning the conventions so we don't drift back into Hormozi territory."""
    # Montserrat is the canonical editorial pick (used by caption-weight-shift).
    assert "Montserrat" in captions_html
    # Lowercase, not uppercase — the calmer of the two registers.
    assert "text-transform: lowercase" in captions_html
    assert "text-transform: uppercase" not in captions_html
    # No thick black stroke — that's the Hormozi/punchy register.
    assert "-webkit-text-stroke" not in captions_html


def test_captions_page_uses_phrase_slot_crossfade(captions_html: str) -> None:
    """Phrase swaps cross-fade between two stacked slots (`phrase-a` /
    `phrase-b`) so there's no visible gap on phrase change AND no
    leftward word-sliding (the whole phrase is replaced as a unit, not
    a rolling window). Pin both slots so we don't regress to a
    single-slot design that has the gap-between-phrases problem."""
    assert "phrase-a" in captions_html
    assert "phrase-b" in captions_html
    # Phrase boundary detection uses pause threshold + sentence-end punct.
    assert "PAUSE_THRESHOLD_SEC" in captions_html
    assert "SENTENCE_END_RE" in captions_html


def test_captions_page_caption_offset_is_url_configurable(captions_html: str) -> None:
    """Q(B) 2026-06-01: a tunable caption offset (CAPTION_OFFSET_SEC) lets us
    nudge captions to match HeyGen's video-render lag after the soak, WITHOUT
    touching the playerT anchoring math. Configurable via ?caption_offset_sec=
    (or window.CAPTION_OFFSET_SEC), default 0, applied to CAPTION_OFFSET_MS."""
    # Reads the URL param + window fallback, default 0.
    assert "caption_offset_sec" in captions_html
    assert "window.CAPTION_OFFSET_SEC" in captions_html
    # Still expressed through CAPTION_OFFSET_MS (the existing fire-time knob),
    # so the anchoring/scheduling math is unchanged — just the constant shifts.
    assert "const CAPTION_OFFSET_MS = _captionOffsetSec * 1000;" in captions_html
    # And CAPTION_OFFSET_MS is still ADDED into the playerT fire-time math.
    assert "CAPTION_OFFSET_MS" in captions_html
    assert "computePlayerT" in captions_html
