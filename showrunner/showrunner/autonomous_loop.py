"""Multi-scene supervisor for the autonomous browser-streamer loop.

Single scenes are proven against real canary: plan -> commit -> push when
runway is low -> watch browser actions fire on spoken-word timestamps.

This module pipelines those single-scene cycles into a 24/7-capable loop.

The architecture is three concurrent workers driven by an asyncio.Event
state machine:

    +----------+   slot_empty      +----------+   plan_ready
    |          | ----------------> |          | --------------> commits to
    | planner  |   ScenePlannerResult         |    runtime + waits on runway,
    |  worker  | <-----------------|  pusher  |   then pushes and triggers
    |          |   slot_empty      |  worker  |   slot_empty for next plan
    +----------+                   +----------+

A `watcher` worker counts BROWSER_ACTION events per pushed segment and
records SEGMENT_COMPLETED / browser-failure transitions. The main `run()`
coroutine watches the budget (max_scenes / timeout_sec) and the alarm
counters; it does not touch per-scene state.

Why pipeline: the sequential version had ~15s of dead air between scenes
while it waited for browser actions, then snapshot, then LLM call. HeyGen's
runway hit zero and the avatar visibly froze. Pipelined planning keeps the
next plan ready before the runway gate fires, so the avatar transitions
mid-thought instead of going silent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from urllib.parse import urlparse
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .anti_repeat import check_narration
from .anti_repeat_store import (
    AntiRepeatState as _ARState,
    load_state as _ar_load_state,
    save_state as _ar_save_state,
)
from .browser_director import (
    BrowserSceneRequest,
    PageSnapshot,
    _is_readme_blob_of_current_repo,
    host_matches_set,
)
from .browser_executor import BrowserExecutor
from .buffer_policy import BufferPolicy
from .cues import PAGE_CHANGING_OPS, BrowserCue
from .event_log import EventLog
from .events import EventType, StreamEvent
from .llm_scene_planner import (
    ScenePlannerContext,
    ScenePlannerError,
    ScenePlannerResult,
    categorize_rejection_reason,
)
from .chat_request_queue import ChatEvent, ChatEventBuffer, ChatRequest, ChatRequestQueue, ChatVibeBuffer
from .chat_vibe_summarizer import summarize_chat_messages
from .episode_author import Scene
from .host_phrases import BANNED_HOST_PHRASES, render_avoid_block
from .episode_capture import _trending_url_for_period, capture_trending, trending_rungs
from .episode_pipeline import produce_trending_pick
from .episode_transitions import TransitionContext, TransitionKind, author_transition
from .memory import PromptMemory, compact_memory
from .show_ledger import EpisodeSummary, ShowLedger
from .runtime import PushResult, RuntimeStatus, ShowrunnerRuntime
from .segment_plan import (
    SegmentCue,
    SegmentPlan,
    compile_segment as _compile_segment,
    estimate_speech_seconds,
    humanize_repo_slugs,
    slugs_from_cues,
    strip_voice_control_tags,
)


def _compiled_spoken_text(plan, extra_known_slugs=()) -> str:
    """The exact text the avatar SPEAKS (whitespace-normalized + slug-humanized),
    for logs/metadata. Without this, `_PushedScene.spoken_text` and the show
    conversation store the RAW authored narration — which can still show
    'anthropics / skills' even though TTS received the cleaned `spoken_text`
    (Gap 2, 2026-05-31). `extra_known_slugs` mirrors the commit path so compact
    slugs without a cue are humanized identically. Falls back to the
    slug-humanizer if a re-compile raises (it shouldn't — already compiled)."""
    try:
        return _compile_segment(plan, extra_known_slugs=extra_known_slugs).spoken_text
    except Exception:  # noqa: BLE001 - logging must never break the show
        known = set(slugs_from_cues(plan.cues))
        known.update(s for s in extra_known_slugs if s)
        return humanize_repo_slugs(plan.narration or "", known)
from .show_state import RepoRoastState, update_show_state
from .trending_map import TrendingMap
from .verdict_eligibility import verdict_eligible


logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    """Read a float env override; fall back to `default` on absent/garbage."""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Trending source-ladder pacing (B follow-up, 2026-05-31). When a rung returns
# all-roasted (no fresh entries after the dedup filter), skip re-fetching it for
# ~45 min — GitHub rotates new repos in slowly, so hammering an exhausted board
# every preflight is wasted hits. Re-check after the TTL. A small delay between
# actual board fetches keeps a deep-ladder preflight from bursting many
# navigations back-to-back. Both env-overridable.
_TRENDING_RUNG_TTL_SEC = _env_float("SHOWRUNNER_TRENDING_RUNG_TTL_SEC", 2700.0)
_TRENDING_FETCH_DELAY_SEC = _env_float("SHOWRUNNER_TRENDING_FETCH_DELAY_SEC", 0.6)


def _roast_dedup_ttl_hours() -> float | None:
    """Dedup window for the durable roasted set, in hours. A repo last roasted
    MORE than this many hours ago is re-allowed, so trending AND the slop
    source recycle and the show never permanently exhausts. Default ~30h via
    `SHOWRUNNER_ROAST_DEDUP_TTL_HOURS`; an explicit `0` (or negative) disables
    recycling (all-time dedup, the legacy behavior)."""
    raw = os.environ.get("SHOWRUNNER_ROAST_DEDUP_TTL_HOURS")
    if raw is None or not raw.strip():
        return 30.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 30.0
    return v if v > 0 else None

# Player-clock stall detection (2026-06-01, Option A). HeyGen decodes just
# AHEAD of playback, so the decoded buffer is structurally a few seconds and a
# low real-buffer reading is ~always true during HEALTHY playback. A low buffer
# may only force a push during a GENUINE stall — player_clock currentTime not
# advancing. `_CT_ADVANCE_EPS` is the minimum currentTime increase (sec) that
# counts as progress (tolerates sampling jitter); `_PLAYER_STALL_FROZEN_SEC` is
# how long currentTime must stay frozen (wall sec) before we call it a stall —
# below the 12s starvation watchdog, above normal sample jitter.
_CT_ADVANCE_EPS = 0.1
_PLAYER_STALL_FROZEN_SEC = 3.0

# Imported from cues.py as of 3b — single source of truth for cue-op
# semantics. The 3b enforcement gates in llm_scene_planner read the
# same set to decide "is this scene moving to new evidence?".
_PAGE_CHANGING_OPS = PAGE_CHANGING_OPS

# Deterministic standby narration for source exhaustion (today+weekly+monthly
# all already roasted). Rotated by counter — keeps the avatar talking on the
# episode path instead of dropping to reactive browsing. In-character, no cues.
_STANDBY_LINES = (
    "Quick breather — every repo trending right now is one we've already roasted. "
    "Give me a moment to see what fresh code climbs the board.",
    "The trending board hasn't coughed up anything new since our last verdict. "
    "Hang tight; I'll check again in a beat.",
    "We've roasted everything currently trending across today, this week, and this month. "
    "Standing by for the next contender.",
    "Board's all repeats right now — I've already cooked everything up there. "
    "Sit tight while something new climbs in.",
    "Nothing fresh on the leaderboard this round; it's all repos we've buried. "
    "Give me a second to catch a new one.",
)

# Neutral filler used while compile-ahead is still AUTHORING the next episode
# (a fresh repo WAS found — this is NOT source exhaustion). Kept distinct from
# `_STANDBY_LINES` so the avatar never claims "every repo trending is one we've
# already roasted" when preflight actually had fresh entries. (2026-05-31:
# the slow-compile path spoke the exhaustion line even though filtered_entries=9.)
_COMPILE_WAIT_LINES = (
    "Give me a beat — I'm pulling up the next repo now.",
    "One moment while I line up the next repo.",
    "Next repo is loading. Hang tight; we're nearly back.",
    "Loading the next contender — won't be a sec.",
    "Hold on, the next one's coming up on the board now.",
    "Cracking my knuckles for the next repo. Two seconds.",
)

# Quick PENDING acknowledgement for a repo dropped in chat while a roast is
# already playing (Issue 5, 2026-05-31). No cues, repo-less ctx — it does NOT
# interrupt the current roast (it queues at the tail, playing as the current
# episode wraps) and does NOT consume the chat row (the selector turns it into
# the next full episode). `{repo}` is filled with the humanized repo name.
_CHAT_PENDING_ACK_LINES = (
    "Spotted {repo} in chat — we'll put it on the board right after this one.",
    "Someone just dropped {repo} in chat. It's next up once we wrap here.",
    "Noted: {repo} is queued up. We'll get to it the moment this one wraps.",
)

# Template fallback for an already-roasted re-drop (used only when the LLM ack
# fails / no client). Recalls the prior score but makes clear we're re-reviewing
# (chat drops re-roast by default). {user}/{repo}/{score}.
_CHAT_ROASTED_ACK_LINE = (
    "{user}, we ran {repo} before — it got a {score}. You asked, so we're running it back."
)

# One-time cold-open. Pushed at boot so HeyGen gets a short segment the moment
# the player clock is ready (~10-15s) — instead of the first push waiting on
# ~30s of preflight + capture + LLM authoring (the 2026-05-31 cold-start lag).
# Repo-agnostic, no cues; the real episode compiles in the background and
# follows.
#
# 2026-06-04: was a SINGLE fixed string ("Welcome back to Repo Roast...") that
# fired VERBATIM on 8/8 recent runs — the most-repeated line in the corpus, AND
# it opened with "Welcome back", which SHOW_VOICE explicitly bans as an AI-tell.
# Now a pool; a random entry is picked per process (the cold-open fires once per
# boot, so `random.choice` gives cross-run variety). All entries stay in her
# cocky, in-character register and avoid the banned openers.
_COLD_OPEN_LINES = (
    "Alright, the board's warming up. Let me see which repo volunteered "
    "as tribute today.",
    "Let's see what's trending — somebody out there shipped something, and "
    "I'm about to find out how badly.",
    "Pulling up the leaderboard. Somewhere on here is a repo that thinks "
    "it's special. Let's go ruin its day.",
    "Okay, fresh repos on the board. Let's find one with a README writing "
    "checks the code can't cash.",
    "Settling in. Trending's loading, and one of these is about to learn "
    "what a real review feels like.",
)

# Travel-lead for trending-pick `point` cues (2026-06-03): fire the point this
# far BEFORE its spoken anchor so the cursor ARRIVES on the repo name, not
# starts-moving-then. Mirrors episode_grounder._EPISODE_POINT_CUE_LEAD_MS (-900);
# the trending pick path builds its own cues and bypassed that rewrite.
_TRENDING_POINT_CUE_LEAD_MS = -900
# Fire the /trending page-change just slightly before its spoken anchor
# (2026-06-04: -1500 → -500). At -1500 the page visibly changed BEFORE the host
# said it — fast/cached loads landed the new page ~1s early, reading as "she's
# already there before she mentions going there." -500 turns the page ~as she
# says it; a slow load finishing a beat after is far less jarring than pre-empting
# the line.
_TRENDING_NAV_CUE_LEAD_MS = -500

# 2026-06-02 READING BEAT (opt-in via config.episode_reading_beat). A short
# synthetic scene prepended to each episode: navigate to the repo, then a
# `read_scan` drifts the cursor DOWN the page top while the host murmurs — so
# the avatar visibly READS the page before the claim scene reacts (read → beat
# → react). The claim scene's own repo-navigate then no-ops (already there).
#
# Each entry is (murmur, nav_anchor, scan_anchor). Both anchors are explicit
# clean words present in the murmur (NOT a voice tag) so they resolve against
# the tag-stripped alignment text.
#
# TIMING BUDGET (load-bearing — `[pause]` tags are STRIPPED and do NOT count
# toward estimate_speech_seconds = words/2.5):
#   • nav_anchor = FIRST word → navigate fires immediately (usually a no-op:
#     the trending pick's click already landed us on the repo, so _navigate
#     reports `already_at` — no reload, README already rendered).
#   • scan_anchor = the READING VERB ("read" / "scroll" / "through"), at the
#     ~3rd-4th word (2026-06-03 fix). It used to sit at the 5th-6th word on the
#     false premise that the scan can't fire before the README renders — but
#     `read_scan` ALREADY waits for the README internally (_scroll_readme_into_
#     view's wait_for_selector), so firing the COMMAND earlier is safe and the
#     scan starts the instant the README is ready. Anchoring on the reading verb
#     also MATCHES the spoken word: the cursor starts reading as she says
#     "read", not three words later on "thing" (operator: "she already said the
#     words perfect for the scan to start, it should've started earlier").
#   • read_scan value=5000: scrolls the README into view then sweeps line by line
#     while scrolling down for ~5s, concurrently with the REST of the ~20-word
#     murmur — the host reads out loud WHILE talking. The ~5s scan finishes well
#     inside the murmur, so it never overruns into the claim scene.
# Robustness: read_scan waits for the README to render before scanning (so an
# early fire reads PROSE, not chrome). Rotated so the opener never becomes a
# fixed catchphrase. NOT LLM-authored; keep new entries ~18-22 spoken words with
# the scan_anchor on the reading VERB near the 3rd-4th word.
_READING_BEAT_MURMURS: tuple[tuple[str, str, str], ...] = (
    # De-ticced 2026-06-03: no "actually"/"really"/"receipts"/"pitch" — these
    # synthetic openers were themselves feeding the cross-run verbal tics.
    ("[curious] Okay, let's read this one top to bottom and see what's hiding under all the hype up here.", "Okay", "read"),
    ("[playful] Alright, let's scroll through what they built here, not just what the README is out here selling.", "Alright", "scroll"),
    ("[curious] Here, let's read through this whole thing section by section and see what it's quietly hoping we skip.", "Here", "read"),
    ("[mischievously] Right, let's go through this properly and see if the code backs up the cute little story up top.", "Right", "through"),
    ("[snarky] Another one — let's read what they're promising up here before we find out if any of it holds.", "Another", "read"),
)


class _PlannerLike(Protocol):
    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class AutonomousLoopConfig:
    """Caps and thresholds for the multi-scene loop.

    `max_scenes` and `timeout_sec` are clean budgets; the loop stops cleanly
    when either is reached. The failure thresholds are alarm-grade: hitting
    `max_consecutive_*_failures` is the signal that something is wrong and
    we should stop rather than burn budget on retries.

    `heygen_push_below_sec` is the voice runway gate the pusher worker
    watches. With the dedicated HeyGen queue, this is the only trigger for
    pushing the next prepared segment.

    Browser action completion does not gate voice pushes.
    """

    max_scenes: int | None = None
    timeout_sec: float | None = None
    fallback_url: str = "https://docs.github.com"
    show_goal: str = (
        "Make the browser feel like a live operator while staying safe and truthful."
    )
    durable_rules: str = (
        "Never bypass CAPTCHA, login, payment, or social posting flows."
    )
    heygen_push_below_sec: float = 20.0  # #2 backlog-gate FLOOR; see buffer_policy.py rationale
    # High-water push cap (2026-06-02). NEVER push when the player-clock runway
    # (real buffered audio = true time-to-air) is at/above this — on EVERY path
    # including the producer-estimate force, the only exception being a
    # session-finalize push. This is the missing high-water stop: the gate used
    # to push at a player-clock runway of ~78s because it keyed off the
    # producer-estimate (which read ~35s / often negative), letting the buffer
    # balloon to ~94s and a chat drop queue ~90s deep. The band
    # [heygen_push_below_sec, heygen_target_high_sec] is the clean tuning knob —
    # raise toward 60 if the thinner buffer proves freeze-prone against HeyGen
    # stalls (report freezes from the soak).
    heygen_target_high_sec: float = 35.0  # #2 backlog-gate CEILING; see buffer_policy.py rationale
    # 2026-05-29: runway-gate escape hatch. The pusher's
    # `_wait_until_runway_low` blocks until the producer reports
    # `heygen_runway_sec <= heygen_push_below_sec`. The runway calc
    # CAN diverge from reality if HeyGen's TTS pipeline stalls
    # upstream — append_count keeps the runway-estimate "fine" while
    # the actual audio player freezes (verified live 2026-05-29:
    # player_clock_current_time_sec stuck at 231.93s for 4+ minutes
    # while runway stayed at 63.67s, pusher waited forever, show went
    # silent). This timeout is the wall-clock escape: if we've been
    # at the gate this long without runway dropping, force-push to
    # break the deadlock. 90s is well above any normal scene length
    # (max 26s + queue ~30s buffer); a TRUE high-runway situation
    # resolves before this fires.
    runway_gate_max_wait_sec: float = 90.0
    push_poll_interval_sec: float = 0.5
    # 2026-05-28: lowered 120 → 60. The 120s default left in_flight scenes
    # blocking new pushes for 2 full minutes after audio drained, which IS
    # the "show stops" experience. 60s still covers a healthy scene's
    # full lifecycle from pushed_at (queue delay 0-30s + scene 22s + 8s slack)
    # in normal operation, while freeing the slot fast enough to keep pushing
    # the next episode when audio actually drains (e.g., quota exhausted).
    actions_wait_timeout_sec: float = 60.0
    actions_poll_interval_sec: float = 0.5
    max_in_flight_scenes: int = 3
    # #2b over-push bound (2026-06-04). B (word_end − currentTime, the runway) is
    # HeyGen's TTS'd-ahead position; it does NOT rise when we push (HeyGen hasn't
    # TTS'd the new text yet), so it never reaches the high-water and can't bound
    # over-push. Result: the audio-bypass feeds past the in-flight cap whenever
    # B≤FLOOR (≈always), piling a deep received-text queue at HeyGen — the avatar
    # kept talking for minutes after a terminal-kill. This is the REAL queue cap:
    # the estimated seconds of pushed-but-not-yet-spoken speech (the "talks-after-
    # kill" backlog). Computed over the in-flight set, drained PER-SCENE on an
    # audio estimate (first_observed_at + est, or pushed_at + est + start margin)
    # — a bounded set, so the per-scene estimate error can't accumulate the way a
    # whole-run cumulative would. Push is withheld (incl. the audio-bypass) once
    # this is reached, so kill→quiet lands within ~this many seconds (+ up to one
    # in-flight scene of overshoot, since a push can cross the line). 2026-06-04:
    # 35 → 25 after a kill-test measured ~45s — the cap was also under-counting
    # (now fixed in _pending_speech_sec). The residual overshoot is one scene's
    # worth; eliminating it needs smaller push chunks (deferred sub-chunking).
    pending_speech_ceiling_sec: float = 25.0
    # Compile-ahead backlog cap. Compile-ahead must NOT author the next
    # episode while the deque already holds more than this many scenes. The
    # 2026-05-31 live run proved the old "deque can grow arbitrarily large"
    # assumption wrong: with compile-ahead actually working, the deque ran
    # away 0→5→10→…→44 (≈13 min behind), and the divergence guard then yanked
    # the visible browser FORWARD to repos the audio wouldn't reach for
    # minutes. ~1 episode (≈6 scenes) is the most we want buffered.
    #
    # 2026-06-02: bumped 2→3. boot52 showed the cap=2 fired the next-episode
    # compile too LATE: ep1 finished authoring at 16:39:48 but compile-ahead
    # sat blocked (deque 5→4→3) until 16:40:35 when the deque hit 2; the
    # ~24s capture+author that followed drained runway to ~5.8s at the seam.
    # Kicking one scene earlier (at 3) gives ~60s of buffered audio to cover
    # the ~24s capture+author so the next episode's first scene lands before
    # runway drops below the push floor — without reintroducing runaway (the
    # cap still bounds the backlog to ~1 episode + this lead).
    compile_ahead_backlog_cap: int = 3
    # Hard ceiling on the trending preflight (network/Playwright /trending
    # capture). If a preflight exceeds this, the compile-ahead aborts to
    # slop/standby and ERRORs (catchable) rather than hanging forever and
    # starving the deque into standby filler. Normal preflight is well under
    # ~15s; 45s is generous headroom. (2026-06-04 soak: a silent hang here
    # crashed runway to -147 and the operator killed the stream.)
    trending_preflight_timeout_sec: float = 45.0
    main_tick_interval_sec: float = 0.25
    memory_compact_every_n_scenes: int = 3
    max_consecutive_planner_failures: int = 3
    max_consecutive_browser_failures: int = 3
    # Audio/avatar uptime wins (6-day unattended run): a browser/visual
    # failure (cue didn't land, page blocked, snapshot stale) degrades the
    # scene and alerts, but must NOT take the stream down. When False
    # (default), consecutive browser failures still alert but never
    # _raise_stop. Set True only to restore the legacy hard-stop (tests).
    browser_failures_fatal: bool = False
    planner_retry_backoff_sec: float = 2.0
    recently_visited_window: int = 8
    vision_enabled: bool = True
    two_phase_planning: bool = True
    scout_navigation_mode: str = "shadow_preflight"  # shadow_preflight | timed_handoff | immediate_observe
    # 3d-1: must match DirectorPolicy.locked_hosts. The runner sets
    # both from a single source (SHOWRUNNER_LOCK_TO_HOST). Empty =
    # no constraint (legacy). The loop uses this to filter scout's
    # URL choice BEFORE preflight runs against a non-locked host.
    locked_hosts: frozenset[str] = frozenset()
    # Episode v2: when True, the planner serves pre-grounded episode scenes
    # (capture -> 1 author call -> deterministic grounding) from a queue,
    # falling back to the reactive planner on failure/empty/divergence.
    # OFF preserves the reactive path exactly.
    episode_mode: bool = False
    # 2026-06-02: when True, prepend a short "reading beat" to each episode —
    # the avatar navigates to the repo and the cursor visibly READS down the
    # page top (read_scan) over a brief murmur before the claim scene reacts.
    # OFF by default (opt-in for soak); has no effect outside episode_mode.
    episode_reading_beat: bool = False
    # v1 seed: the single repo the episode engine roasts before chat/scout
    # seeding lands (Plan 5). Empty disables episode production.
    episode_seed_url: str = ""
    # Push-cadence floor: minimum seconds between successive HeyGen appends.
    # The runway gate already prevents OVER-push; this prevents the OPPOSITE
    # failure mode in episode mode, where the grounder hands the pusher 8
    # ready scenes at once and the deque burst-pushes 3-6 of them in <1s.
    # Reactive's natural 5-8s LLM latency between scenes incidentally
    # keepalives HeyGen; episode mode skips that throttle. Default 0.0 keeps
    # the reactive path byte-for-byte unchanged. Set to ~3.0 for episode mode
    # to mimic the reactive drip cadence.
    min_inter_push_sec: float = 0.0
    # 2026-05-29 Plan 10: chat-reactor config.
    #
    # The reactor is a fourth concurrent worker (alongside planner /
    # pusher / watcher) that watches the chat_vibe buffer, debounces
    # incoming messages over a window, and inserts a short LLM-authored
    # reaction at the FRONT of the episode deque so the avatar
    # acknowledges chat between scenes instead of waiting for the next
    # episode boundary.
    #
    # `chat_reactor_enabled = False` disables the worker entirely
    # (legacy behaviour — chat is only seen at episode boundaries via
    # `_flush_chat_vibe`).
    chat_reactor_enabled: bool = False
    # How often the reactor wakes to check the vibe buffer. Short ticks
    # keep the avatar's perceived reaction time low; 5s is a good
    # default (no faster than the audio buffer drains anyway).
    chat_reactor_tick_sec: float = 5.0
    # Debounce window — after the FIRST new message arrives, wait this
    # long for more messages to coalesce before firing the LLM call.
    # Trades responsiveness for batching efficiency. 10s = "give chat
    # a moment to keep typing".
    chat_reactor_debounce_sec: float = 10.0
    # Cooldown — minimum interval between consecutive reactions. 0 =
    # no cooldown (reactor fires every debounce cycle when chat is hot,
    # capped only by the LLM call latency). The operator can raise this
    # to keep the avatar from spending most of its time on chat instead
    # of the roast.
    chat_reactor_cooldown_sec: float = 0.0
    # Minimum unconsumed messages required to fire. 1 = react to a
    # single message. Raise to gate spammy single-word messages.
    chat_reactor_min_messages: int = 1
    # 2026-06-02: a repo dropped DIRECTLY in Twitch chat always gets a full
    # re-roast, even if it was roasted before — someone asked, so review it
    # again (a fresh verdict is recorded each time, so the roasted count still
    # increments). When True (default) the callback-collapse is bypassed for
    # chat drops; the autonomous trending/slop dedup is unaffected (those still
    # avoid repeats within the TTL). Set False to restore the old behavior where
    # a re-dropped repo collapses into a "you already submitted this" callback.
    chat_allow_repeat: bool = True
    # Maximum messages sent to the reaction LLM in one batch. Past
    # this we keep only the most recent N (older context is stale
    # anyway). Capped to keep the LLM call cheap.
    chat_reactor_max_messages: int = 15
    # Hard cap on reactions PER EPISODE (2026-06-01). The reactor now engages
    # more (loosened skip rule), so this bounds it — a few acknowledgements per
    # repo, never a reply thread. Resets when the episode (repo) changes.
    chat_reactor_max_reactions_per_episode: int = 3


@dataclass
class AutonomousLoopState:
    """Live counters the loop tracks for health and stop conditions."""

    scenes_completed: int = 0
    scenes_failed: int = 0
    scenes_pushed: int = 0
    consecutive_planner_failures: int = 0
    consecutive_browser_failures: int = 0
    total_planner_failures: int = 0
    total_browser_failures: int = 0
    last_segment_id: str | None = None
    last_error: str | None = None
    last_stop_reason: str | None = None
    # Diff C observability: how long the most recent pusher cycle waited
    # at the runway gate before pushing. 0.0 = gate fired immediately
    # (runway was already low); >0 = we sat at the gate before the gate
    # condition (runway ≤ heygen_push_below_sec) was met.
    last_time_waiting_for_runway_sec: float = 0.0

    def to_payload(self) -> dict[str, object]:
        return {
            "scenes_completed": self.scenes_completed,
            "scenes_failed": self.scenes_failed,
            "scenes_pushed": self.scenes_pushed,
            "consecutive_planner_failures": self.consecutive_planner_failures,
            "consecutive_browser_failures": self.consecutive_browser_failures,
            "total_planner_failures": self.total_planner_failures,
            "total_browser_failures": self.total_browser_failures,
            "last_segment_id": self.last_segment_id,
            "last_error": self.last_error,
            "last_stop_reason": self.last_stop_reason,
            "last_time_waiting_for_runway_sec": self.last_time_waiting_for_runway_sec,
        }


@dataclass(frozen=True)
class AutonomousLoopReport:
    ok: bool
    stop_reason: str
    state: AutonomousLoopState
    runtime_status: RuntimeStatus | None
    memory_recent: str
    elapsed_sec: float


@dataclass
class _PushedScene:
    segment_id: str
    target_actions: int
    pushed_at: float
    title: str
    used_fallback: bool
    fallback_reason: str | None = None
    blocks_preplanning: bool = False
    blocks_additional_push: bool = False
    # True for a visit_link/inspect_link round-trip (click+back / new_tab+
    # close_tab). The pusher holds the NEXT push until this scene's return cue
    # fires, so the next scene's cues can't run on the cutaway destination.
    is_round_trip_cutaway: bool = False
    spoken_text: str = ""
    estimated_speech_sec: float = 0.0
    # Where this scene's page-changing cue is expected to land the
    # visible browser. Used by the scheduled-dirty guard to verify the
    # browser actually arrived at the projected page (a click can fire
    # but land on the wrong link), not merely that the cue fired.
    projected_url: str = ""
    # 2026-05-28: episode verdict snapshot captured at PUSH time. Read
    # back at scene_completed time so the persist trigger uses the
    # CORRECT verdict/repo even when the loop's global state has been
    # reset by a compile-ahead for the NEXT episode. Without these,
    # the persist races: ruff verdict scene fires its on-screen cues
    # 30-60s after push (HeyGen buffer drain), and by then the loop
    # has already started crawl4ai → _episode_verdict was reset →
    # persist writes the WRONG (crawl4ai) data on RUFF's scene
    # completion. Verified live 2026-05-28: 4 episodes ran, only 1
    # verdict landed in verdict_store, and that one had the wrong
    # trigger (ruff's scene completion wrote crawl4ai's score).
    episode_verdict_snapshot: "Verdict | None" = None
    episode_repo_url_snapshot: str = ""
    episode_submitter_snapshot: str | None = None
    # Total buffered speech (sec) at push time — i.e. how long until this
    # segment finishes speaking. The action-timeout clock must NOT start at
    # pushed_at: a segment can sit in HeyGen runway for 30-50s before it is
    # ever spoken, so a 60s-from-push timeout fires on segments that simply
    # haven't started yet. We instead start the window when the first cue is
    # observed (proof speech reached the segment), and only abandon a
    # zero-cue segment after it should have fully drained.
    runway_at_push_sec: float = 0.0
    first_observed_at: float | None = None
    # The scene's authored cues (op + target), captured for diagnostics so a
    # browser failure log can name exactly which cues were expected.
    cue_ops: tuple[str, ...] = ()
    cue_targets: tuple[str, ...] = ()
    # The live per-episode context object (NOT a copy). Kept so that a verdict
    # that arrives AFTER this scene was pushed (the stream yields the verdict
    # SCENE before the Verdict object) can still be resolved at COMPLETION
    # time, when `episode_ctx.verdict` is populated, even though the push-time
    # `episode_verdict_snapshot` was None.
    episode_ctx: "_EpisodeCtx | None" = None


@dataclass
class _EpisodeCtx:
    """Per-episode identity carried by each enqueued scene.

    MUTABLE on purpose: `verdict` is filled when the episode's stream yields
    the Verdict (after the scenes were already enqueued), and all of that
    episode's scenes share one ctx object so they all see it. Bound at
    enqueue time and read at PUSH time so that compile-ahead overwriting the
    GLOBAL episode state (`_episode_repo_url`/`_episode_verdict`/
    `_episode_submitter`) for the NEXT episode can't make a still-queued
    PREVIOUS scene's push snapshot inherit the next repo's identity (which
    would mis-key or drop the leaderboard verdict)."""
    repo_url: str
    submitter: str | None
    verdict: "Verdict | None" = None


@dataclass(frozen=True)
class _EpisodeSource:
    """Where the next episode's repo + transition-scenes come from.

    `transition` drives the mini-episode author choice. `url` may be empty
    pre-pick for TRENDING_BROWSE (the actual repo URL is filled in after
    produce_trending_pick runs). `transition_scenes` carries the mini-episode
    scenes the loop should queue BEFORE the roast. `collapsed_chat_request_ids`
    are the duplicate rows that were collapsed into a single CALLBACK scene;
    they get mark_skipped(reason="callback") on compile success. `nav_scene`
    is the legacy chat-ack ScenePlannerResult kept for the one-shot path.
    """

    transition: TransitionKind
    url: str
    submitter: str | None
    chat_request_id: int | None
    nav_scene: "ScenePlannerResult | None"
    transition_scenes: tuple[Scene, ...] = ()
    prior_summary: EpisodeSummary | None = None
    collapsed_chat_request_ids: tuple[int, ...] = ()
    bad_url: bool = False


class AutonomousLoop:
    """Pipelined plan/push/watch supervisor.

    The planner runs in the background and refills a single pre-planned
    slot whenever it empties. The pusher watches HeyGen runway and commits
    the pre-planned scene the moment runway drops below the push gate.
    The watcher counts browser actions per pushed segment and records
    completion. The main `run()` loop only enforces budget and alarms.
    """

    def __init__(
        self,
        *,
        executor: BrowserExecutor,
        planner: _PlannerLike,
        runtime: ShowrunnerRuntime,
        event_log: EventLog,
        config: AutonomousLoopConfig = AutonomousLoopConfig(),
        preflight_executor: BrowserExecutor | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_debug_event: Callable[[str, dict[str, object]], None] | None = None,
        # Chat-boss mode: when set, the planner worker peeks this queue
        # before each scene. Pending chat requests preempt the
        # autonomous planner — the avatar acks the chat user, navigates
        # to their repo, and the NEXT planner iteration plans against
        # the shadow-preflight snapshot of that repo. None disables
        # chat-boss entirely (default — preserves existing behavior).
        chat_queue: "ChatRequestQueue | None" = None,
        # Episode v2: an async callable `url -> ProducedEpisode` (capture +
        # author + ground). None disables episode production even if
        # config.episode_mode is True (the loop then runs reactive).
        episode_producer=None,
        # Episode v2 — streaming variant. An async-generator callable
        # `(url, *, memory) -> AsyncIterator[SegmentPlan | Verdict]` that
        # streams scenes as the LLM emits them. When set, takes precedence
        # over `episode_producer` (the loop's `_compile_next_episode`
        # routes to the streaming branch). Cuts time-to-first-spoken-word
        # from ~46s to ~12-15s by letting scene 1 push while scenes 2..N
        # are still being authored. None preserves the one-shot path.
        episode_producer_stream=None,
        # §7+§8 — the SceneTextClient (has `complete(*, system, messages)`)
        # used for transition mini-episodes and the trending pick author.
        # Distinct from `planner` (the reactive ScenePlannerLike, which
        # exposes `plan_next_scene`, not `complete`). Pass the same client
        # that built `episode_producer_stream` — both speak to the author
        # model. None disables transition LLM authoring (template fallback
        # only — kept so tests + non-episode-mode setups still construct).
        episode_client=None,
        # Plan 7: durable verdict store backing the OBS leaderboard
        # overlay. When provided, every verdict-titled scene popped from
        # the episode deque persists (repo, score, line, submitter) to
        # `verdicts.sqlite` via the schema the orchestrator's leaderboard
        # reader expects. Optional — the show runs unchanged without it
        # (only the leaderboard goes stale). Constructed by the runner
        # when episode_producer is present.
        verdict_store=None,
        # Optional ShowConversation JSONL — durable, replayable record of
        # what the avatar said and what chat said. Best-effort; None disables.
        show_conversation=None,
        # Plan 8: pre-hydrated cross-session anti-repeat ledger. When
        # supplied, replaces the default-constructed empty ShowLedger so
        # the first compile sees prior-session verdicts in
        # `recent_slugs()` immediately (no 6 AM bounce re-roasting yester-
        # day's repos). None preserves pre-Plan-8 behavior exactly.
        show_ledger=None,
        # Optional Notifier — when supplied, the loop's existing
        # `planner_failure_alarm` and `browser_failure_alarm` sites ALSO
        # call notifier.alert() so Slack / Discord / macOS get the same
        # warning the log gets. None ⇒ alerts go to logger only (pre-
        # Notifier-wiring behavior). The runner already passes the same
        # instance to CostCap for budget alerts, so all loud signals
        # share one rate-limited sink.
        notifier=None,
        # 2026-05-28: optional chat-vibe buffer. When supplied, the loop
        # flushes the buffer right before each new episode compile and
        # threads the recent raw messages (or a one-paragraph summary
        # when count > 30) into the next episode's user payload as
        # `chat_messages`. The author may use it to slightly color
        # delivery OR ignore. Never a command. None disables chat-vibe
        # entirely (the show runs unchanged).
        chat_vibe_buffer: "ChatVibeBuffer | None" = None,
        # 2026-05-29: optional unified chat event buffer. SUPERSEDES
        # chat_vibe_buffer for the reactor — every chat message (URL +
        # non-URL) flows here, and the reactor reads/consumes from this
        # single feed. URL drops carry github_url/github_repo so the
        # reactor can phrase URL-aware reactions without re-parsing.
        # None disables the reactor entirely. Independent of chat_vibe_buffer:
        # chat_vibe_buffer (legacy) is for the episode author's chat_messages
        # context, chat_event_buffer is for the reactor.
        chat_event_buffer: "ChatEventBuffer | None" = None,
        # 2026-05-29: optional path to the anti-repeat JSON snapshot. When
        # supplied, the loop:
        #   1. Hydrates `_recently_visited` and `_recent_spoken_texts`
        #      from this file at boot (if it exists and is parseable).
        #   2. Atomically saves the current snapshot after every scene
        #      completion so a restart never loses the last few URLs /
        #      narrations the show just covered.
        # None disables persistence — the loop starts with empty buffers
        # exactly as before (pre-Plan-9 behavior).
        anti_repeat_state_path: "Path | str | None" = None,
        # 2026-05-29 Plan 11: optional path to the now-roasting JSON
        # publish file. When set, the loop atomically writes the
        # current repo + submitter + start-time after every
        # episode_stream_opened. The orchestrator's queue overlay
        # reads the same file (with a freshness TTL) to render
        # accurate "currently roasting" info. None disables
        # publishing — the overlay falls back to its prior behavior
        # (most-recently-fired chat row, which is stale for
        # seed/trending episodes).
        now_roasting_state_path: "Path | str | None" = None,
        score_reveal_state_path: "Path | str | None" = None,
    ):
        self._executor = executor
        self._preflight_executor = preflight_executor
        self._planner = planner
        self._runtime = runtime
        self._event_log = event_log
        self._config = config
        self._clock = clock
        self._chat_queue = chat_queue
        # Issue 5 (2026-05-31): chat request ids that already got a quick
        # pending-ack scene, so a repo dropped mid-roast is acknowledged once
        # (not re-acked every push) before it becomes the next episode.
        self._chat_acked_ids: set[int] = set()
        # 2026-05-28: optional chat-vibe buffer. The flush helper
        # (`_flush_chat_vibe`) reads + (rarely) summarizes + marks consumed
        # in one pass at the start of each episode compile. None ⇒ no
        # flush, no `chat_messages` field in author payloads (the show
        # runs unchanged).
        self._chat_vibe_buffer = chat_vibe_buffer
        # 2026-05-29: unified chat event buffer (reactor's source). The
        # reactor uses this; the legacy chat_vibe_buffer keeps feeding
        # the episode author's chat_messages payload.
        self._chat_event_buffer = chat_event_buffer
        self._episode_producer = episode_producer
        self._episode_producer_stream = episode_producer_stream
        self._episode_client = episode_client
        # Episode v2 state: pre-grounded scenes for the current episode,
        # popped one at a time into the planned slot.
        self._episode_scenes: deque[SegmentPlan] = deque()
        # Rotates the reading-beat murmur so the per-episode opener never
        # settles into one catchphrase (see _READING_BEAT_MURMURS). 2026-06-04:
        # seed at a RANDOM offset — it used to start at 0 every process, so short
        # runs always opened with murmur 0/1 ("Okay, let's read this" / "Alright,
        # let's scroll through" each appeared 4x in the corpus). Rotation within a
        # run stays deterministic.
        self._reading_beat_idx: int = random.randrange(len(_READING_BEAT_MURMURS))
        # Per-scene episode identity, keyed by id(plan). Bound at enqueue,
        # read+popped at push, so a leftover previous-episode scene keeps its
        # own repo/verdict/submitter even after compile-ahead overwrote the
        # global episode state for the next episode.
        self._scene_episode_ctx: dict[int, _EpisodeCtx] = {}
        # Item 1 / Q5 (2026-06-01): viewer-submitted repos awaiting their visible
        # direct-navigate, keyed by NORMALIZED repo URL → target URL. Recorded
        # at compile time, fired by `_sync_playback_current` when the repo's
        # scene reaches the FRONT of the in-flight speech queue (its audio
        # actually starts), NOT at serve/push (which ran ~50s ahead of playback
        # while the prior episode was still spoken) and NOT via google_visit
        # (which tripped google.com/sorry captchas).
        self._pending_chat_nav: dict[str, str] = {}
        # Q2 (2026-06-01): the repo last published to the now-roasting overlay.
        # The overlay flips to a repo only when its audio is on (the spoken
        # repo), tracked here so we publish once per change, not at compile/push.
        self._now_roasting_published_repo: str | None = None
        # One-time cold-open guard (issue 2): emit a deterministic opener at
        # boot so the first push isn't gated on ~30s of authoring.
        self._cold_open_done: bool = False
        self._episode_repo_url: str = ""
        self._episode_seeded: bool = False
        self._episode_verdict = None  # ProducedEpisode.verdict; surfaced in Plan 7
        # Plan 7: durable verdict store + idempotency flag. The flag is
        # reset in `_compile_next_episode*` so each episode gets exactly
        # ONE persist call when its verdict-titled scene is served. A
        # cut-short episode (URL divergence clears the deque before the
        # verdict scene pops) is NOT persisted — correct lifecycle, only
        # aired verdicts count on the leaderboard.
        self._verdict_store = verdict_store
        self._show_conversation = show_conversation
        self._episode_verdict_persisted: bool = False
        # Live HeyGen session id (= M1 stream_id = Temporal workflow_id = the
        # Datadog join key), observed from M1 runtime status. Stamped onto the
        # event_log and verdict_store so every showrunner record joins to
        # M1/backend data by one key (docs/OBSERVABILITY_DESIGN.md §2).
        self._heygen_session_id: str | None = None
        # Player-clock starvation diagnostic (2026-06-01): wall time the current
        # run of "player clock not ready" push rejections began, and the last
        # time we warned about it (throttle). None ⇒ not currently blocked.
        self._player_clock_block_since: float | None = None
        self._player_clock_warned_at: float = 0.0
        # Player-clock stall detector state (2026-06-01 Option A): last observed
        # currentTime and the wall time it last ADVANCED. Drives `_real_buffer_low`
        # so the decoded-buffer override only fires on a genuine freeze.
        self._last_pc_ct_sec: float | None = None
        self._last_pc_advance_wall: float | None = None
        # 2026-05-28: snapshot-based persist idempotency. Each verdict
        # scene's segment_id goes in here after its persist completes,
        # so a redundant scene_completed event for the same segment
        # can't double-record (even if the per-episode flag has been
        # reset by the next compile-ahead).
        self._persisted_verdict_segment_ids: set[str] = set()
        # Optional notifier for `*_failure_alarm` sites. None ⇒ no external
        # dispatch (logger only). The runner builds this from
        # Notifier.from_env() and shares the same instance with CostCap.
        self._notifier = notifier
        # §7+§8 — wall-clock when `_episode_in_transitions` was set, used
        # as a safety timeout. If the transition cues TRULY fail (executor
        # crash, page 404, audio stall before click cue fires, etc.) the
        # flag would otherwise stay True forever and the divergence guard
        # would never fire. We force-clear after
        # `_episode_transition_max_sec` from the set time, then the
        # divergence guard runs and the force-navigate recovery in
        # `_next_episode_scene` realigns the visible browser with the
        # expected URL.
        #
        # Was 90s before 2026-05-29. Reduced to 45s because the recovery
        # is now non-destructive (force-navigate instead of drop) — we
        # no longer pay a 90s silence to confirm the cascade. With the
        # pick scene's click anchor moved to the FIRST quarter of pick
        # narration, normal-flow `_mark_completed` clears the flag well
        # under 30s in healthy runs; 45s is a comfortable safety net
        # for stall scenarios without leaving the show silent for over
        # a minute.
        self._episode_in_transitions_set_at: float | None = None
        self._episode_transition_max_sec: float = 45.0
        # Plan 5: the twitch_user who submitted the current chat episode
        # (None when the episode came from the seed or scout filler). Plan 7
        # threads this into the persisted leaderboard row.
        self._episode_submitter: str | None = None
        # Plan 6: cross-episode memory ledger. Rendered into the author's
        # `memory=` payload BEFORE producing the next episode so the LLM
        # picks fresh angles. Updated AFTER each episode with the just-
        # finished repo's summary (verdict, beats, submitter). In-memory
        # only; durable per-repo scoring is Plan 7's verdict_store.
        # Plan 8: the runner may pass a pre-hydrated ledger built from
        # verdict_store.recent_summaries() so prior-session repos survive
        # a process restart.
        self._show_ledger: ShowLedger = show_ledger if show_ledger is not None else ShowLedger()
        # §7+§8 — cross-episode loop closure
        self._pending_trending_map: TrendingMap | None = None
        self._trending_preflight_task: asyncio.Task | None = None
        self._callback_enabled: bool = True
        self._autonomous_trending_on_empty: bool = True
        # Slop source (autonomous GitHub-search fuel, the fallback BELOW
        # trending). None ⇒ absent (no token / not wired) and the loop
        # degrades trending-exhaustion straight to standby. `_slop_source_first`
        # forces it AHEAD of trending for one run (SHOWRUNNER_SLOP_SOURCE_FIRST)
        # so the operator can watch the full pipeline on a slop repo right away.
        self._slop_source = None
        self._slop_source_first: bool = False
        # §7+§8 — multi-scene transitions (TRENDING_BROWSE: browse → pick →
        # roast) navigate the visible browser through intermediate URLs.
        # While the transition scenes play, _episode_repo_url is set to
        # the FINAL repo (entry.repo_url) but the visible browser is still
        # somewhere upstream (prev repo, /trending, etc). The divergence
        # guard would otherwise cancel the just-spawned stream after the
        # browse scene's pop (verified 2026-05-28: 3 trending compiles in
        # a row each got cancelled with `dropped=3` and only 1 roast scene
        # ever streamed). This flag tells the divergence guard "we're mid-
        # transition, don't compare URLs." Set when trending transitions
        # are queued; cleared when the first roast scene arrives OR the
        # stream task ends (finally block — covers cancel/fail).
        self._episode_in_transitions: bool = False
        # Streaming state. Only used when `episode_producer_stream` is set.
        # `_episode_stream_task` is the background coroutine consuming the
        # producer's AsyncIterator (capture + LLM stream + per-scene
        # grounding). `_episode_stream_complete` is True when the task has
        # finished (success OR failure) — Plans 6/7 will check this before
        # recording a summary / persisting the verdict so a mid-stream
        # `_episode_scenes` drain (next scene still in flight) doesn't get
        # mistaken for "episode over." `_episode_stream_scene_event` fires
        # every time a scene is appended (or the stream completes); the
        # caller waits on it so `_next_episode_scene` doesn't churn back to
        # reactive between scenes 1 and 2 of a slow stream.
        self._episode_stream_task: asyncio.Task | None = None
        # OUTER compile-ahead task — distinct from `_episode_stream_task` (the
        # INNER scene-pump). They MUST NOT share a field: compile-ahead runs
        # `_compile_next_episode_streaming` in a task and assigns it here;
        # that method's top guard checks `_episode_stream_task`. If both used
        # the same field, the compile-ahead task would see ITSELF as an
        # in-flight stream (create_task assigns before the coro body runs) and
        # return immediately — compile-ahead would silently no-op.
        self._compile_ahead_task: asyncio.Task | None = None
        self._episode_stream_complete: bool = True  # idle by default
        self._episode_stream_scene_event: asyncio.Event = asyncio.Event()
        # How long `_next_episode_scene` waits for the next scene when the
        # deque is empty mid-stream. Single-scene LLM generation is ~5-8s;
        # 12s leaves headroom for the verdict. Bigger waits stall the show
        # if the stream dies silently; smaller waits churn back to reactive
        # on slow scenes. Configurable so tests can run sub-second.
        self._episode_stream_scene_wait_sec: float = 12.0
        # Bounded wait for the FIRST scene in a seed episode (no chat-ack
        # already in the deque). Capture + first chunk is usually ~10-15s.
        self._episode_stream_first_scene_wait_sec: float = 60.0
        # Optional bridge for Diff C observability — fires synchronously on
        # planner / pusher state transitions so external tooling (the run
        # script's debug sink → M1 /debug/showrunner_event → trace_live_e2e)
        # can see scene_attempt_count, repair_reasons, slot_ready_age,
        # time_waiting_for_runway, planning_blocked_reason, etc.
        # Returning None / raising in the callback is safe (we never let
        # observability affect the show).
        self._on_debug_event = on_debug_event
        self._state = AutonomousLoopState()
        self._latest_runtime_status: RuntimeStatus | None = None
        self._latest_memory: PromptMemory | None = None
        self._stop_event = asyncio.Event()
        self._stop_reason: str | None = None
        self._planned_slot: ScenePlannerResult | None = None
        self._slot_lock = asyncio.Lock()
        self._plan_ready = asyncio.Event()
        self._slot_empty = asyncio.Event()
        self._slot_empty.set()  # planner starts immediately
        # Push-cadence pacing: wall-clock of the last successful append to
        # HeyGen. Used only when config.min_inter_push_sec > 0; otherwise
        # this stays 0.0 and the pacing block is a no-op (reactive default).
        self._last_push_at: float = 0.0
        # Once-per-stretch log flag for the round-trip cutaway push gate.
        self._round_trip_hold_logged: bool = False
        self._in_flight: dict[str, _PushedScene] = {}
        # Track whether the planner is currently in a blocked state so we
        # only log on transitions (block start, block end) instead of every
        # poll tick. The old behavior produced ~100 log lines for a single
        # ~60s block window.
        self._planning_blocked_logged: bool = False
        # Same transition-only logging for the scheduled-dirty guard:
        # don't author NEW content from the visible browser while it has
        # an unfired page-changing cue queued (the page is about to
        # change). Log once on block, once on release.
        self._stale_visible_blocked_logged: bool = False
        # Episode-mode bypass (2026-05-31): when the visible browser is dirty
        # but a pre-grounded episode scene is already queued, the planner
        # serves that scene instead of blocking. Logged once per dirty stretch.
        self._stale_visible_bypassed_logged: bool = False
        self._recently_visited: deque[str] = deque(maxlen=config.recently_visited_window)
        # 2026-05-29 Plan 9: optional cross-session persistence path. The
        # in-memory deques (_recently_visited, _recent_spoken_texts) get
        # hydrated from disk during __init__ (below) and saved after every
        # scene completion. Persistence is best-effort — a failed save
        # logs and keeps the show running.
        self._anti_repeat_state_path = (
            Path(anti_repeat_state_path) if anti_repeat_state_path is not None else None
        )
        # Plan 11 — now-roasting publish path (separate from anti-repeat
        # so different state files have different lifecycles).
        self._now_roasting_state_path = (
            Path(now_roasting_state_path) if now_roasting_state_path is not None else None
        )
        # Score-stamp reveal path (2026-06-01): written at verdict SPEAK time so
        # the M1 score-stamp overlay slams the card in as the avatar says N/100.
        self._score_reveal_state_path = (
            Path(score_reveal_state_path) if score_reveal_state_path is not None else None
        )
        self._skip_next_scout_once = False
        self._pending_preflight_page: PageSnapshot | None = None
        self._pending_preflight_screenshot: bytes | None = None
        self._pending_preflight_hint = ""
        # Phase 1 layered memory: deterministic scoreboard for the
        # current repo arc. Producer is `update_show_state`, fed by
        # _mark_completed after each scene commits. Consumer is the
        # planner via `ScenePlannerContext.show_state`. Also used as
        # input to the anti-repeat validator (used_phrases) and the
        # rotating safe_fallback (variant pick).
        self._show_state: RepoRoastState = RepoRoastState()
        # Spoken-narration history for anti-repeat. Most-recent first.
        # Bounded; we only need the last ~6 to feed a window of 4.
        self._recent_spoken_texts: deque[str] = deque(maxlen=6)
        # 2026-05-29 Plan 9: hydrate the anti-repeat deques from disk so
        # a restart doesn't lose the immediately-prior session's URL +
        # phrase history. Fail-safe: any load error → empty deques (same
        # as no-persistence behavior). Best-effort — never raises.
        if self._anti_repeat_state_path is not None:
            try:
                ar_state = _ar_load_state(self._anti_repeat_state_path)
            except Exception as e:  # noqa: BLE001 — defensive; load_state already swallows
                logger.warning(
                    "autonomous_loop.anti_repeat_load_failed path=%s error=%s",
                    self._anti_repeat_state_path, str(e)[:160],
                )
                ar_state = _ARState()
            for url in ar_state.recently_visited:
                self._recently_visited.append(url)
            for txt in ar_state.recent_spoken_texts:
                self._recent_spoken_texts.append(txt)
            if ar_state.recently_visited or ar_state.recent_spoken_texts:
                logger.info(
                    "autonomous_loop.anti_repeat_hydrated visited=%s spoken=%s path=%s",
                    len(ar_state.recently_visited),
                    len(ar_state.recent_spoken_texts),
                    self._anti_repeat_state_path,
                )
        # Stabilization pass: scout_handoff LRU state. Higher value =
        # more recently used. Symmetric with safe_fallback's variant
        # tracker. Closes the last visible repetition hole — before
        # this, two consecutive scout handoffs were ~92% identical
        # because the narration was a single hardcoded template.
        self._scout_handoff_variant_last_used: list[int] = [0] * len(_SCOUT_HANDOFF_VARIANTS)
        self._scout_handoff_call_order: int = 0
        # Chat-reactor engagement state (2026-06-01). The reactor may now fire
        # a few times per episode (not once), so we hard-cap per episode to
        # keep it from becoming a reply thread, and keep recent reaction texts
        # so consecutive reactions don't reuse phrasing.
        self._recent_reaction_texts: deque[str] = deque(maxlen=6)
        self._reactions_this_episode: int = 0
        self._reaction_episode_key: str = ""
        self._last_reaction_at: float | None = None

    @property
    def state(self) -> AutonomousLoopState:
        return self._state

    async def run(self) -> AutonomousLoopReport:
        started_at = self._clock()
        ok = True

        logger.info(
            "autonomous_loop.start",
            extra={
                "max_scenes": self._config.max_scenes,
                "timeout_sec": self._config.timeout_sec,
                "vision_enabled": self._config.vision_enabled,
            },
        )
        planner_task = asyncio.create_task(self._planner_worker(), name="autonomous_planner")
        pusher_task = asyncio.create_task(self._pusher_worker(), name="autonomous_pusher")
        watcher_task = asyncio.create_task(self._watcher_worker(), name="autonomous_watcher")
        # Chat reactor (2026-05-29 v2: unified). Always spawned — the
        # worker itself no-ops when chat_event_buffer is None OR no LLM
        # client is wired, so an unconfigured environment just sees the
        # task idle. When wired, the reactor sees every chat message
        # (URL drops + chatter), calls the LLM on every tick that has
        # unconsumed events, and inserts a brief reaction at the front
        # of the deque when the LLM chooses to react. The LLM decides
        # — there are no debounce/threshold/cooldown gates anymore.
        chat_reactor_task: asyncio.Task | None = asyncio.create_task(
            self._chat_reactor_worker(), name="autonomous_chat_reactor",
        )

        try:
            while not self._stop_event.is_set():
                budget = self._budget_check(started_at)
                if budget is not None:
                    self._raise_stop(budget)
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._config.main_tick_interval_sec)
                except asyncio.TimeoutError:
                    continue
        finally:
            self._stop_event.set()
            self._plan_ready.set()
            self._slot_empty.set()
            for task in (planner_task, pusher_task, watcher_task):
                task.cancel()
            if chat_reactor_task is not None:
                chat_reactor_task.cancel()
            # Cancel any in-flight episode stream so the underlying
            # `messages.stream` context manager (and the hidden-browser
            # capture coroutine) tear down cleanly on shutdown.
            if self._stream_active():
                self._episode_stream_task.cancel()
            compile_ahead = getattr(self, "_compile_ahead_task", None)
            if compile_ahead is not None and not compile_ahead.done():
                compile_ahead.cancel()
            tasks_to_await = [planner_task, pusher_task, watcher_task]
            if chat_reactor_task is not None:
                tasks_to_await.append(chat_reactor_task)
            await asyncio.gather(*tasks_to_await, return_exceptions=True)
            if self._episode_stream_task is not None:
                try:
                    await self._episode_stream_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            compile_ahead = getattr(self, "_compile_ahead_task", None)
            if compile_ahead is not None:
                try:
                    await compile_ahead
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

        stop_reason = self._stop_reason or "completed"
        self._state.last_stop_reason = stop_reason
        if stop_reason in ("planner_failure_alarm", "browser_failure_alarm"):
            ok = False

        if self._latest_memory is None:
            self._latest_memory = compact_memory(
                self._event_log, current_state=f"Autonomous loop stopped: {stop_reason}."
            )

        return AutonomousLoopReport(
            ok=ok,
            stop_reason=stop_reason,
            state=self._state,
            runtime_status=self._latest_runtime_status,
            memory_recent=self._latest_memory.recent_summary,
            elapsed_sec=round(self._clock() - started_at, 2),
        )

    async def _planner_worker(self) -> None:
        while not self._stop_event.is_set():
            slot_empty_ready_at = self._clock()
            try:
                await self._slot_empty.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            if self._max_scene_goal_reached():
                return
            if self._planning_budget_exhausted():
                # Emit ONCE per blocking window (transition into blocked
                # state). The poll runs every actions_poll_interval_sec; a
                # 60s block used to produce ~120 identical log lines, which
                # made real signal hard to find. Pair with a matching
                # `planning_unblocked` line below when the block clears.
                if not self._planning_blocked_logged:
                    blocked_reason = self._planning_blocked_reason()
                    logger.info(
                        "autonomous_loop.planning_blocked",
                        extra={
                            "planning_blocked_reason": blocked_reason,
                            "in_flight": len(self._in_flight),
                            "max_in_flight_scenes": self._config.max_in_flight_scenes,
                        },
                    )
                    self._emit_debug(
                        "planning_blocked",
                        {
                            "planning_blocked_reason": blocked_reason,
                            "in_flight": len(self._in_flight),
                            "max_in_flight_scenes": self._config.max_in_flight_scenes,
                        },
                    )
                    self._planning_blocked_logged = True
                await asyncio.sleep(self._config.actions_poll_interval_sec)
                continue
            if self._planning_blocked_logged:
                logger.info(
                    "autonomous_loop.planning_unblocked",
                    extra={"in_flight": len(self._in_flight)},
                )
                self._planning_blocked_logged = False
            planning_started = self._clock()
            # `slot_ready_age` = how long the slot has been empty (i.e.
            # how long the planner has been free to start this scene). If
            # this is consistently > 0.5s, that's a signal that an outer
            # gate is keeping the planner idle when it could be planning.
            slot_ready_age = max(0.0, planning_started - slot_empty_ready_at)
            # Chat-boss preemption: a pending viewer request beats the
            # autonomous planner. We build a 1-2 sentence ack scene
            # in-process (no LLM call here — the ack was pre-baked by
            # chat_ingester) and dispatch shadow-preflight to the chat
            # URL in parallel, so the NEXT iteration's planner reads
            # the preflight snapshot and the cursor lands on the new
            # repo while the ack is still being spoken.
            #
            # Plan 5: in EPISODE mode this reactive preemption is OFF — the
            # episode seeding owns chat (one chat row ⇒ one full episode),
            # so we don't double-handle the same row.
            chat_scene = (
                await self._maybe_dequeue_chat_request()
                if self._reactive_chat_enabled()
                else None
            )
            if chat_scene is not None:
                async with self._slot_lock:
                    self._planned_slot = chat_scene
                    self._plan_ready.set()
                    self._slot_empty.clear()
                self._emit_debug(
                    "chat_scene_planned",
                    {
                        "title": chat_scene.plan.title,
                        "url": chat_scene.request.url,
                        "ack_source": chat_scene.request.source_label,
                        "slot_ready_age_sec": round(slot_ready_age, 2),
                    },
                )
                continue
            # Scheduled-dirty guard (planning-SOURCE guard, NOT a push
            # wait). If an in-flight scene has an unfired page-changing
            # cue, the visible browser is about to navigate — its current
            # page is stale for planning. Authoring NEW content from it
            # produces scenes whose cues fire on the wrong page (the
            # 2026-05-26 Trending→UA failure: planner snapshotted Trending
            # while a queued click to UA was pending, authored an ECC
            # scene, then the click moved the browser to UA and the ECC
            # highlight fired on UA and failed).
            #
            # Planning ahead is fine; planning from a page about to change
            # is not. A valid projected/preflight snapshot represents the
            # POST-navigation page, so planning from THAT is allowed (one
            # scene, tied to the queued handoff). Only block when the
            # visible browser is dirty AND we have no preflight to plan
            # from. Pushing/queueing stays fast — this gate only governs
            # the planning SOURCE.
            dirty_reason = self._visible_browser_dirty_reason()
            # Episode-mode bypass: the stale-visible guard exists to keep
            # REACTIVE planning off a page that's mid-navigation. But an
            # already-authored episode scene queued in `_episode_scenes` is
            # pre-grounded — `_next_episode_scene` serves it WITHOUT a fresh
            # visible snapshot, and its browser cues fire later when the
            # audio reaches them (a transition click/back may still be
            # in-flight). Holding it here stalled the show for 42.8s on
            # 2026-05-31 while the next FlClash claim sat ready in the deque.
            # So when a pre-grounded scene is ready, do NOT block — fall
            # through to `_plan_one_scene`, which serves it snapshot-free.
            if (
                dirty_reason is not None
                and self._pending_preflight_page is None
                and self._has_ready_episode_scene()
            ):
                if not self._stale_visible_bypassed_logged:
                    logger.info(
                        "autonomous_loop.stale_visible_episode_bypass",
                        extra={
                            "dirty_reason": dirty_reason,
                            "queued_scenes": len(self._episode_scenes),
                        },
                    )
                    self._emit_debug(
                        "stale_visible_episode_bypass",
                        {
                            "dirty_reason": dirty_reason,
                            "queued_scenes": len(self._episode_scenes),
                        },
                    )
                    self._stale_visible_bypassed_logged = True
            elif dirty_reason is not None and self._pending_preflight_page is None:
                self._stale_visible_bypassed_logged = False
                visible_url = self._safe_visible_url()
                # dirty_reason is "in_flight_page_change_pending:<segment_id>".
                # Resolve that segment back to its projected destination so
                # the trace shows WHERE the visible browser is heading — a
                # null projected_url here made the blocked event untrustworthy
                # (you couldn't tell what the guard was waiting on).
                dirty_seg = dirty_reason.split(":", 1)[-1] if ":" in dirty_reason else None
                dirty_scene = self._in_flight.get(dirty_seg) if dirty_seg else None
                blocked_projected_url = dirty_scene.projected_url if dirty_scene else None
                if not self._stale_visible_blocked_logged:
                    logger.info(
                        "autonomous_loop.stale_visible_snapshot_blocked",
                        extra={
                            "dirty_reason": dirty_reason,
                            "visible_url": visible_url,
                            "projected_url": blocked_projected_url,
                        },
                    )
                    self._emit_debug(
                        "stale_visible_snapshot_blocked",
                        {
                            "visible_url": visible_url,
                            "projected_url": blocked_projected_url,
                            "dirty_reason": dirty_reason,
                            "preflight_segment_id": dirty_seg,
                            "preflight_consumed": True,
                            "stale_visible_snapshot_blocked": True,
                        },
                    )
                    self._stale_visible_blocked_logged = True
                await asyncio.sleep(self._config.actions_poll_interval_sec)
                continue
            if dirty_reason is None:
                # Browser is clean again — reset the bypass one-shot so the
                # next dirty stretch logs its bypass afresh.
                self._stale_visible_bypassed_logged = False
            if self._stale_visible_blocked_logged:
                logger.info(
                    "autonomous_loop.stale_visible_snapshot_unblocked",
                    extra={"visible_url": self._safe_visible_url()},
                )
                self._stale_visible_blocked_logged = False
            # Capture the planning SOURCE for trace/debug: did this scene
            # plan from a projected/preflight snapshot, or from the live
            # visible browser? (Used to confirm the guard kept us off a
            # stale visible page.)
            _planning_from_preflight = self._pending_preflight_page is not None
            _planning_projected_url = (
                self._pending_preflight_page.url if self._pending_preflight_page else None
            )
            _planning_visible_url = self._safe_visible_url()
            try:
                scene = await self._plan_one_scene()
            except asyncio.CancelledError:
                return
            except ScenePlannerError as e:
                self._record_planner_failure(None, e)
                if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
                    self._raise_stop("planner_failure_alarm")
                    return
                await asyncio.sleep(self._config.planner_retry_backoff_sec)
                continue
            except Exception as e:  # noqa: BLE001 - planner must not crash the loop
                self._record_planner_failure(None, e)
                if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
                    self._raise_stop("planner_failure_alarm")
                    return
                await asyncio.sleep(self._config.planner_retry_backoff_sec)
                continue
            planning_sec = self._clock() - planning_started
            self._state.consecutive_planner_failures = 0
            if scene.used_fallback:
                logger.warning("autonomous_loop.planner_used_fallback reason=%s", scene.fallback_reason)
            async with self._slot_lock:
                self._planned_slot = scene
                self._plan_ready.set()
                self._slot_empty.clear()
            scene_planned_payload = {
                "title": scene.plan.title,
                "url": scene.request.url,
                "cues": len(scene.plan.cues),
                "used_fallback": scene.used_fallback,
                "fallback_reason": scene.fallback_reason,
                "planning_sec": round(planning_sec, 2),
                # Diff C observability: how many LLM attempts this scene
                # required, and what the validator rejected on each
                # failed attempt. With repair-attempts capped at 1, a
                # value > 2 should be impossible; repair_reasons lets us
                # see the actual rejection pattern over time.
                "scene_attempt_count": getattr(scene, "scene_attempt_count", 1),
                "repair_reasons": list(getattr(scene, "repair_reasons", ())),
                # Phase 3c: categorize each repair reason so a debug
                # consumer can group "we hit verdict_blocked 4 times
                # this hour" without parsing free text.
                "repair_reason_categories": [
                    categorize_rejection_reason(r)
                    for r in getattr(scene, "repair_reasons", ())
                ],
                "slot_ready_age_sec": round(slot_ready_age, 2),
                # Planning-source guard observability.
                "planned_from": "preflight" if _planning_from_preflight else "visible",
                "projected_url": _planning_projected_url,
                "visible_url": _planning_visible_url,
                "preflight_consumed": _planning_from_preflight,
            }
            logger.info("autonomous_loop.scene_planned", extra=scene_planned_payload)
            self._emit_debug("scene_planned", scene_planned_payload)
            # Phase 3a beat_decision observability — emit a structured
            # snapshot of the show-state scoreboard at the moment the
            # planner finished authoring. 3b's enforcer will use the
            # same shape to gate forbidden beats / premature verdicts.
            self._emit_debug(
                "beat_decision",
                _build_beat_decision_payload(self._show_state, scene),
            )

    async def _pusher_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._plan_ready.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            if self._max_scene_goal_reached():
                return
            if self._scene_push_budget_exhausted():
                # AUDIO UPTIME WINS (2026-06-01 freeze fix): the in-flight COUNT
                # cap is a scene-fan-out heuristic that clears only on scene
                # COMPLETION (~30-50s after push, bound to a late word in
                # sequentially-buffered audio). With backlog it saturates and
                # the pusher stalls a whole scene's duration with NO append —
                # HeyGen drains its decoded buffer, 404-storms, and freezes. The
                # runway gate (below) is the real queue-depth bound, so when the
                # buffer is at risk, bypass the cap and let the gate decide. The
                # `max_scenes` run limit is never bypassed.
                bypass_for_audio = False
                _eff = None
                if self._push_capped_by_in_flight_only():
                    try:
                        _status = await self._runtime.status()
                        _eff, _ = self._effective_runway(_status)
                        _gate_runway = float(_status.snapshot.heygen_runway_sec)
                        # Bypass the in-flight COUNT cap only when the runway is
                        # genuinely low AND below the high-water cap (the real
                        # buffered audio). The real_buffer_low trigger is gone
                        # (2026-06-02) — it was structurally always-on and drove
                        # the overshoot; the high-water keeps the bypass from
                        # feeding into an already-deep buffer.
                        bypass_for_audio = (
                            _eff <= self._config.heygen_push_below_sec
                            and _gate_runway < getattr(self._config, "heygen_target_high_sec", 55.0)
                            # #2b: do NOT bypass the in-flight cap into an already
                            # deep pushed-but-unspoken backlog — that's the
                            # over-push that B can't see. This is the real bound.
                            and not self._pending_over_ceiling()
                        )
                    except Exception as e:  # noqa: BLE001 - never block voice on a status hiccup
                        logger.warning(
                            "autonomous_loop.push_budget_gate_status_failed error=%s",
                            str(e)[:120],
                        )
                        bypass_for_audio = True  # fail OPEN — audio uptime wins
                if bypass_for_audio:
                    payload = {
                        "in_flight": len(self._in_flight),
                        "max_in_flight_scenes": self._config.max_in_flight_scenes,
                        "effective_runway_sec": round(float(_eff), 2) if _eff is not None else None,
                    }
                    logger.info(
                        "autonomous_loop.push_budget_bypassed_for_audio in_flight=%d "
                        "max_in_flight_scenes=%d effective_runway_sec=%s",
                        payload["in_flight"],
                        payload["max_in_flight_scenes"],
                        payload["effective_runway_sec"],
                    )
                    self._emit_debug("push_budget_bypassed_for_audio", payload)
                    # fall through to the round-trip gate + runway gate + push.
                else:
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(), timeout=self._config.actions_poll_interval_sec
                        )
                    except asyncio.TimeoutError:
                        continue
                    return
            # Round-trip cutaway gate (2026-05-31): hold the NEXT push while an
            # in-flight visit_link/inspect_link round-trip hasn't returned to
            # origin, so the next scene's cues can't fire on the cutaway
            # destination (the 04:31 bug). The slot stays filled; we re-check
            # each tick. Only TRUE round-trips gate here (not one-way page
            # changes), so ordinary transitions don't starve.
            #
            # AUDIO UPTIME WINS (2026-05-31): this hold must NEVER starve speech.
            # If the return cue is slow/stuck while the audio buffer drains, a
            # frozen avatar is far worse than the next scene's cues briefly
            # landing on the cutaway page. So only hold while there's runway to
            # spare — once the EFFECTIVE runway is at/below the push threshold,
            # bypass the hold and push (the visit's audio is nearly done anyway;
            # its `back` will still fire when its own audio reaches it).
            if self._inflight_round_trip_return_pending():
                bypass_for_audio = False
                _eff = None
                try:
                    _status = await self._runtime.status()
                    _eff, _ = self._effective_runway(_status)
                    bypass_for_audio = _eff <= self._config.heygen_push_below_sec
                except Exception as e:  # noqa: BLE001 - never block voice on a status hiccup
                    logger.warning("autonomous_loop.round_trip_gate_status_failed error=%s", str(e)[:120])
                    bypass_for_audio = True  # fail OPEN — audio uptime wins
                if bypass_for_audio:
                    logger.info(
                        "autonomous_loop.round_trip_hold_bypassed_for_audio effective_runway_sec=%s",
                        round(float(_eff), 2) if _eff is not None else None,
                    )
                    self._emit_debug(
                        "round_trip_hold_bypassed_for_audio",
                        {"effective_runway_sec": round(float(_eff), 2) if _eff is not None else None},
                    )
                    self._round_trip_hold_logged = False
                    # fall through to the runway gate + push below.
                else:
                    if not getattr(self, "_round_trip_hold_logged", False):
                        logger.info("autonomous_loop.push_held_for_round_trip_return")
                        self._emit_debug("push_held_for_round_trip_return", {})
                        self._round_trip_hold_logged = True
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(), timeout=self._config.actions_poll_interval_sec
                        )
                    except asyncio.TimeoutError:
                        continue
                    return
            if getattr(self, "_round_trip_hold_logged", False):
                logger.info("autonomous_loop.push_held_for_round_trip_cleared")
                self._round_trip_hold_logged = False
            # Voice gate: don't push if HeyGen runway is still high (e.g.
            # an earlier push hasn't drained, or another producer is alive).
            # Browser action completion is tracked by watcher_worker and must
            # never block the voice runway.
            if not await self._wait_until_runway_low():
                return

            # Push-cadence floor (config.min_inter_push_sec): mimic reactive's
            # natural ~5-8s drip when episode mode would otherwise burst-push
            # several scenes in <1s (which violates HeyGen's "keep appending"
            # implicit contract and starves the HLS pipeline). No-op when
            # min_inter_push_sec == 0 (reactive default) or no prior push yet.
            if self._config.min_inter_push_sec > 0.0 and self._last_push_at > 0.0:
                elapsed = self._clock() - self._last_push_at
                remaining = self._config.min_inter_push_sec - elapsed
                if remaining > 0.0:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        pass
                    if self._stop_event.is_set():
                        return

            async with self._slot_lock:
                scene = self._planned_slot
                self._planned_slot = None
                self._plan_ready.clear()

            if scene is None:
                self._slot_empty.set()
                continue

            segment_id = self._next_segment_id()
            self._state.last_segment_id = segment_id
            commit = self._runtime.accept_plan(
                scene.plan,
                segment_id=segment_id,
                extra_known_slugs=self._episode_known_slugs(scene.plan),
            )
            if not commit.accepted:
                # 2026-05-28 — surface this loudly. Previously the
                # silent _record_planner_failure (which only logs to
                # event_log, not to showrunner.log) hid a real bug:
                # transition browse scenes over the 26s speech cap were
                # being dropped here, taking their navigate cue with
                # them, which broke the whole transition flow. The
                # warning makes the next compile-ahead failure visible
                # to anyone reading the live log.
                logger.warning(
                    "autonomous_loop.segment_rejected segment_id=%s title=%s source=%s reason=%s",
                    segment_id,
                    getattr(scene.plan, "title", ""),
                    getattr(scene.plan, "source", ""),
                    commit.reason,
                )
                self._record_planner_failure(segment_id, ScenePlannerError(commit.reason))
                # The plan never reaches push (where the ctx is popped) — drop
                # its ctx entry now so the id-keyed table can't leak / be hit
                # by a later id reuse.
                self._drop_scene_ctx(scene.plan)
                # Fix 5 (2026-05-31): back off before re-planning. A full
                # committed queue (hard cap) or a persistently-rejecting plan
                # would otherwise tight-loop accept→reject thousands of times a
                # minute (the storm enqueued 14,728 hard-cap rejections in
                # ~51s). One poll interval keeps the rate sane while still
                # recovering once the queue drains.
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                self._slot_empty.set()
                continue
            push = await self._push_committed_segment(segment_id)
            if push is None:
                # A push EXCEPTION abandoned this scene inside
                # _push_committed_segment. Do NOT `return` here — that exited
                # the pusher worker and silenced the show for the rest of the
                # run (2026-05-31: the HTTP 422 force-override bug; the default
                # non-fatal browser-failure policy never set _stop_event, so
                # nothing else stopped either). Drop this scene's ctx, free the
                # slot, back off one poll interval, and let the planner serve
                # the next scene. If configured fatal, _maybe_stop_on_browser_
                # failures already set _stop_event and this wait returns
                # immediately → clean exit below.
                self._drop_scene_ctx(scene.plan)
                self._slot_empty.set()
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                    )
                except asyncio.TimeoutError:
                    continue
                return
            if not push.pushed:
                self._drop_scene_ctx(scene.plan)
                self._slot_empty.set()
                continue

            self._state.scenes_pushed += 1
            self._last_push_at = self._clock()  # pacing-floor reference point
            # Resolve this scene's OWN episode identity (bound at enqueue).
            # Pop the side-table (the scene is leaving the queue → no id-reuse
            # leak) but keep the ctx OBJECT on the _PushedScene so a verdict
            # arriving after push is still resolvable at completion.
            _cmap = getattr(self, "_scene_episode_ctx", None)
            _ctx = _cmap.pop(id(scene.plan), None) if _cmap is not None else None
            if _ctx is not None:
                _repo_snap, _sub_snap, _verd_snap = _ctx.repo_url, _ctx.submitter, _ctx.verdict
            else:
                _repo_snap = self._episode_repo_url
                _sub_snap = self._episode_submitter
                _verd_snap = self._episode_verdict
            self._in_flight[segment_id] = _PushedScene(
                segment_id=segment_id,
                target_actions=len(scene.plan.cues),
                pushed_at=self._clock(),
                title=scene.plan.title,
                used_fallback=scene.used_fallback,
                fallback_reason=scene.fallback_reason,
                blocks_preplanning=_scene_blocks_preplanning(scene.plan),
                blocks_additional_push=_scene_blocks_additional_push(scene.plan),
                is_round_trip_cutaway=_scene_is_round_trip_cutaway(scene.plan),
                # Store the SPOKEN text (slug-humanized), not raw narration, so
                # pushed-scene metadata matches what HeyGen actually said.
                spoken_text=_compiled_spoken_text(scene.plan, self._episode_known_slugs(scene.plan)),
                estimated_speech_sec=float(getattr(scene.plan, "estimated_speech_sec", 0.0) or 0.0),
                projected_url=_scene_projected_url(scene),
                # Snapshot episode state at push time so a later
                # compile-ahead reset doesn't corrupt the persist
                # trigger when this scene's on-screen cues fire.
                episode_verdict_snapshot=_verd_snap,
                episode_repo_url_snapshot=_repo_snap,
                episode_submitter_snapshot=_sub_snap,
                episode_ctx=_ctx,
                runway_at_push_sec=float(getattr(push, "runway_sec", 0.0) or 0.0),
                cue_ops=tuple(str(getattr(c, "op", "")) for c in scene.plan.cues),
                cue_targets=tuple(str(getattr(c, "target", "") or "") for c in scene.plan.cues),
            )
            # Phase 1 layered memory: refresh the scoreboard NOW, at push
            # time, so the NEXT plan call sees this scene in
            # covered_beats / used_phrases. If we wait until
            # _mark_completed (after browser actions finish), the
            # planner has already started the next scene from stale
            # state. Same logic for _recent_spoken_texts — the anti-
            # repeat validator must see what was just sent to HeyGen.
            self._refresh_show_state_after_push(scene)
            self._resolve_in_flight_once(now=self._clock())
            self._slot_empty.set()  # planner can start the next one if the completion budget allows it
            scene_pushed_payload = {
                "segment_id": segment_id,
                "title": scene.plan.title,
                "estimated_speech_sec": scene.plan.estimated_speech_sec,
                "scenes_pushed": self._state.scenes_pushed,
                # Diff C observability: how long the pusher sat at the
                # runway gate before being allowed to push. >0 means
                # the planner was producing scenes faster than they
                # drain (over-committing); 0 means the gate is firing
                # at the edge of healthy runway (the target state).
                "time_waiting_for_runway_sec": self._state.last_time_waiting_for_runway_sec,
                # Phase 3c: which visible action does this scene
                # primarily perform? Lets the debug surface show "the
                # avatar clicked a visible link" vs "the avatar
                # dismissed an onboarding modal" vs "direct navigate"
                # at a glance.
                "click_vs_navigate_decision": _click_vs_navigate_decision(scene),
            }
            logger.info("autonomous_loop.scene_pushed", extra=scene_pushed_payload)
            self._emit_debug("scene_pushed", scene_pushed_payload)
            scene_url = (scene.request.url or "").strip()
            if scene_url:
                self._recently_visited.append(scene_url)
            if scene.plan.source == "scout_handoff":
                self._skip_next_scout_once = True
            # §7+§8 — fire compile-ahead and trending preflight while audio plays.
            if self._config.episode_mode:
                try:
                    self._maybe_kick_compile_ahead(runway_sec=push.runway_sec)
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.compile_ahead_kick_failed error=%s", str(e)[:160])
                try:
                    self._maybe_kick_trending_preflight()
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.trending_preflight_kick_failed error=%s", str(e)[:160])
                # NOTE: the chat-drop ack is NO LONGER fired here. It's now an
                # LLM call (roasted-aware), and awaiting it on the push path
                # would block the next scene's push by ~1-2s. It runs on the
                # async reactor tick instead (see _chat_reactor_worker), which
                # is independent of pushing.

    async def _push_committed_segment(self, segment_id: str) -> PushResult | None:
        """Push the committed segment, retrying benign runway races.

        `/producer/push_segment` has its own final runway gate. If runway
        rises between our status poll and the POST, the correct behavior is
        to wait and retry the same committed segment. Recording that as a
        failed browser scene leaves stale speech in the committed queue and
        can mismatch the next plan with the previous text.

        Force-push escape: when `_force_next_push` is set (the loop's
        gate just timed out — HeyGen runway estimate likely diverged
        from reality), the first push attempt is forced through the
        runtime's runway check AND HeyGen's server-side check by
        passing a very high max_runway_sec. Cleared after the attempt
        regardless of outcome.
        """
        force_this_push = getattr(self, "_force_next_push", False)
        if force_this_push:
            self._force_next_push = False
        while not self._stop_event.is_set():
            try:
                push = await self._runtime.push_next_if_needed(force=force_this_push)
                # Only the FIRST attempt in this loop is force-pushed.
                # If that one fails (HeyGen really is unreachable etc.),
                # subsequent retries go through normal gating.
                force_this_push = False
            except Exception as e:  # noqa: BLE001 - push errors must not crash the loop
                # Surface in showrunner.log, not just the SQLite event log
                # (the HTTP 422 force-override bug was invisible in the live
                # log — only `segment_abandoned` in state/event_log.sqlite).
                logger.warning(
                    "autonomous_loop.push_exception segment_id=%s error=%s",
                    segment_id, f"{type(e).__name__}: {e}"[:300],
                )
                self._emit_debug(
                    "push_exception",
                    {"segment_id": segment_id, "error": f"{type(e).__name__}: {e}"[:300]},
                )
                # Roll the abandoned segment out of the CommitQueue by id — same
                # as the non-deferral rejection path below. Without this the
                # segment stays at the queue head and the next push keeps
                # retrying it (or it eventually trips the committed-queue hard
                # cap): a queue leak (2026-05-31). The push EXCEPTION means this
                # segment will not push, so discard it.
                try:
                    self._runtime.discard_committed(segment_id)
                except Exception as de:  # noqa: BLE001 - rollback must not crash the loop
                    logger.warning(
                        "autonomous_loop.discard_committed_failed segment_id=%s error=%s",
                        segment_id, str(de)[:120],
                    )
                self._record_browser_failure(segment_id, f"push raised {type(e).__name__}: {e}")
                self._maybe_stop_on_browser_failures()
                return None

            if push.pushed:
                self._player_clock_block_since = None
                return push

            logger.info(
                "autonomous_loop.push_rejected",
                extra={
                    "segment_id": segment_id,
                    "reason": push.reason,
                    "runway_sec": push.runway_sec,
                },
            )
            # Escalate a SUSTAINED player-clock block from silent INFO retries to
            # a loud, actionable WARNING (2026-06-01). When NO avatar wrapper is
            # open as a primary clock player, M1 rejects EVERY push with
            # "player clock not ready" (player_clock_ready=False, anchor missing)
            # and the show never gets off the ground — verified: a whole run of
            # 126 silent push_rejected lines, 0 scenes. Name the cause so the
            # next run doesn't waste a soak guessing.
            self._note_player_clock_rejection(push.reason)
            if _is_transient_push_deferral(push.reason):
                # Transient (runway-high, player clock / session not ready):
                # wait one poll interval and RETRY the SAME committed segment.
                # Do NOT record a browser failure or release the slot — that
                # is what produced the standby storm.
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._config.push_poll_interval_sec)
                    return None
                except asyncio.TimeoutError:
                    continue

            # Genuine non-deferral rejection: this segment will never push.
            # Roll it back out of the CommitQueue by id so it can't leak and
            # fill the committed-queue hard cap forever (Fix 4).
            try:
                self._runtime.discard_committed(segment_id)
            except Exception as e:  # noqa: BLE001 - rollback must not crash the loop
                logger.warning(
                    "autonomous_loop.discard_committed_failed segment_id=%s error=%s",
                    segment_id, str(e)[:120],
                )
            self._record_browser_failure(segment_id, f"push not accepted: {push.reason}")
            self._maybe_stop_on_browser_failures()
            return push
        return None

    def _note_player_clock_rejection(self, reason: str | None) -> None:
        """Escalate a sustained 'player clock not ready' push block to a loud,
        actionable WARNING. The block is a transient deferral per push (retried
        silently), but if it persists it means M1 has NO clock anchor — nothing
        is POSTing /control/video_started, so 100% of pushes 409 and the show
        can't start. Throttled so the retry loop doesn't spam.

        getattr-with-default for the timestamps: tests build the loop via
        __new__ (no __init__), so these attrs may be absent."""
        is_clock = bool(reason) and "player clock not ready" in (reason or "").lower()
        if not is_clock:
            self._player_clock_block_since = None
            return
        clock = getattr(self, "_clock", None)
        if not callable(clock):
            return  # no clock wired (unit harness) — the per-push INFO line still records it
        now = clock()
        since = getattr(self, "_player_clock_block_since", None)
        if since is None:
            self._player_clock_block_since = now
            since = now
        blocked_for = now - since
        last_warn = getattr(self, "_player_clock_warned_at", 0.0) or 0.0
        # First loud warning after ~20s of continuous block, then every ~30s.
        if blocked_for >= 20.0 and (now - last_warn) >= 30.0:
            self._player_clock_warned_at = now
            logger.warning(
                "autonomous_loop.player_clock_starved blocked_for_sec=%.0f — M1 is rejecting "
                "EVERY push (player_clock_ready=False: no /control/video_started anchor has "
                "registered). Open the avatar wrapper http://127.0.0.1:8765/ as a PRIMARY clock "
                "player (the OBS Browser Source on '/', or a plain browser tab). NOTE: the media "
                "monitor runs with clock=off and the hidden preflight browser never loads the "
                "wrapper — neither anchors, so if they're the only players the clock stays missing.",
                blocked_for,
            )

    async def _watcher_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(self._config.actions_poll_interval_sec)
            except asyncio.CancelledError:
                return
            self._resolve_in_flight_once(now=self._clock())
            if self._stop_event.is_set():
                return
            if (
                self._config.max_scenes is not None
                and self._max_scene_goal_reached()
            ):
                self._raise_stop("max_scenes_reached")
                return

    async def _chat_reactor_worker(self) -> None:
        """Unified chat-reaction loop. 2026-05-29 v2 (was: Plan 10 v1).

        Independent of the planner/pusher/watcher pipeline. On every tick
        the worker:
          1. Flushes the unified chat_event_buffer (URL drops + chatter).
          2. If there are any unconsumed events, ALWAYS calls the LLM
             with a bridge payload: recent chat + last pushed narration +
             next queued narration. The LLM decides per call whether to
             write a reaction or return NONE.
          3. ALWAYS marks events consumed after the call — even on NONE
             — so the same dead batch isn't re-processed.
          4. On a non-empty narration, inserts a no-cue SegmentPlan at
             the FRONT of the episode deque so the very next push is the
             reaction. The avatar speaks it between scenes.

        Skips the LLM call when:
          - chat_event_buffer is None (chat not configured)
          - No unconsumed events on this tick
          - Episode is in transitions (don't disturb browse/pick timing)
          - Loop is shutting down

        Best-effort throughout — any error is logged and the worker
        continues to the next tick. Chat reactions are atmosphere; a
        failure here MUST NOT crash the show.
        """
        from .chat_reactor import author_chat_reaction

        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(self._config.chat_reactor_tick_sec)
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            # Chat-drop ack (2026-06-02): authored here on the fast reactor tick
            # (every chat_reactor_tick_sec), front-spliced as the next thing
            # spoken. It's an LLM call now (roasted-aware — recalls the prior
            # verdict for a re-drop), so it lives on this async loop, NOT the
            # push path. Idempotent per chat id; reads _chat_queue (independent
            # of chat_event_buffer).
            #
            # 2026-06-03 — fire the ack EVEN DURING transitions. The ack is a
            # no-cue narration scene (it can't land a cursor cue on the wrong
            # page), and `_episode_in_transitions` now spans the WHOLE
            # compile-ahead→browser-arrival window (~46-54s under the current
            # deep runway), so the old guard delayed a viewer-drop ack by ~50s
            # (verified 06-03: ingest 16:37:47 → spoken 16:38:21, ~34s). A chat
            # drop SHOULD preempt an in-flight autonomous trending pick anyway,
            # and `_maybe_enqueue_chat_ack`→`_preempt_autonomous_future_scenes`
            # carefully keeps current/in-flight/chat scenes (discards only
            # autonomous-future), so making chat-priority work mid-transition is
            # correct, not a hazard. The ambient REACTOR (below) stays suppressed
            # during transitions — it's less latency-critical and its ordering vs
            # browse/pick is touchier.
            try:
                await self._maybe_enqueue_chat_ack()
            except Exception as e:  # noqa: BLE001
                logger.warning("autonomous_loop.chat_ack_kick_failed error=%s", str(e)[:160])
            if self._chat_event_buffer is None:
                # Chat not configured — sleep through the whole run.
                continue
            if self._episode_in_transitions:
                # Don't fire during browse/pick — transitions are timing-
                # sensitive and adding a reaction in the middle could
                # land cues on the wrong page.
                continue
            if self._episode_client is None:
                continue

            # Per-episode reaction budget (2026-06-01). Reset the count when the
            # episode (repo) changes, so the cap is PER episode, not per run.
            ep_key = self._episode_repo_url or ""
            if ep_key != self._reaction_episode_key:
                self._reaction_episode_key = ep_key
                self._reactions_this_episode = 0
            # Hard cap so the reactor engages a few times but never becomes a
            # reply thread. Over cap → skip (don't flush; the buffer's TTL
            # prunes stale events, and URL drops are handled by chat_requests).
            if self._reactions_this_episode >= self._config.chat_reactor_max_reactions_per_episode:
                continue
            # Cooldown: minimum gap between reactions. Checked BEFORE flush so
            # events wait for the next eligible tick instead of being consumed
            # and dropped. Keeps the debounce batching intact.
            cooldown = self._config.chat_reactor_cooldown_sec
            if (
                cooldown > 0
                and self._last_reaction_at is not None
                and (self._clock() - self._last_reaction_at) < cooldown
            ):
                continue

            try:
                events = self._chat_event_buffer.flush_pending()
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.chat_reactor_peek_failed error=%s",
                    str(e)[:160],
                )
                continue
            if not events:
                # No new chat since last tick — nothing to react to.
                continue

            # Format messages so URL drops are visible to the LLM as
            # structured tags it can spot at a glance without re-parsing.
            recent_events = events[-self._config.chat_reactor_max_messages:]
            accepted_slugs = self._accepted_chat_repo_slugs()
            # De-dupe vs the dedicated drop-ack path (2026-06-03): an ACCEPTED
            # ([QUEUED]) drop is ALREADY spoken by `_maybe_enqueue_chat_ack`, so
            # the reactor must not author a SECOND scene about the same drop.
            # (The 06-03 run aired BOTH chat_react AND chat_ack_pending for
            # heyular/hyperframes, ~8s apart, both naming the user.) Strip
            # accepted-drop rows from the reactor's material; DIRECTED chatter,
            # ambient lines, and not-accepted MENTIONED drops still flow through.
            def _is_accepted_drop(ev: "ChatEvent") -> bool:
                if not getattr(ev, "github_repo", ""):
                    return False
                slug = (
                    _repo_slug_from_url(getattr(ev, "github_url", "") or "")
                    or getattr(ev, "github_repo", "")
                    or ""
                ).lower()
                return bool(slug) and slug in accepted_slugs

            reactor_events = [ev for ev in recent_events if not _is_accepted_drop(ev)]
            if not reactor_events:
                # The only material was an accepted drop the ack path owns — skip
                # the reaction (events are already flushed/consumed; the drop is
                # acknowledged by _maybe_enqueue_chat_ack via _chat_queue).
                logger.info(
                    "autonomous_loop.chat_reaction_skipped_owned_by_ack flushed=%s",
                    len(recent_events),
                )
                continue
            formatted_messages = tuple(
                _format_chat_event_for_reactor(ev, accepted_slugs) for ev in reactor_events
            )
            ids = [ev.id for ev in events]

            try:
                narration = await author_chat_reaction(
                    self._episode_client,
                    messages=formatted_messages,
                    last_spoken_narration=self._last_pushed_narration_for_reactor(),
                    next_queued_narration=self._next_queued_narration_for_reactor(),
                    current_repo_url=self._episode_repo_url,
                    current_repo_about=self._episode_about_for_reactor(),
                    show_memory=self._render_host_memory(),
                    # Same cross-episode + just-said avoid list so reactions
                    # stay fresh and don't develop a tic ("[dry] … Fair.").
                    avoid_phrases=self._reaction_avoid_phrases(),
                )
            except Exception as e:  # noqa: BLE001 — defensive; author already swallows
                logger.warning(
                    "autonomous_loop.chat_reactor_author_failed error=%s",
                    str(e)[:160],
                )
                # Don't consume on transport failure — let the next tick retry.
                continue

            # ALWAYS consume after a successful LLM call (even NONE) so
            # the same batch isn't re-processed every tick.
            try:
                self._chat_event_buffer.mark_consumed(ids)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.chat_reactor_consume_failed error=%s",
                    str(e)[:160],
                )

            if narration is None:
                # LLM chose to skip (NONE / parse failure / empty).
                continue

            if not self._splice_chat_reaction(narration):
                continue
            # Record the reaction: bump the per-episode count, stamp the time
            # for cooldown, and remember the text so the NEXT reaction can't
            # reuse its phrasing (fed back via _reaction_avoid_phrases).
            self._reactions_this_episode += 1
            self._last_reaction_at = self._clock()
            self._recent_reaction_texts.appendleft(narration)
            try:
                self._episode_stream_scene_event.set()
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "autonomous_loop.chat_reaction_inserted events=%s narration_chars=%s",
                len(events), len(narration),
            )
            self._emit_debug(
                "chat_reaction_inserted",
                {
                    "events": len(events),
                    "narration_chars": len(narration),
                    "narration": narration[:200],
                },
            )

    def _episode_about_for_reactor(self) -> str:
        """The current episode's repo 'about' blurb, if available.

        The reactor's LLM uses this to write reactions that reference
        the current repo specifically. Best-effort — returns empty
        string when no scene context is available."""
        return getattr(self, "_episode_about_cache", "") or ""

    def _cross_episode_avoid_phrases(self) -> tuple[str, ...]:
        """The host's cross-episode 'do NOT reuse' list: the static banned
        house-style stock lines + the verdict lines of recent episodes (the
        ShowLedger persists those cross-session, so a signature reaction can't
        recur every repo). Shared by the episode author and the chat reactor
        so neither develops a tic. Best-effort — getattr-defensive for
        __new__-built test loops."""
        recent: tuple[str, ...] = ()
        ledger = getattr(self, "_show_ledger", None)
        if ledger is not None:
            try:
                recent = ledger.recent_verdict_lines()
            except Exception:  # noqa: BLE001
                recent = ()
        return (*BANNED_HOST_PHRASES, *recent)

    def _render_host_memory(self) -> str:
        """ShowLedger.render() + the cross-episode phrase-avoid block. This is
        the `memory` / `show_memory` string fed to BOTH the episode author and
        the chat reactor, so the recently-used / banned phrases reach every
        prompt through the channel that already exists (no new plumbing)."""
        ledger = getattr(self, "_show_ledger", None)
        base = ""
        if ledger is not None:
            try:
                base = ledger.render()
            except Exception:  # noqa: BLE001
                base = ""
        avoid = render_avoid_block(self._cross_episode_avoid_phrases())
        if base and avoid:
            return base + "\n\n" + avoid
        return base or avoid

    def _reaction_avoid_phrases(self) -> tuple[str, ...]:
        """Phrases the chat reactor must not reuse: the cross-episode banned/
        recent set PLUS the reactor's own recent reaction texts (so two
        reactions in a row don't share phrasing — no '[dry] … Fair.' tic)."""
        recent_reactions = tuple(getattr(self, "_recent_reaction_texts", ()))
        return (*self._cross_episode_avoid_phrases(), *recent_reactions)

    def _accepted_chat_repo_slugs(self) -> "frozenset[str]":
        """Lowercased repo slugs ACCEPTED + pending in chat_requests.

        The ONLY repos the reactor may describe as queued — raw chat_events are
        not queue truth (a URL can be cooldown-deduped, duplicate, or dropped
        when the queue is full, and never enter chat_requests). Walks the queue
        head-first via peek_at (queue cap ~20; hard-bounded at 64). Best-effort:
        any error yields an empty set, so the reactor treats every drop as
        merely 'mentioned' — the safe default that never over-promises."""
        queue = getattr(self, "_chat_queue", None)
        if queue is None:
            return frozenset()
        slugs: set[str] = set()
        offset = 0
        while offset < 64:
            try:
                row = queue.peek_at(offset)
            except Exception:  # noqa: BLE001 — queue truth is best-effort
                break
            if row is None:
                break
            slug = (
                _repo_slug_from_url(getattr(row, "github_url", "") or "")
                or getattr(row, "github_repo", "")
                or ""
            ).lower()
            if slug:
                slugs.add(slug)
            offset += 1
        return frozenset(slugs)

    def _last_completed_scene_title_for_reactor(self) -> str:
        """Title of the most-recently-completed scene (e.g. 'install',
        'demo'). Helps the LLM phrase the reaction as flowing back into
        the current beat."""
        return getattr(self, "_last_completed_title", "") or ""

    def _last_completed_scene_excerpt_for_reactor(self) -> str:
        """Spoken text of the most-recently-completed scene (full).
        The reactor truncates internally; we pass the whole thing so
        it can pick whatever excerpt fits."""
        if self._recent_spoken_texts:
            return self._recent_spoken_texts[0]
        return ""

    def _last_pushed_narration_for_reactor(self) -> str:
        """The full narration of the most-recently-completed scene.

        For the v2 reactor's bridge prompt — gives the LLM the exact
        text the avatar just finished saying so the reaction can flow
        out of it naturally. `_recent_spoken_texts` is most-recent-first;
        index 0 is the latest. Empty when the show has only just opened
        (no completed scenes yet)."""
        if self._recent_spoken_texts:
            return self._recent_spoken_texts[0]
        return ""

    def _next_queued_narration_for_reactor(self) -> str:
        """The full narration of the scene that will play right after the
        reaction.

        Reactions are inserted at the LEFT of `_episode_scenes`, so the
        scene currently at `_episode_scenes[0]` is the one the reactor's
        narration must lead INTO. Empty when the deque is empty (next
        scene still being authored / will be reactive)."""
        if not self._episode_scenes:
            return ""
        head = self._episode_scenes[0]
        return getattr(head, "narration", "") or ""

    def _splice_chat_reaction(self, narration: str) -> bool:
        """Place a reactor reply into the episode deque. Returns True if placed.

        Append-to-next-chunk (2026-06-01): prefer PREPENDING the reply onto the
        imminent next content scene — one continuous beat, no extra scene
        boundary — when that scene is a normal episode scene and the combined
        speech still fits the per-segment cap. The reply's own transitional close
        flows into the scene; its cues (substring-anchored) still resolve at the
        shifted offsets, and a leading page-change navigate simply fires after the
        reply (still on the current page). Falls back to a STANDALONE reaction
        scene at the front of the deque when nothing suitable is imminent (empty
        deque, a transition/standby scene next, or the combined would blow the
        cap — never silently drop the reply or trim it away)."""
        from .segment_plan import compile_segment, MAX_SEGMENT_SPEECH_SEC

        react = (narration or "").strip()
        if not react:
            return False
        front = self._episode_scenes[0] if self._episode_scenes else None
        if (
            front is not None
            and getattr(front, "source", "") == "episode"
            and estimate_speech_seconds(f"{react} {front.narration}".strip()) <= MAX_SEGMENT_SPEECH_SEC
        ):
            combined = SegmentPlan(
                title=front.title,
                narration=f"{react} {front.narration}".strip(),
                cues=front.cues,
                source=front.source,
            )
            try:
                compile_segment(combined)
            except Exception as e:  # noqa: BLE001 — fall through to standalone
                logger.warning(
                    "autonomous_loop.chat_reaction_append_failed error=%s", str(e)[:120],
                )
            else:
                self._episode_scenes[0] = combined
                logger.info(
                    "autonomous_loop.chat_reaction_appended_to_scene title=%s react_chars=%s",
                    front.title, len(react),
                )
                return True
        scene = self._build_chat_reaction_scene(react)
        if scene is None:
            return False
        self._episode_scenes.appendleft(scene)
        logger.info("autonomous_loop.chat_reaction_standalone react_chars=%s", len(react))
        return True

    def _build_chat_reaction_scene(self, narration: str) -> SegmentPlan | None:
        """Wrap a reactor-authored narration into a SegmentPlan with NO
        browser cues. Returns None if the narration fails to compile
        (e.g., empty, contains banned control markers, or exceeds the
        speech cap)."""
        from .segment_plan import compile_segment

        plan = SegmentPlan(
            title="chat_react",
            narration=narration.strip(),
            cues=(),
            source="chat_react",
        )
        try:
            compile_segment(plan)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "autonomous_loop.chat_reaction_build_failed error=%s narration=%r",
                str(e)[:120], narration[:160],
            )
            return None
        return plan

    def _verdict_audio_complete(self, pushed: "_PushedScene", now: float) -> bool:
        """True once the verdict scene's AUDIO should be fully spoken — the cheap
        showrunner-only proxy for "the host just said the score" (the score is
        the last sentence). audio_end = audio_start + spoken_duration, where
        audio_start is when speech reached the scene (first cue observed) and
        spoken_duration is the scene's estimate. Falls back to the spoken-text
        estimate when the pushed duration is missing, and to push-time + runway
        when no cue has been observed (a cue-less verdict), so it always
        eventually fires — the wall clock guarantees it."""
        dur = float(getattr(pushed, "estimated_speech_sec", 0.0) or 0.0)
        if dur <= 0.0:
            dur = estimate_speech_seconds(getattr(pushed, "spoken_text", "") or "")
        start = pushed.first_observed_at
        if start is None:
            start = pushed.pushed_at + float(getattr(pushed, "runway_at_push_sec", 0.0) or 0.0)
        return now >= start + dur

    def _resolve_in_flight_once(self, *, now: float) -> None:
        for seg_id, pushed in list(self._in_flight.items()):  # noqa: PLR1702
            self._resolve_one_in_flight(seg_id, pushed, now=now)
        # Playback-truth sync (2026-06-01): after any push/completion changed
        # the in-flight set, re-evaluate which repo is currently SPOKEN (the
        # oldest in-flight) and fire the chat-nav / flip now-roasting for it.
        # Called here because this method runs both right after a push and on
        # every watcher tick (after completions) — the one place that sees the
        # in-flight set settle.
        self._sync_playback_current()

    def _resolve_one_in_flight(self, seg_id, pushed, *, now: float) -> None:
        """Resolve ONE in-flight scene (abandonment / completion / timeout).
        Extracted from the resolve loop (2026-06-01) so the pass can run
        `_sync_playback_current` after. A `return` here means 'done with this
        seg_id' (it was `continue` when this was an inline for-loop body)."""
        speech_abandonment = _speech_tracking_abandonment(self._event_log, segment_id=seg_id)
        if speech_abandonment is not None:
            reason = str(speech_abandonment.get("reason") or "unknown")
            swap_reason = str(speech_abandonment.get("swap_reason") or reason)
            self._record_browser_failure(
                seg_id,
                f"speech tracking abandoned after {swap_reason}",
            )
            self._in_flight.pop(seg_id, None)
            self._maybe_stop_on_browser_failures()
            return
        observed = _count_browser_actions(self._event_log, segment_id=seg_id)
        if observed >= 1 and pushed.first_observed_at is None:
            # First proof that speech reached this segment (a cue fired).
            # The action window starts NOW, not at push — runway delay no
            # longer counts against the segment.
            pushed.first_observed_at = now
        if pushed.target_actions == 0 or observed >= pushed.target_actions:
            # VERDICT scoreboard timing (2026-05-31): the leaderboard persist
            # happens in `_mark_completed`. Completing on cue-observation
            # fires ~2s BEFORE the host speaks the score (last run: persisted
            # at player ~226s, "63" spoken ~228.5s) — the last cue's anchor
            # is mid-narration, but the score is the LAST sentence. Hold the
            # verdict scene's completion until its AUDIO is done (the cheap
            # showrunner-only signal: first_observed_at + estimated_speech_sec)
            # so the row appears just AFTER the number, never before. (A true
            # char-offset SEG_END marker is post-launch.)
            if (pushed.title or "").lower() == "verdict" and not self._verdict_audio_complete(
                pushed, now
            ):
                return
            # A scene whose page-changing cue fired but landed on a URL
            # other than its projection completes "successfully" by
            # action count. That is NOT a benign "wherever it ended up"
            # — for a repo request, a wrong landing is a real
            # correctness failure. Alarm on it before marking complete
            # so it never passes silently.
            self._emit_page_change_mismatch_if_any(pushed)
            self._mark_completed(pushed)
            self._in_flight.pop(seg_id, None)
            return

        # Lifecycle-based abandonment. Two regimes:
        #  • observed >= 1 → speech is live; measure from first_observed_at.
        #  • observed == 0 → segment may still be queued behind HeyGen
        #    runway; only abandon after it should have fully drained
        #    (runway_at_push + a full action window of grace).
        if observed >= 1:
            started = pushed.first_observed_at or now
            elapsed = now - started
            timed_out = elapsed > self._config.actions_wait_timeout_sec
            clock = f"{elapsed:.1f}s since first cue"
        else:
            ceiling = pushed.runway_at_push_sec + self._config.actions_wait_timeout_sec
            elapsed = now - pushed.pushed_at
            timed_out = elapsed > ceiling
            clock = (
                f"{elapsed:.1f}s since push, no cue yet "
                f"(runway_at_push={pushed.runway_at_push_sec:.0f}s, ceiling={ceiling:.0f}s)"
            )
        if not timed_out:
            return

        self._in_flight.pop(seg_id, None)
        self._log_browser_failure_context(pushed, observed=observed, clock=clock)
        if observed >= 1:
            # PARTIAL progress: some cues landed, the avatar spoke the
            # scene — the remaining cues just didn't fire in time. That
            # is a degraded scene, NOT a failure that should accumulate
            # toward an alarm. Reset the streak and continue.
            self._state.consecutive_browser_failures = 0
            self._event_log.append(
                StreamEvent(
                    type=EventType.SEGMENT_ABANDONED,
                    segment_id=seg_id,
                    payload={
                        "source": "autonomous_loop",
                        "kind": "browser_scene_degraded",
                        "observed": observed,
                        "target_actions": pushed.target_actions,
                    },
                )
            )
            logger.warning(
                "autonomous_loop.browser_scene_degraded segment_id=%s observed=%s/%s",
                seg_id, observed, pushed.target_actions,
            )
        else:
            # Zero cues after the segment should have fully drained: a
            # real visual failure. Record + alert, but (by default) do
            # NOT take the show down — the avatar keeps talking.
            self._record_browser_failure(
                seg_id,
                f"{observed}/{pushed.target_actions} browser actions ({clock})",
            )
            self._maybe_stop_on_browser_failures()

    def _maybe_stop_on_browser_failures(self) -> None:
        """Stop the show on a browser-failure alarm ONLY when explicitly
        configured to (legacy/tests). Default for the 6-day unattended run
        is non-fatal: `_record_browser_failure` still alerts + logs for
        visibility, but a string of rough repos must never take the stream
        down. Audio/avatar uptime wins."""
        if not getattr(self._config, "browser_failures_fatal", False):
            return
        if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
            self._raise_stop("browser_failure_alarm")

    def _log_browser_failure_context(self, pushed: _PushedScene, *, observed: int, clock: str) -> None:
        """Emit a single rich diagnostic line for a timed-out scene: which
        cues were expected, which fired, which did not, and why (the clock
        regime). Best-effort — never raises."""
        try:
            fired = _observed_cue_details(self._event_log, segment_id=pushed.segment_id)
            fired_targets = {str(f.get("target") or "") for f in fired}
            expected = [
                {"op": op, "target": tgt}
                for op, tgt in zip(pushed.cue_ops, pushed.cue_targets)
            ]
            missing = [
                e for e in expected
                if e["target"] and e["target"] not in fired_targets
            ]
            logger.warning(
                "autonomous_loop.browser_failure_context segment_id=%s title=%r "
                "expected=%s observed=%s missing=%s reason=%s expected_cues=%s fired_cues=%s",
                pushed.segment_id, pushed.title, pushed.target_actions, observed,
                len(missing), clock, expected, fired,
            )
        except Exception as e:  # noqa: BLE001 - diagnostics must not crash
            logger.warning(
                "autonomous_loop.browser_failure_context_log_failed segment_id=%s err=%s",
                pushed.segment_id, str(e)[:120],
            )

    def _emit_page_change_mismatch_if_any(self, pushed: _PushedScene) -> None:
        """Alarm when a scene's page-changing cue fired but the visible
        browser landed somewhere other than the scene's projected URL.

        This is the "wrong landing" correctness failure: a click can fire
        successfully yet follow the wrong link, or a navigate can redirect.
        Lifecycle release lets the planner re-observe the actual page, but
        for a repo request that wrong landing must be SURFACED, not treated
        as a normal completion. Emits once, at scene resolution.

        Silent (no alarm) when:
          - the scene carries no page-changing cue (nothing to land), or
          - the page-changing cue never fired (a different failure mode —
            handled as abandonment / action-count timeout), or
          - the projection is unknowable (no navigate/new_tab target and no
            request.url to verify against), or
          - the visible URL matches the projection (landed correctly).
        """
        if not pushed.blocks_additional_push:
            return
        if not pushed.projected_url:
            return
        cue = _fired_page_changing_cue(self._event_log, segment_id=pushed.segment_id)
        if cue is None:
            return
        visible_url = self._safe_visible_url()
        if _normalize_url_for_match(visible_url) == _normalize_url_for_match(pushed.projected_url):
            return
        payload = {
            "segment_id": pushed.segment_id,
            "cue": cue,
            "projected_url": pushed.projected_url,
            "visible_url": visible_url,
        }
        logger.warning("autonomous_loop.page_change_mismatch", extra=payload)
        self._emit_debug("page_change_mismatch", payload)

    # When the buffer has more messages than this, summarize them down
    # to ONE paragraph via Haiku rather than paste the whole list into
    # the next episode's author payload. Below the threshold, the raw
    # messages flow through unchanged so the author sees actual phrases
    # it can use as material. Tuned for typical Twitch chat: 30 messages
    # over a 2-minute episode window is "active but not raid"; anything
    # above is "going crazy" and warrants compression.
    _CHAT_MESSAGES_SUMMARIZE_THRESHOLD = 30
    # Cap the raw-message path at this size when count is below the
    # summarize threshold (i.e. between 2 and 30 messages). We keep the
    # MOST RECENT N — newer messages are better signal for current mood.
    _CHAT_MESSAGES_RAW_CAP = 15

    async def _flush_chat_vibe(self) -> tuple[str, ...] | None:
        """Flush the chat-vibe buffer and return recent messages for the
        next episode author's payload.

        Two paths, picked by message count:
          - **Low/medium volume** (2-30 messages): return the last
            `_CHAT_MESSAGES_RAW_CAP` raw message texts as a tuple. The
            author sees the actual phrases viewers used and may reuse
            one as material if it lands. Cheap — no extra LLM call.
          - **High volume** (>30 messages, e.g. a viewer raid): call the
            summarizer (Haiku) to compress into one paragraph, return
            it as a tuple of size 1. Keeps the author payload bounded
            even when chat is spamming.

        Returns None when:
          - Chat-vibe is not configured (no buffer)
          - Buffer has <2 messages (no signal worth surfacing)
          - High-volume path returned None (summarizer call failed or
            returned 'NONE')

        Two-phase: read + prune stale → (raw or summarize) → mark consumed.
        Mark-consumed ALWAYS fires once we've read the rows, even if the
        summarizer fails — otherwise the same dead-signal batch would be
        re-processed every flush.

        Never raises. Failed flush ⇒ no chat context for the next episode;
        the show continues normally.
        """
        if self._chat_vibe_buffer is None:
            return None
        try:
            messages = self._chat_vibe_buffer.flush_pending()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "autonomous_loop.chat_vibe_read_failed error=%s", str(e)[:120],
            )
            return None
        if len(messages) < 2:
            # Not enough signal — skip cleanly.
            return None

        # Mark consumed regardless of which path we take below. Doing
        # this BEFORE the (potentially LLM-call-blocking) summary branch
        # also means a slow/failed Haiku call doesn't leave rows pending
        # for the next flush to re-process.
        try:
            self._chat_vibe_buffer.mark_consumed([m.id for m in messages])
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "autonomous_loop.chat_vibe_mark_consumed_failed error=%s",
                str(e)[:120],
            )

        texts = [m.text for m in messages]
        count = len(texts)

        # Low/medium volume: paste raw, capped to the most recent N.
        if count <= self._CHAT_MESSAGES_SUMMARIZE_THRESHOLD:
            recent = tuple(texts[-self._CHAT_MESSAGES_RAW_CAP:])
            logger.info(
                "autonomous_loop.chat_vibe_flushed mode=raw count=%s passed_through=%s",
                count, len(recent),
            )
            self._emit_debug(
                "chat_vibe_flushed",
                {"mode": "raw", "count": count, "passed_through": len(recent),
                 "sample": list(recent[:3])},
            )
            return recent

        # High volume: summarize. Requires the episode_client (Haiku-ish);
        # if it's not wired, fall back to raw-cap path so we don't lose
        # the messages entirely.
        if self._episode_client is None:
            recent = tuple(texts[-self._CHAT_MESSAGES_RAW_CAP:])
            logger.info(
                "autonomous_loop.chat_vibe_flushed mode=raw_no_client count=%s passed_through=%s",
                count, len(recent),
            )
            return recent
        try:
            summary = await summarize_chat_messages(self._episode_client, texts)
        except Exception as e:  # noqa: BLE001 — defense in depth
            logger.warning(
                "autonomous_loop.chat_vibe_summary_failed error=%s msgs=%s",
                str(e)[:120], count,
            )
            return None
        if summary is None:
            return None
        logger.info(
            "autonomous_loop.chat_vibe_flushed mode=summary count=%s summary_chars=%s",
            count, len(summary),
        )
        self._emit_debug(
            "chat_vibe_flushed",
            {"mode": "summary", "count": count, "summary": summary[:200]},
        )
        # Wrap in a single-element tuple so downstream code sees the
        # same shape (tuple[str, ...]) regardless of which path fired.
        return (summary,)

    async def _maybe_dequeue_chat_request(self) -> ScenePlannerResult | None:
        """Peek the chat queue. If a request is pending:

          1. Dispatch shadow-preflight to the chat URL (parallel work
             that prepares the NEXT iteration's planner snapshot).
          2. Build an ack ScenePlannerResult — narration = pre-baked
             ack_text, cue = navigate to the chat URL anchored to the
             final word so navigation fires right as the avatar
             finishes speaking.
          3. Mark the queue row 'fired'.

        Returns None if no chat queue is configured or no requests are
        pending. Never raises — chat is optional; SQLite errors are
        logged and treated as 'no request' so the autonomous show
        continues uninterrupted.
        """
        if self._chat_queue is None:
            return None
        try:
            head = self._chat_queue.peek_head()
        except Exception as e:  # noqa: BLE001 - chat failures must not kill the show
            logger.warning("autonomous_loop.chat_peek_failed error=%s", str(e)[:160])
            return None
        if head is None:
            return None
        # 1 + 2 in PARALLEL: shadow-preflight (prepares the next
        # iteration's planner snapshot) AND fire-time context-aware ack
        # generation. The ack call uses recent_spoken_texts (what the
        # avatar JUST said) so the ack bridges from the current moment
        # into the viewer's repo instead of landing as a cold
        # interjection. Both take ~1-3s; running them concurrently keeps
        # the chat-request hot path tight. The pre-baked ingester ack
        # (head.ack_text) is the fallback if generation fails or times
        # out. Bad-URL acks (template_bad_url) are NOT regenerated —
        # the apology is already correct and there's nothing to bridge
        # into (the repo is dead).
        is_bad_url = head.ack_source == "template_bad_url"

        async def _do_preflight() -> None:
            # Bad URLs don't get navigated to — skip the preflight.
            if self._preflight_executor is None or is_bad_url:
                return
            try:
                ok = await self._preflight_target(
                    target_url=head.github_url, topic=head.github_repo,
                )
                if not ok:
                    logger.info(
                        "autonomous_loop.chat_preflight_skipped url=%s",
                        head.github_url,
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.chat_preflight_failed url=%s error=%s",
                    head.github_url, str(e)[:160],
                )

        async def _gen_ack() -> str:
            gen_fn = getattr(self._planner, "generate_chat_ack", None)
            if gen_fn is None or is_bad_url:
                return head.ack_text  # fallback: pre-baked ack
            try:
                text = await gen_fn(
                    twitch_user=head.twitch_user,
                    github_repo=head.github_repo,
                    recent_spoken_texts=tuple(self._recent_spoken_texts),
                )
                if text and text.strip():
                    return text.strip()
            except Exception as e:  # noqa: BLE001 - fall back to pre-baked
                logger.info(
                    "autonomous_loop.chat_ack_gen_failed repo=%s error=%s — using pre-baked",
                    head.github_repo, str(e)[:120],
                )
            return head.ack_text

        _preflight_result, ack_text = await asyncio.gather(
            _do_preflight(), _gen_ack(),
        )
        ack_source_used = (
            head.ack_source if ack_text == head.ack_text else "llm_firetime"
        )
        # 3. Build the ack scene with the (possibly regenerated) ack.
        scene = self._build_chat_ack_scene(
            head, ack_text=ack_text, ack_source=ack_source_used, is_bad_url=is_bad_url,
        )
        # 3. Mark fired (idempotent — second call is a no-op).
        try:
            self._chat_queue.mark_fired(head.id)
        except Exception as e:  # noqa: BLE001
            # Failed to mark fired but already built the scene → log and
            # let the scene fire anyway. The row stays pending; the
            # next iteration will see it again and re-fire. Not ideal
            # but better than silently dropping a chat ack.
            logger.error(
                "autonomous_loop.chat_mark_fired_failed id=%s error=%s",
                head.id, str(e)[:160],
            )
        logger.info(
            "autonomous_loop.chat_request_dequeued id=%s user=%s repo=%s source=%s",
            head.id, head.twitch_user, head.github_repo, head.ack_source,
        )
        return scene

    def _build_chat_ack_scene(
        self,
        req: ChatRequest,
        *,
        ack_text: str | None = None,
        ack_source: str | None = None,
        is_bad_url: bool = False,
    ) -> ScenePlannerResult:
        """Construct a ScenePlannerResult for a chat-ack micro-segment.

        `ack_text` overrides the queue row's pre-baked text (used when
        the showrunner regenerated a context-aware ack at fire time);
        falls back to `req.ack_text`. `ack_source` is recorded as the
        scene's source_label so the trace shows llm_firetime / template
        / template_bad_url.

        For a GOOD url: the scene gets a `navigate` cue anchored near the
        END of the narration so the page transition lands as the avatar
        finishes speaking. For a BAD url (`is_bad_url`): NO navigate cue
        — the avatar speaks the apology and the show continues from where
        it was. A `wander` cue keeps the screen alive during the apology
        so it isn't a dead frame."""
        narration = (ack_text or req.ack_text or "").strip()
        if not narration:
            narration = f"{req.twitch_user} dropped {req.github_repo} in chat. Let's see what it claims."
        source_label = ack_source or req.ack_source

        if is_bad_url:
            # No navigation — the repo is dead. Keep the screen alive
            # with a low-key wander while the apology plays, then the
            # autonomous planner resumes from the current page.
            # Early anchor mirrors the good-URL path: wander fires within
            # the first second of apology playback so the screen never
            # sits dead while the avatar speaks.
            cues: tuple[SegmentCue, ...] = (
                SegmentCue(
                    anchor=_find_early_anchor(narration),
                    cue=BrowserCue(op="wander", lead_ms=0),
                ),
            )
        else:
            # 2026-06-01: DIRECT navigate (was `google_visit`). The viewer
            # dropped a known, HEAD-validated repo URL, so we go straight there
            # — no Google search. The google_visit path tripped google.com/sorry
            # captchas on chat repos and poisoned the visible page. Anchored
            # EARLY so the navigation lands within the first second of the ack
            # playback rather than waiting on the full queued runway. (The
            # primary chat path now fires the navigate from
            # _sync_playback_current when the repo's audio starts; this legacy
            # ack-scene builder keeps a direct navigate for any path using it.)
            cues = (
                SegmentCue(
                    anchor=_find_early_anchor(narration),
                    cue=BrowserCue(op="navigate", target=req.github_url, lead_ms=0),
                ),
            )
        plan = SegmentPlan(
            title=f"Chat: {req.twitch_user} → {req.github_repo}",
            narration=narration,
            cues=cues,
            source="chat_ack",
        )
        request = BrowserSceneRequest(
            url=req.github_url,
            topic=req.github_repo,
            fallback_url=req.github_url,
            source_label=source_label,
        )
        return ScenePlannerResult(
            request=request,
            plan=plan,
            raw_response="",
            used_fallback=False,
            scene_attempt_count=1,
        )

    def _reactive_chat_enabled(self) -> bool:
        """Reactive per-scene chat preemption runs only OUTSIDE episode mode.

        In episode mode, chat is owned by `_select_next_episode_source` (so a
        chat repo becomes a full episode rather than a one-scene ack between
        reactive scenes). Returning False here gates the planner-worker's
        `_maybe_dequeue_chat_request` call so we never double-handle a row."""
        return not self._config.episode_mode

    def _select_next_episode_source(self) -> "_EpisodeSource | None":
        """Phase A: walk chat queue identifying duplicates (no state mutation).
        Phase B: assemble final source, prepending a CALLBACK scene if any
        duplicates were collapsed.

        Priority:
          1. chat fresh row → GOOGLE_ACK
          2. chat bad_url → DIRECT_ACK with bad_url=True
          3. seed bootstrap → DIRECT_ACK with seed URL
          4. autonomous trending → TRENDING_BROWSE
          5. None → reactive fallback

        `mark_skipped(reason="callback")` is NOT fired here — the compile
        step fires it after the transition_scenes successfully queue. That
        way a failed compile leaves rows pending for the next iteration."""
        from .episode_transitions import TransitionContext, _template_scene

        # ── Phase A: chat walk ───────────────────────────────────────────
        primary: "_EpisodeSource | None" = None
        collapsed_ids: list[int] = []
        collapsed_submitters: list[str] = []
        collapsed_slugs: list[str] = []  # repo slugs of collapsed callbacks (Fix 3)
        ledger_slugs = self._show_ledger.recent_slugs() if self._show_ledger else frozenset()
        # Chat-duplicate detection (callback collapse) keys off the DURABLE
        # all-roasted set — not just the capped recent ledger — so a repo
        # roasted hours/days ago (or before a restart) still collapses to a
        # callback instead of being re-roasted. Lowercased on both sides
        # (GitHub routing is case-insensitive).
        durable_roasted = self._durable_roasted_slugs()

        if self._chat_queue is not None:
            offset = 0
            while True:
                try:
                    head = self._chat_queue.peek_at(offset)
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "autonomous_loop.episode_chat_peek_failed offset=%s error=%s",
                        offset, str(e)[:160],
                    )
                    head = None
                if head is None:
                    break

                if head.ack_source == "template_bad_url":
                    ack = self._build_chat_ack_scene(head, is_bad_url=True)
                    primary = _EpisodeSource(
                        transition=TransitionKind.DIRECT_ACK,
                        url="",
                        submitter=head.twitch_user,
                        chat_request_id=head.id,
                        nav_scene=ack,
                        bad_url=True,
                    )
                    break

                slug = _repo_slug_from_url(head.github_url)
                # Chat drops re-roast by default (2026-06-02): a repo someone
                # asked for in chat gets a full review again even if it's in the
                # roasted set — only collapse into a "you already submitted this"
                # callback when chat_allow_repeat is explicitly OFF. (Autonomous
                # trending/slop dedup is separate and still avoids repeats.)
                # RE-DROP FORK (the gate the two "stands"/"don't stands" prompts
                # branch on): allow_repeat True (DEFAULT) → fall through and
                # RE-ROAST the re-drop (GOOGLE_ACK + chat_reactor._DROP_ACK_ROASTED,
                # "running it back"). allow_repeat False (opt-in) → collapse into a
                # CALLBACK decline (episode_transitions CALLBACK, "score stands").
                # `not _allow_repeat` is what makes these mutually exclusive.
                _allow_repeat = getattr(self._config, "chat_allow_repeat", True)
                if (
                    self._callback_enabled
                    and not _allow_repeat
                    and slug.lower() in durable_roasted
                ):
                    collapsed_ids.append(head.id)
                    collapsed_submitters.append(head.twitch_user)
                    collapsed_slugs.append(slug)
                    offset += 1
                    continue

                # C1 re-serve cap (2026-06-04): a chat row stays 'pending' until
                # a compile SUCCEEDS (mark_fired). A repeatedly-failing compile
                # (e.g. browser/cue desync) would re-select the SAME repo every
                # cycle forever — verified soak: hyperframes opened 24x, ~22 in a
                # single hour. Count selections (== compile attempts, since
                # success removes the row); after a few, give up on the row so
                # the show moves on to trending instead of looping. The counter
                # is cleared on success at the mark_fired site. Cap is generous
                # enough to survive a transient failure or two.
                _attempts = getattr(self, "_chat_compile_attempts", None)
                if _attempts is None:
                    _attempts = self._chat_compile_attempts = {}
                _attempts[head.id] = _attempts.get(head.id, 0) + 1
                if _attempts[head.id] > 3:
                    logger.warning(
                        "autonomous_loop.chat_request_max_attempts id=%s slug=%s attempts=%s",
                        head.id, slug, _attempts[head.id],
                    )
                    try:
                        self._chat_queue.mark_skipped(head.id, "max_compile_attempts")
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            "autonomous_loop.chat_max_attempts_skip_failed id=%s error=%s",
                            head.id, str(e)[:120],
                        )
                    _attempts.pop(head.id, None)
                    # Give up on this row; leave primary=None so Phase B falls
                    # through to seed/trending this cycle. The skipped row is no
                    # longer 'pending', so it won't be re-served next cycle.
                    break

                # Fresh row → GOOGLE_ACK is the default chat transition.
                # 2026-05-29: no template `nav_scene` anymore. The episode
                # author's first scene names the submitter naturally (via the
                # `submitter` payload field) and `_compile_next_episode_streaming`
                # fires the navigate on the visible browser immediately, before
                # the avatar even starts speaking. No template ack scene to
                # synchronize with.
                primary = _EpisodeSource(
                    transition=TransitionKind.GOOGLE_ACK,
                    url=head.github_url,
                    submitter=head.twitch_user,
                    chat_request_id=head.id,
                    nav_scene=None,
                )
                break

        # ── Phase B: assemble ────────────────────────────────────────────
        if primary is None:
            seed_url = getattr(self._config, "episode_seed_url", "") if not self._episode_seeded else ""
            seed_slug = _repo_slug_from_url(seed_url).lower() if seed_url else ""
            if seed_url and seed_slug and seed_slug in self._durable_roasted_slugs():
                # Skip the bootstrap seed BEFORE any LLM/capture work if it's
                # already been roasted (prior run or earlier this run). Mark
                # seeded so we don't re-check it every tick, and fall through
                # to the trending ladder.
                self._episode_seeded = True
                logger.info(
                    "autonomous_loop.episode_seed_skipped_already_roasted slug=%s", seed_slug,
                )
                seed_url = ""
            if seed_url:
                self._episode_seeded = True
                primary = _EpisodeSource(
                    transition=TransitionKind.DIRECT_ACK,
                    url=seed_url,
                    submitter=None,
                    chat_request_id=None,
                    nav_scene=None,
                )
            elif self._autonomous_trending_on_empty:
                primary = _EpisodeSource(
                    transition=TransitionKind.TRENDING_BROWSE,
                    url="",  # filled after produce_trending_pick
                    submitter=None,
                    chat_request_id=None,
                    nav_scene=None,
                )
            else:
                if collapsed_ids:
                    logger.info(
                        "autonomous_loop.callback_collapsed_no_primary count=%s ids=%s",
                        len(collapsed_ids), collapsed_ids,
                    )
                return None

        if collapsed_ids and primary is not None:
            # Build ONE deterministic CALLBACK scene naming up to 3 submitters.
            # Template-only at the selector layer keeps this sync; the compile
            # step can elect to upgrade to an LLM-authored callback later.
            #
            # Fix 3 (2026-05-31): recall the ACTUAL prior verdict for the
            # collapsed repo from the DURABLE store (VerdictStore.latest_summary)
            # — the recent-ledger scan missed repos roasted long ago / before a
            # restart, leaving a generic, score-less callback. Fall back to the
            # ledger scan when no store / no row.
            prior_summary = None
            store = getattr(self, "_verdict_store", None)
            # Per-repo recall (2026-06-01): look up EACH collapsed re-drop's prior
            # verdict so the callback names them all ("Streamrank, a 32, and
            # hyperframes, a 41 — they stand"), not just the first. Falls back to
            # the ledger when the durable store has no row.
            collapsed_recall: list[tuple[str, int, str]] = []
            for slug in collapsed_slugs[:3]:
                summ = None
                if store is not None:
                    try:
                        summ = store.latest_summary(slug)
                    except Exception as e:  # noqa: BLE001 - persistence must not break selection
                        logger.warning("autonomous_loop.callback_latest_summary_failed error=%s", str(e)[:160])
                if summ is None and self._show_ledger:
                    summ = next((s for s in self._show_ledger.recent()
                                 if s.repo.lower() == slug.lower()), None)
                if summ is not None and getattr(summ, "score", None) is not None:
                    if prior_summary is None:
                        prior_summary = summ   # first found → single-repo fallback
                    collapsed_recall.append(
                        (summ.repo, int(summ.score), getattr(summ, "verdict_line", "") or "")
                    )
            if prior_summary is None and collapsed_submitters and self._show_ledger:
                for s in self._show_ledger.recent():
                    if s.repo in ledger_slugs:
                        prior_summary = s
                        break
            ctx = TransitionContext(
                kind=TransitionKind.CALLBACK,
                submitter=collapsed_submitters[0] if collapsed_submitters else None,
                target_repo_slug=None,
                target_repo_url=None,
                prior_summary=prior_summary,
                collapsed_submitters=tuple(collapsed_submitters[:3]),
                trending_map=None,
                memory=self._show_ledger.render() if self._show_ledger else "",
                collapsed_recall=tuple(collapsed_recall),
            )
            callback_scene = _template_scene(ctx)
            logger.info(
                "autonomous_loop.callback_collapsed count=%s repo_slugs=%s submitters=%s",
                len(collapsed_ids),
                [_repo_slug_from_url(self._chat_queue.peek_at(i).github_url) if self._chat_queue else ""
                 for i in range(len(collapsed_ids))],
                collapsed_submitters[:3],
            )
            primary = _EpisodeSource(
                transition=primary.transition,
                url=primary.url,
                submitter=primary.submitter,
                chat_request_id=primary.chat_request_id,
                nav_scene=primary.nav_scene,
                transition_scenes=(callback_scene,) + primary.transition_scenes,
                prior_summary=prior_summary,
                collapsed_chat_request_ids=tuple(collapsed_ids),
                bad_url=primary.bad_url,
            )

        return primary

    def _mark_collapsed_callbacks_skipped(self, ids: tuple[int, ...]) -> None:
        """mark_skipped(reason='callback') for each row ID. Used by the
        bad_url branch (which returns before the stream starts and so
        can't rely on the finally-block path)."""
        if not ids or self._chat_queue is None:
            return
        for row_id in ids:
            try:
                self._chat_queue.mark_skipped(row_id, "callback")
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.callback_mark_skipped_failed id=%s error=%s",
                    row_id, str(e)[:160],
                )

    def _maybe_kick_compile_ahead(self, *, runway_sec: float) -> None:
        """Fire-and-forget: schedule the next compile AS SOON AS the
        LLM is free.

        2026-05-29 (revised): the gate used to also require
        `runway_sec < 45.0` AND `len(_episode_scenes) <= 2`. That
        delayed the next compile until the current episode's audio was
        mostly drained — verified live 2026-05-29: ruff streaming
        finished at 09:59:17 but the hyperframes compile didn't fire
        until 10:00:45, a 1m 28s gap where the LLM was idle and the
        author was already done with the previous episode. The user
        flagged this as "the planning was a bit late and made a
        stall — must be sent right when LLM got free".

        Gate: `_episode_stream_complete = True` (current LLM stream
        finished) AND the deque backlog is at/under `compile_ahead_backlog_cap`.
          - The runway gate was correctly dropped (irrelevant for
            AUTHORING — we're queueing an LLM call, not pushing; by the
            time the scenes arrive the runway will have drained).
          - The deque-depth gate was WRONGLY dropped on 2026-05-29. The
            "deque just buffers; the pusher's runway gate throttles"
            reasoning conflated PUSH throttling with AUTHORING throttling:
            the pusher gates how fast scenes reach HeyGen, but NOTHING
            gated authoring, so once compile-ahead actually worked (the
            2026-05-31 task-separation fix) it ran away to a 44-scene
            backlog. The cap is back — see compile_ahead_backlog_cap.

        The new compile-ahead behavior: the moment the current
        episode's LLM stream completes, the NEXT episode's LLM call
        starts in the background. By the time the current episode's
        audio finishes playing, the next episode is already authored
        and queued — zero gap.

        Idempotent — `_episode_stream_task is not None and not done()`
        prevents two concurrent compiles. `_episode_stream_complete`
        also flips back to False when the new compile starts, so
        subsequent calls become no-ops until the next compile finishes."""
        if not self._episode_stream_complete:
            return
        if self._episode_producer_stream is None and self._episode_producer is None:
            return
        # Don't double-kick the OUTER compile-ahead task.
        compile_ahead = getattr(self, "_compile_ahead_task", None)
        if compile_ahead is not None and not compile_ahead.done():
            return
        # Don't start a compile while the INNER scene-pump from the current
        # episode is still streaming (it owns `_episode_scenes`).
        if self._episode_stream_task is not None and not self._episode_stream_task.done():
            return
        # Backlog cap: do NOT author ahead while the deque already holds a
        # meaningful backlog. Authoring (~8s/episode) vastly outpaces speaking
        # (~20s/scene), so without this gate compile-ahead runs away and the
        # show falls minutes behind (see compile_ahead_backlog_cap).
        _cfg = getattr(self, "_config", None)
        cap = getattr(_cfg, "compile_ahead_backlog_cap", 2) if _cfg is not None else 2
        if len(self._episode_scenes) > cap:
            logger.info(
                "autonomous_loop.compile_ahead_skipped_backlog deque_remaining=%s cap=%s",
                len(self._episode_scenes), cap,
            )
            return
        logger.info(
            "autonomous_loop.compile_ahead_kicked runway_sec=%.2f deque_remaining=%s",
            runway_sec, len(self._episode_scenes),
        )
        # Assign to the OUTER field — NOT `_episode_stream_task` — so the
        # method's own top-guard (which checks `_episode_stream_task`) doesn't
        # see this task and bail. The method assigns the INNER pump to
        # `_episode_stream_task` itself once it starts streaming scenes.
        self._compile_ahead_task = asyncio.create_task(self._compile_next_episode_streaming())

    def _maybe_kick_trending_preflight(self) -> None:
        """Fire the hidden-executor trending capture *eagerly* if conditions hold.

        Fires when ALL true:
          - _autonomous_trending_on_empty is True
          - _pending_trending_map is None (no cached map)
          - _trending_preflight_task is None or .done() (no in-flight task)
          - chat_queue head is None (no chat to interrupt)
          - _episode_seeded is True (past seed bootstrap)
          - _preflight_executor is not None (hidden executor configured)
        """
        if not self._autonomous_trending_on_empty:
            return
        if self._pending_trending_map is not None:
            return
        if self._trending_preflight_task is not None and not self._trending_preflight_task.done():
            return
        if getattr(self, "_preflight_executor", None) is None:
            return
        try:
            head = self._chat_queue.peek_head() if self._chat_queue else None
        except Exception:  # noqa: BLE001
            head = None
        if head is not None:
            return
        if not self._episode_seeded:
            return

        async def _runner() -> None:
            try:
                self._pending_trending_map = await self._preflight_trending()
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "episode.trending_preflight_failed error=%s", str(e)[:160],
                )
                self._pending_trending_map = None

        self._trending_preflight_task = asyncio.create_task(_runner())

    def _durable_roasted_slugs(self) -> frozenset[str]:
        """Union of EVERY slug ever roasted (durable VerdictStore) with the
        recent prompt-memory ledger, lowercased.

        ShowLedger is prompt-memory only (capped at the most-recent few), so
        it is NOT a sufficient source-exhaustion memory on its own — across a
        6-day run or a restart it forgets older repos and the show re-roasts
        them. VerdictStore.all_roasted_slugs() is the durable all-time set;
        we union the two so both same-session freshness and all-time history
        exclude a repo. Best-effort: a store error contributes nothing rather
        than crashing the selector.
        """
        slugs: set[str] = set()
        store = getattr(self, "_verdict_store", None)
        if store is not None:
            try:
                # TTL-windowed (default ~30h): a repo roasted longer ago than
                # the window is re-allowed so trending + slop recycle and the
                # show never permanently exhausts. `0` env disables (all-time).
                slugs |= set(store.all_roasted_slugs(within_hours=_roast_dedup_ttl_hours()))
            except TypeError:
                # Older VerdictStore without the `within_hours` kwarg (defensive
                # for test doubles) — fall back to the all-time set.
                try:
                    slugs |= set(store.all_roasted_slugs())
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.durable_roasted_slugs_failed error=%s", str(e)[:160])
            except Exception as e:  # noqa: BLE001
                logger.warning("autonomous_loop.durable_roasted_slugs_failed error=%s", str(e)[:160])
        ledger = getattr(self, "_show_ledger", None)
        if ledger is not None:
            try:
                slugs |= {s.lower() for s in ledger.recent_slugs()}
            except Exception:  # noqa: BLE001
                pass
        return frozenset(slugs)

    async def _resolve_slop_source(self) -> "_EpisodeSource | None":
        """Fetch the next fresh slop repo (excluding the recently-roasted TTL
        set) and wrap it as a submitter-less GOOGLE_ACK source — the SAME
        direct-roast path a chat drop uses, minus the submitter. The GOOGLE_ACK
        kind registers the visible navigation so the browser moves to the slop
        repo at the episode-open boundary; with `submitter=None` the author
        roasts it as autonomous fuel (no viewer name).

        Returns None when no slop source is wired, the token is absent, or the
        source is exhausted — the caller then degrades to standby. Never raises
        (a source error must not crash the compile loop)."""
        src = getattr(self, "_slop_source", None)
        if src is None or not getattr(src, "enabled", False):
            return None
        try:
            url = await src.next_repo(exclude=self._durable_roasted_slugs())
        except Exception as e:  # noqa: BLE001 - the source must never crash the loop
            logger.warning("autonomous_loop.slop_source_failed error=%s", str(e)[:160])
            return None
        if not url:
            return None
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url=url,
            submitter=None,
            chat_request_id=None,
            nav_scene=None,
        )

    def _compile_ahead_running(self) -> bool:
        """True while the OUTER compile-ahead task is in flight. Used by
        `_next_episode_scene` to treat compile-ahead as an active compile —
        so the direct drain path doesn't select+compile a SECOND episode in
        the window after compile-ahead started but before its inner stream
        task exists (which would double-select / queue a duplicate)."""
        t = getattr(self, "_compile_ahead_task", None)
        return t is not None and not t.done()

    def _episode_append(self, plan: "SegmentPlan", ctx: "_EpisodeCtx | None") -> None:
        """Append an episode scene and bind its per-episode context, so a
        later compile-ahead can't make this scene's push snapshot inherit the
        next episode's repo/verdict. getattr-defensive for __new__ test loops."""
        cmap = getattr(self, "_scene_episode_ctx", None)
        if cmap is not None and ctx is not None:
            cmap[id(plan)] = ctx
        self._episode_scenes.append(plan)

    def _episode_snapshot_for(self, plan) -> "tuple[str, str | None, Verdict | None]":
        """Resolve (repo_url, submitter, verdict) for a scene: its bound
        per-episode context if present, else the current globals. Used at
        push (snapshot) and wrap (request URL)."""
        cmap = getattr(self, "_scene_episode_ctx", None)
        ctx = cmap.get(id(plan)) if cmap is not None else None
        if ctx is not None:
            return ctx.repo_url, ctx.submitter, ctx.verdict
        return self._episode_repo_url, self._episode_submitter, self._episode_verdict

    def _drop_scene_ctx(self, plan) -> None:
        cmap = getattr(self, "_scene_episode_ctx", None)
        if cmap is not None:
            cmap.pop(id(plan), None)

    def _episode_known_slugs(self, plan=None) -> "frozenset[str]":
        """Owner/repo slugs the spoken-form humanizer should treat as KNOWN even
        when no cue references them: the scene's OWN repo + every entry in the
        current trending map (Gap 1 belt-and-suspenders, 2026-05-31). Lets a
        roast scene that names its own repo compactly ("anthropics/skills") or a
        browse scene that name-drops a runner-up be cleaned without a cue.

        Prefer the scene's BOUND ctx repo over the global `_episode_repo_url`:
        the global can belong to a compile-ahead'd FUTURE episode, so keying off
        it would humanize the wrong repo for a still-queued previous scene."""
        slugs: set[str] = set()
        repo = ""
        if plan is not None:
            try:
                repo, _, _ = self._episode_snapshot_for(plan)
            except Exception:  # noqa: BLE001 - cosmetic helper, never raise
                repo = ""
        if not repo:
            repo = getattr(self, "_episode_repo_url", "") or ""
        active = _repo_slug_from_url(repo)
        if active and "/" in active:
            slugs.add(active)
        tmap = getattr(self, "_pending_trending_map", None)
        for e in getattr(tmap, "entries", ()) or ():
            slug = getattr(e, "repo_slug", "") or ""
            if "/" in slug:
                slugs.add(slug)
        return frozenset(slugs)

    def _transition_navigation_pending(self) -> bool:
        """True while a TRENDING_BROWSE transition's browse/pick page-changing
        cues are still QUEUED or IN-FLIGHT — REGARDLESS of the current visible
        URL.

        The browse navigates <old repo> -> /trending and the pick clicks
        /trending -> <new repo>; until those fire, the visible browser is
        legitimately mid-transition and divergence recovery must NOT
        force-navigate to the target. `_browsing_trending_with_pending_pick`
        only suppressed once visible was ALREADY /trending; this also covers the
        window where the browse hasn't run yet and visible is still the OLD
        repo — the Hermes -> train-llm -> /trending -> train-llm flash
        (2026-05-31 21:49), where recovery navigated to the target before the
        browse/pick had a chance to run. Lifecycle-gated, so once the browse/pick
        leave the queue + `_in_flight`, recovery is a bounded last resort."""
        for plan in getattr(self, "_episode_scenes", ()):
            title = (getattr(plan, "title", "") or "").lower()
            if title in ("browse", "pick") and any(
                c.cue.op in _PAGE_CHANGING_OPS for c in plan.cues
            ):
                return True
        for ps in getattr(self, "_in_flight", {}).values():
            title = (getattr(ps, "title", "") or "").lower()
            if title in ("browse", "pick") and any(
                op in _PAGE_CHANGING_OPS for op in getattr(ps, "cue_ops", ())
            ):
                return True
        return False

    def _browsing_trending_with_pending_pick(self) -> bool:
        """True when the visible browser is on a GitHub Trending board AND a
        page-changing cue toward the next repo is still PENDING (an in-flight
        transition scene whose click hasn't landed, or one still queued).

        Issue 2 (2026-05-31): during a TRENDING_BROWSE the visible browser
        legitimately sits on /trending while the pick's click cue waits to be
        SPOKEN (the browse+pick audio is buffered behind the previous episode).
        The old divergence guard relied on a 45s wall-clock flag
        (`_episode_in_transitions` + `_episode_transition_max_sec`); when that
        timed out mid-transition it force-NAVIGATED straight to the repo —
        yanking the viewer off the board in 1-2s (the "teleport not browse"
        complaint; verified live 2026-05-31 03:10). Keying off the cue
        LIFECYCLE instead means we wait for the click to actually land. If the
        click genuinely never fires, the watcher eventually drops the in-flight
        pick (and no queued page-changing cue remains), so this returns False
        and the recovery navigate still fires as a bounded last resort."""
        visible = (self._safe_visible_url() or "").lower()
        if "github.com/trending" not in visible:
            return False
        for ps in getattr(self, "_in_flight", {}).values():
            if getattr(ps, "blocks_additional_push", False):
                return True  # in-flight transition scene, click still pending
        for plan in self._episode_scenes:
            if any(c.cue.op in _PAGE_CHANGING_OPS for c in plan.cues):
                return True  # a queued browse/pick still has its click cue
        return False

    def _inflight_round_trip_return_pending(self) -> bool:
        """True while an in-flight visit_link/inspect_link round-trip has NOT yet
        returned to origin — its return cue (back/close_tab) hasn't fired OR the
        visible URL isn't back at the projected origin.

        The pusher holds the NEXT push while this is True so the next scene's
        text can't reach HeyGen and start speaking (firing its cues) while the
        avatar is still on the cutaway destination — the 04:31 bug where a docs
        cutaway's `back` fired at 04:31:09 but the next scene's scroll already
        ran at 04:31:06 on the docs page. Bounded: if the return never fires,
        the watcher drops the scene from `_in_flight` (lifecycle backstop)."""
        round_trips = [
            ps
            for ps in getattr(self, "_in_flight", {}).values()
            if getattr(ps, "is_round_trip_cutaway", False)
        ]
        if not round_trips:
            return False  # fast path — no cutaway in flight, nothing to gate
        visible = self._safe_visible_url()
        event_log = getattr(self, "_event_log", None)
        for ps in round_trips:
            returned = False
            if event_log is not None and _return_cue_observed(
                event_log, segment_id=ps.segment_id
            ):
                projected = getattr(ps, "projected_url", "") or ""
                # Returned home once the back/close_tab fired AND the view is
                # back at the projected origin (or origin unknown → trust the
                # fired return cue).
                returned = (not projected) or (
                    _normalize_url_for_match(visible)
                    == _normalize_url_for_match(projected)
                )
            if not returned:
                return True
        return False

    def _inflight_repo_urls(self) -> "set[str]":
        """Repos of scenes currently IN-FLIGHT (pushed, being spoken / awaited
        for cue completion). These are the repos the audio is on RIGHT NOW —
        the divergence guard must not navigate the visible browser away from
        them to a compile-ahead'd future repo. getattr-defensive for __new__
        test loops."""
        repos: set[str] = set()
        for ps in getattr(self, "_in_flight", {}).values():
            repo = getattr(ps, "episode_repo_url_snapshot", "") or ""
            if not repo:
                ctx = getattr(ps, "episode_ctx", None)
                repo = getattr(ctx, "repo_url", "") if ctx is not None else ""
            if repo:
                repos.add(repo)
        return repos

    def _discard_planned_slot_if(self, remove_ids: "set[int]") -> int:
        """If the planner slot holds a plan in `remove_ids` (a scene popped
        from the deque into the slot but NOT yet pushed), drop it + its ctx and
        reset the slot. Closes the planner-slot version of the zero-scene
        cleanup — the deque rebuild misses a scene that already moved into the
        slot. Caller holds `_slot_lock` when one exists. Returns 1 if dropped.

        getattr-defensive: __new__ test loops may omit the slot machinery."""
        slot = getattr(self, "_planned_slot", None)
        if slot is None:
            return 0
        plan = getattr(slot, "plan", None)
        if plan is None or id(plan) not in remove_ids:
            return 0
        self._drop_scene_ctx(plan)
        self._planned_slot = None
        plan_ready = getattr(self, "_plan_ready", None)
        if plan_ready is not None:
            plan_ready.clear()
        slot_empty = getattr(self, "_slot_empty", None)
        if slot_empty is not None:
            slot_empty.set()
        return 1

    def _enqueue_cold_open_scene(self) -> None:
        """Queue the one-time cold-open (issue 2). Repo-less ctx + no cues, so
        it's ready to push immediately — the first push lands as soon as the
        player clock is ready rather than after the first episode authors.

        2026-06-04: pick a RANDOM cold-open line per process (was a single fixed
        string that fired verbatim every run). Title stays "cold_open" so the
        push/serve path and tests are unaffected."""
        plan = SegmentPlan(
            title="cold_open", narration=random.choice(_COLD_OPEN_LINES), cues=(), source="cold_open"
        )
        self._episode_append(plan, _EpisodeCtx(repo_url="", submitter=None, verdict=None))
        logger.info("autonomous_loop.cold_open_enqueued")
        self._emit_debug("cold_open_enqueued", {})

    def _reading_beat_plan(self, repo_url: str) -> SegmentPlan:
        """Build the synthetic 'reading beat' scene for one episode: navigate to
        `repo_url`, then a `read_scan` drifts the cursor down the page top while
        the host murmurs — so the avatar visibly READS before the claim reacts.

        The navigate anchors EARLY (fires at scene start → page loads); read_scan
        anchors on a LATER word so it fires after the `[pause]` (page loaded).
        The claim scene's own repo-navigate then no-ops (already at the URL).
        Murmur rotates so the opener never becomes a fixed catchphrase."""
        murmur, nav_anchor, scan_anchor = _READING_BEAT_MURMURS[
            self._reading_beat_idx % len(_READING_BEAT_MURMURS)
        ]
        self._reading_beat_idx += 1
        cues: tuple[SegmentCue, ...] = (
            SegmentCue(
                anchor=nav_anchor,
                cue=BrowserCue(op="navigate", target=repo_url, lead_ms=0),
            ),
            SegmentCue(
                anchor=scan_anchor,
                # 5000ms (2026-06-03 v2) — read WHILE talking: fires ~2s in (right
                # after the page loads, ~5th murmur word) and reads line-by-line
                # for ~5s, concurrently with the rest of the now-longer (~8-9s)
                # murmur. read_scan internally waits for the README to render, so
                # it reads PROSE not chrome; the ~5s scan finishes ~7s in, inside
                # the murmur, so it doesn't bleed into the claim scene.
                cue=BrowserCue(op="read_scan", value="5000", lead_ms=0),
            ),
        )
        return SegmentPlan(
            title="reading_beat", narration=murmur, cues=cues, source="reading_beat",
        )

    def _inflight_repos_ordered(self) -> "list[str]":
        """In-flight repos in PUSH order (oldest first = what's being spoken
        now), deduped. Deterministic — unlike the set from `_inflight_repo_urls`,
        whose `next(iter(...))` ordering is hash-seed dependent (2026-05-31)."""
        ordered: list[str] = []
        seen: set[str] = set()
        items = sorted(
            getattr(self, "_in_flight", {}).values(),
            key=lambda ps: getattr(ps, "pushed_at", 0.0),
        )
        for ps in items:
            repo = getattr(ps, "episode_repo_url_snapshot", "") or ""
            if not repo:
                ctx = getattr(ps, "episode_ctx", None)
                repo = getattr(ctx, "repo_url", "") if ctx is not None else ""
            if repo and repo not in seen:
                seen.add(repo)
                ordered.append(repo)
        return ordered

    def _chat_keep_repos(self, current_repo: str) -> "set[str]":
        """Normalized set of repos to PRESERVE during chat preemption / ack
        placement: every in-flight repo PLUS the current repo. A queued scene
        whose repo is in this set belongs to something already playing; only
        repo-mismatched, non-chat scenes are truly future/autonomous."""
        keep = {_normalize_url_for_match(r) for r in self._inflight_repos_ordered()}
        keep.discard("")
        cn = _normalize_url_for_match(current_repo or "")
        if cn:
            keep.add(cn)
        return keep

    def _currently_playing_repo(self) -> str:
        """Best estimate of the repo whose episode is playing now.

        Prefer the OLDEST in-flight repo (what the audio is actually on) over the
        queued head: the current episode's final scene may already be
        pushed/in-flight while the deque holds only FUTURE autonomous scenes.
        Keying off the head there would treat the future autonomous repo as
        "current" and preemption would fail to discard it (2026-05-31). Ordered
        (not `next(iter(set))`) so the choice is deterministic. Falls back to the
        head queued repo, then the global."""
        ordered = self._inflight_repos_ordered()
        if ordered:
            return ordered[0]
        scenes = getattr(self, "_episode_scenes", None)
        if scenes:
            repo, _, _ = self._episode_snapshot_for(scenes[0])
            if repo:
                return repo
        return getattr(self, "_episode_repo_url", "") or ""

    def _preempt_autonomous_future_scenes(self, current_repo: str) -> int:
        """Make a pending chat repo the true NEXT episode.

        Discards UNPUSHED autonomous (house/trending) future-episode scenes from
        `_episode_scenes` + the planner slot, and cancels an in-flight autonomous
        compile-ahead, so the chat-first selector compiles the requested repo
        when the current episode drains. Deliberately KEEPS:
          * current-repo scenes (repo == what's playing),
          * already-queued chat/viewer-submitted scenes (their ctx has a
            submitter), and
          * the chat-ack scenes themselves (source == 'chat_ack').
        In-flight (already-pushed) scenes are untouched — only the deque/slot.
        Returns the number of queued scenes discarded."""
        cur = _normalize_url_for_match(current_repo or "")
        if not cur:
            return 0
        # Keep set = the current repo PLUS every in-flight repo (during a
        # transition the audio may straddle two repos). A queued scene whose
        # repo is in this set belongs to something already playing — never
        # discard it; only repo-mismatched, non-chat scenes are autonomous.
        keep_repos = self._chat_keep_repos(current_repo)
        remove_ids: set[int] = set()
        kept: deque[SegmentPlan] = deque()
        for plan in self._episode_scenes:
            repo, submitter, _ = self._episode_snapshot_for(plan)
            rn = _normalize_url_for_match(repo or "")
            autonomous_future = (
                bool(rn)
                and rn not in keep_repos
                and not submitter
                and getattr(plan, "source", "") != "chat_ack"
            )
            if autonomous_future:
                remove_ids.add(id(plan))
                self._drop_scene_ctx(plan)
            else:
                kept.append(plan)
        # Cancel an in-flight autonomous compile-ahead so it can't append more
        # trending scenes after we've cleared the queue. (If it was producing
        # THIS chat repo, the early `head.github_url == _episode_repo_url` guard
        # already returned; a different in-flight chat repo just recompiles next,
        # FIFO — its already-QUEUED scenes are kept above regardless.)
        cancelled = False
        t = getattr(self, "_compile_ahead_task", None)
        if t is not None and not t.done():
            t.cancel()
            cancelled = True
        if not remove_ids and not cancelled:
            return 0
        if remove_ids:
            self._episode_scenes = kept
            self._discard_planned_slot_if(remove_ids)
        # Point the globals back at what's playing so the divergence guard can't
        # chase the discarded repo and the next selection starts fresh.
        self._episode_repo_url = current_repo
        self._episode_stream_complete = True
        logger.info(
            "autonomous_loop.chat_preempt_autonomous discarded=%s cancelled_compile_ahead=%s current_repo=%s",
            len(remove_ids), cancelled, current_repo,
        )
        self._emit_debug(
            "chat_preempt_autonomous",
            {"discarded": len(remove_ids), "cancelled_compile_ahead": cancelled,
             "current_repo": current_repo},
        )
        return len(remove_ids)

    # NOTE (2026-06-02): `_chat_ack_insertion_index` was REMOVED. It placed the
    # pending chat ack AFTER the whole in-flight episode wrapped (~84s wait); the
    # ack is now front-spliced (appendleft) in `_maybe_enqueue_chat_ack` so it's
    # the next thing spoken. `_chat_keep_repos` (still used by preemption) is the
    # surviving piece of the old placement logic.

    async def _author_chat_drop_ack(self, repo_name, submitter, roasted, prior) -> str:
        """Author the spoken chat-drop ack — LLM-first (host voice, roasted-aware),
        template fallback so the reply is never silent. Runs in the async reactor
        tick, OFF the push path, so the LLM round-trip adds no latency to the
        show. For an already-roasted re-drop it recalls the prior score/verdict;
        for a fresh drop it's a skeptical teaser."""
        client = getattr(self, "_episode_client", None)
        if client is not None:
            try:
                from .chat_reactor import author_chat_drop_ack
                score = getattr(prior, "score", None) if prior is not None else None
                verdict = getattr(prior, "verdict_line", "") if prior is not None else ""
                line = await author_chat_drop_ack(
                    client, repo_name=repo_name, submitter=submitter or "chat",
                    roasted=roasted, prior_score=score, prior_verdict=verdict,
                )
                if line:
                    return line
            except Exception as e:  # noqa: BLE001 — fall through to template
                logger.warning("autonomous_loop.chat_ack_llm_failed error=%s", str(e)[:160])
        # Template fallback (never silent).
        if roasted and prior is not None and getattr(prior, "score", None) is not None:
            return _CHAT_ROASTED_ACK_LINE.format(
                user=(submitter or "that one"), repo=repo_name, score=int(prior.score),
            )
        idx = len(getattr(self, "_chat_acked_ids", None) or ())
        return _CHAT_PENDING_ACK_LINES[idx % len(_CHAT_PENDING_ACK_LINES)].format(repo=repo_name)

    async def _maybe_enqueue_chat_ack(self) -> None:
        """Quick PENDING ack for a repo dropped in chat while a roast plays.

        Issue 5 (2026-05-31): in episode mode chat repos are owned by the
        episode selector and weren't acknowledged until their episode actually
        STARTED — so a viewer who dropped a repo mid-roast heard nothing back
        until the current repo finished. This queues ONE short, no-cue ack at
        the TAIL of the current episode's deque: it does NOT interrupt the
        in-flight roast (plays as this episode wraps) and does NOT consume the
        chat row (the selector still turns it into the next full episode).
        Fires at most once per chat request id."""
        if not getattr(self._config, "episode_mode", False):
            return
        queue = getattr(self, "_chat_queue", None)
        if queue is None:
            return
        head = queue.peek_head()
        if head is None:
            return
        # Bad URLs get the selector's apology path, not a teaser ack.
        if getattr(head, "ack_source", "") == "template_bad_url":
            return
        acked = getattr(self, "_chat_acked_ids", None)
        if acked is None:
            acked = set()
            self._chat_acked_ids = acked
        if head.id in acked:
            return
        # Don't ack a repo we're already roasting (viewer re-dropping it).
        if head.github_url and head.github_url == self._episode_repo_url:
            return
        # Humanize the slug for speech (no slash read aloud) — pass the slug as
        # a KNOWN slug so the compact 'owner/repo' form is rewritten.
        slug = (head.github_repo or "").strip()
        repo_name = humanize_repo_slugs(slug, (slug,)).strip() if slug else ""
        if not repo_name or "/" in repo_name:
            repo_name = "that repo"
        # Already-roasted within the dedup TTL? (2026-06-02) Recall the prior
        # verdict in the ack RIGHT NOW instead of the generic "we'll put it on
        # the board" teaser followed by the slow callback. The data was always
        # in the verdict store — we just weren't consulting it at ack time.
        roasted = bool(slug) and slug.lower() in self._durable_roasted_slugs()
        prior = None
        if roasted:
            store = getattr(self, "_verdict_store", None)
            if store is not None:
                try:
                    prior = store.latest_summary(slug)
                except Exception as e:  # noqa: BLE001 — recall is best-effort
                    logger.warning("autonomous_loop.chat_ack_recall_failed error=%s", str(e)[:160])
        # LLM-authored ack (host voice), template fallback. Authored in the async
        # reactor tick, off the push path.
        line = await self._author_chat_drop_ack(repo_name, head.twitch_user, roasted, prior)
        plan = SegmentPlan(title="chat_ack_pending", narration=line, cues=(), source="chat_ack")
        # Repo-less ctx: no cues, no verdict, no divergence — just talk.
        ctx = _EpisodeCtx(repo_url="", submitter=None, verdict=None)
        # TRUE next-episode priority (2026-05-31): a chat repo must become the
        # NEXT episode, so first discard any unpushed AUTONOMOUS (house/trending)
        # future scenes and stop an in-flight autonomous compile-ahead — without
        # touching current-repo / in-flight scenes or already-queued chat scenes.
        # Then the chat-first selector compiles the requested repo next.
        current_repo = self._currently_playing_repo()
        if current_repo:
            self._preempt_autonomous_future_scenes(current_repo)
        # FRONT-SPLICE the ack (2026-06-02): place it as the NEXT thing spoken
        # (appendleft), exactly like a conversational reaction — NOT after the
        # whole in-flight episode wraps. The old `_chat_ack_insertion_index`
        # placement put "we'll put it on the board" behind every remaining roast
        # scene (~84s; verified live: matrix dropped 12:54:45, ack spoke
        # 12:56:34). A chat reply shouldn't wait for a clean interrupt seam — it
        # interrupts after the current scene, floor = the pushed runway. The ack
        # is a no-cue narration scene, so front placement can't disturb cue
        # timing or the visible browser.
        cmap = getattr(self, "_scene_episode_ctx", None)
        if cmap is not None:
            cmap[id(plan)] = ctx
        self._episode_scenes.appendleft(plan)
        acked.add(head.id)
        # NOTE: the row is LEFT PENDING even for an already-roasted re-drop —
        # chat drops re-roast by default (chat_allow_repeat), so the selector
        # turns it into a full re-roast episode and records a fresh verdict (the
        # roasted count increments each time). The ack just RECALLS the prior
        # take ("we ran this, got X — fine, running it back"); it doesn't
        # suppress the re-review. (We used to mark_skipped here, which wrongly
        # blocked the re-roast.)
        logger.info(
            "autonomous_loop.chat_pending_ack_enqueued id=%s repo=%s roasted=%s",
            head.id, head.github_repo, roasted,
        )
        self._emit_debug(
            "chat_pending_ack_enqueued",
            {"id": head.id, "repo": head.github_repo, "roasted": roasted},
        )

    def _enqueue_standby_scene(self, *, clear_episode_state: bool = True) -> None:
        """Queue ONE deterministic standby/check-again scene on the episode
        path (no page-changing cues, stays on the current page).

        The avatar keeps talking on the episode path instead of dropping to
        reactive browsing. One scene per compile cycle = a controlled retry;
        lines rotate deterministically (by counter), no randomness.

        The standby scene is ALWAYS bound to a repo-less standby ctx, so its
        request URL and push snapshot are repo-less REGARDLESS of the global
        episode state (verdict-persist is skipped — no repo to key on).

        `clear_episode_state` controls the GLOBALS:
        - True (source exhaustion): no active/next episode exists, so clear
          `_episode_repo_url`/`_episode_verdict` too (keeps any non-ctx
          consumer repo-less).
        - False (slow compile-ahead): compile-ahead has ALREADY set the NEXT
          episode's globals — must NOT clobber them. The repo-less ctx
          binding alone keeps THIS standby scene repo-less.
        """
        # Guard (2026-06-01): NEVER enqueue a standby while the current episode
        # still has QUEUED scenes OR a real-repo scene in flight. The background
        # compile-ahead hit source-exhaustion and called this while a viewer-
        # submitted episode (sagent) still had its verdict scene queued — the
        # standby appended mid-episode AND (clear_episode_state=True) wiped the
        # repo global, so the "all roasted" line leaked in around a submitted
        # repo and the standby was later mis-attributed to the NEXT global repo.
        # Standby is for genuine dead air only: if anything is queued/in flight,
        # there's something to serve — skip, leave the globals untouched, let
        # the queue drain. Safe: every caller just returns after this; the serve
        # path enqueues its own standby once the queue is truly empty.
        inflight_real = any(
            (getattr(ps, "title", "") != "standby" and getattr(ps, "episode_repo_url_snapshot", ""))
            for ps in getattr(self, "_in_flight", {}).values()
        )
        # Queued scenes block EITHER standby (there's something to serve;
        # compile_wait is only requested on an empty queue, so this never
        # blocks it). A real-repo scene in flight additionally blocks the
        # source-exhausted standby — it CLEARS the repo global, which must not
        # happen while an episode is still rendering. compile_wait (which does
        # NOT clear globals) may still fill a gap behind an in-flight scene.
        if self._episode_scenes or (clear_episode_state and inflight_real):
            logger.info(
                "autonomous_loop.standby_suppressed_episode_pending queued=%s inflight_real=%s clear_episode_state=%s",
                len(self._episode_scenes), inflight_real, clear_episode_state,
            )
            self._emit_debug(
                "standby_suppressed_episode_pending",
                {"queued": len(self._episode_scenes), "inflight_real": inflight_real,
                 "clear_episode_state": clear_episode_state},
            )
            return
        # 2026-06-04: seed the rotation at a RANDOM offset on first use. The
        # counter used to start at 0 every process, so short runs always emitted
        # entries 0-1 ("give me a beat" / "one moment while I" dominated the
        # corpus). A random start spreads the pool across runs; rotation within a
        # run stays deterministic so a single run doesn't repeat a line.
        idx = getattr(self, "_standby_count", None)
        if idx is None:
            idx = random.randrange(max(len(_STANDBY_LINES), len(_COMPILE_WAIT_LINES)))
        self._standby_count = idx + 1
        # Pick the SPOKEN line by intent (keyed off the same flag that controls
        # the globals): true source exhaustion gets the "already roasted
        # everything" line; a slow compile-ahead — where a fresh repo WAS found
        # and is still being authored — gets a neutral "pulling the next case
        # file" filler so the avatar doesn't lie about the board being empty.
        if clear_episode_state:
            line = _STANDBY_LINES[idx % len(_STANDBY_LINES)]
            kind = "source_exhausted"
        else:
            line = _COMPILE_WAIT_LINES[idx % len(_COMPILE_WAIT_LINES)]
            kind = "compile_wait"
        plan = SegmentPlan(title="standby", narration=line, cues=(), source="standby")
        # Repo-less standby ctx → request/push snapshot stay repo-less without
        # depending on (or mutating) the global episode state.
        self._episode_append(plan, _EpisodeCtx(repo_url="", submitter=None, verdict=None))
        if clear_episode_state:
            self._episode_repo_url = ""
            self._episode_verdict = None
        logger.warning(
            "autonomous_loop.standby_scene idx=%s kind=%s clear_episode_state=%s",
            idx, kind, clear_episode_state,
        )
        self._emit_debug(
            "standby_scene",
            {"idx": idx, "kind": kind, "clear_episode_state": clear_episode_state},
        )

    async def _preflight_trending(self) -> "TrendingMap":
        """Walk the trending source ladder and return the first non-empty
        filtered board map.

        Ladder (B): the DEFAULT board × today/weekly/monthly first (the
        freshest, broadest pool, ~50 repos), then per-language boards
        (`/trending/{lang}?since=...`) for the env-configured languages —
        fetched LAZILY, only when the earlier rungs are exhausted. The durable
        all-roasted set (not just the recent ledger) is the dedup filter applied
        to EVERY rung, so a 7-day run keeps finding fresh repos instead of
        looping the same top-10. When ALL rungs are exhausted we return an EMPTY
        map and log `episode.trending_source_exhausted` — the caller degrades to
        the standby line (the final fallback), never an already-roasted pick.
        """
        started = self._clock()
        roasted = self._durable_roasted_slugs()
        ttl = getattr(self, "_trending_rung_ttl_sec", _TRENDING_RUNG_TTL_SEC)
        delay = getattr(self, "_trending_fetch_delay_sec", _TRENDING_FETCH_DELAY_SEC)
        # Exhaustion cache: rung -> clock time it was last found all-roasted.
        # Within `ttl` we SKIP re-fetching it (GitHub rotates new repos in
        # slowly); after `ttl` we re-check. getattr-defensive for __new__ loops.
        exhausted = getattr(self, "_exhausted_rungs", None)
        if exhausted is None:
            exhausted = {}
            self._exhausted_rungs = exhausted

        tried: list[str] = []
        skipped = 0
        fetched = 0
        for language, period in trending_rungs(getattr(self, "_trending_languages", None)):
            rung = (language, period)
            rung_label = period if language is None else f"{language}:{period}"
            marked = exhausted.get(rung)
            if marked is not None and (self._clock() - marked) < ttl:
                skipped += 1
                continue  # still inside the skip window — don't re-fetch
            # Small inter-fetch delay so a deep-ladder preflight never bursts
            # many navigations back-to-back. None before the first fetch.
            if fetched > 0 and delay > 0:
                await asyncio.sleep(delay)
            fetched += 1
            tried.append(rung_label)
            logger.info("episode.trending_preflight_start rung=%s", rung_label)
            bundle = await capture_trending(
                self._preflight_executor, period=period, language=language,
            )
            raw_map = bundle.map
            filtered = raw_map.filter_against(roasted).filter_low_signal()
            logger.info(
                "episode.trending_preflight_window rung=%s total_entries=%s filtered_entries=%s roasted_known=%s",
                rung_label, len(raw_map.entries), len(filtered.entries), len(roasted),
            )
            if filtered.entries:
                exhausted.pop(rung, None)  # productive again — clear any skip mark
                elapsed = self._clock() - started
                logger.info(
                    "episode.trending_preflight_done rung=%s filtered_entries=%s source_url=%s "
                    "fetched=%s skipped=%s elapsed_sec=%.2f",
                    rung_label, len(filtered.entries), filtered.source_url,
                    fetched, skipped, elapsed,
                )
                return filtered
            # All-roasted (or empty board) → skip this rung for `ttl`.
            exhausted[rung] = self._clock()
        elapsed = self._clock() - started
        logger.warning(
            "episode.trending_source_exhausted rungs_fetched=%s rungs_skipped=%s "
            "roasted_known=%s elapsed_sec=%.2f tried=%s",
            fetched, skipped, len(roasted), elapsed, ",".join(tried),
        )
        # Empty map → the caller's empty-map guard degrades to the standby line.
        # We deliberately do NOT return an unfiltered rank-1 here.
        return TrendingMap(entries=(), period="monthly")

    async def _compile_next_episode(self) -> None:
        """Produce one episode (chat repo first, else seed) and load its scenes
        into the queue. Never raises — failures leave the queue empty so the
        caller falls back to reactive.

        Routes to the streaming branch (`_compile_next_episode_streaming`)
        when a streaming producer is configured — that path returns as soon
        as the first scene is queuable, so the avatar can start speaking ~30s
        sooner than the one-shot path."""
        if self._episode_producer_stream is not None:
            await self._compile_next_episode_streaming()
            return
        source = self._select_next_episode_source()
        if source is None:
            return
        nav_plan = source.nav_scene.plan if source.nav_scene is not None else None

        # Bad chat URL: queue just the apology (no navigate, no roast), and
        # mark the chat row skipped. Reactive resumes from the current page
        # after the apology plays.
        if source.bad_url:
            if nav_plan is not None:
                self._episode_scenes.append(nav_plan)
            self._episode_repo_url = ""
            if source.chat_request_id is not None and self._chat_queue is not None:
                try:
                    self._chat_queue.mark_skipped(source.chat_request_id, "bad_url")
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "autonomous_loop.episode_mark_skipped_failed error=%s",
                        str(e)[:160],
                    )
            logger.info(
                "autonomous_loop.episode_bad_url id=%s submitter=%s",
                source.chat_request_id, source.submitter,
            )
            self._emit_debug(
                "episode_bad_url",
                {"id": source.chat_request_id, "submitter": source.submitter},
            )
            return

        # Good repo: capture + author + ground (one LLM call), with
        # cross-episode memory (Plan 6) so the host doesn't repeat itself.
        # Render BEFORE producing — the LLM uses prior episode summaries
        # to pick fresh angles, fresh metaphors, and fresh scores.
        memory = self._render_host_memory()
        # Mirror the streaming path: flush chat vibe before the LLM call
        # so the author sees the same one-word audience mood. Mutually
        # exclusive with the streaming branch's flush — `_compile_next_
        # episode_streaming` is only reached above this code block.
        chat_messages = await self._flush_chat_vibe()
        try:
            produced = await self._episode_producer(
                source.url, memory=memory, chat_messages=chat_messages,
                submitter=source.submitter,
            )
        except Exception as e:  # noqa: BLE001 - episode failure must not crash the loop
            logger.warning(
                "autonomous_loop.episode_produce_failed url=%s error=%s",
                source.url, str(e)[:160],
            )
            self._emit_debug(
                "episode_produce_failed",
                {"url": source.url, "error": str(e)[:160]},
            )
            produced = None
        roast = list(getattr(produced, "segments", []) or []) if produced is not None else []
        # If production failed/empty we do NOT queue a bare ack — reactive
        # picks back up cleanly from the current page. The chat row is NOT
        # marked fired (the row stays pending for the next iteration to
        # retry, OR a future plan can choose to mark_failed; out of scope
        # for Plan 5).
        if not roast:
            logger.info("autonomous_loop.episode_empty url=%s", source.url)
            self._emit_debug("episode_empty", {"url": source.url})
            return

        scenes = ([nav_plan] if nav_plan is not None else []) + roast
        self._episode_repo_url = source.url
        self._episode_submitter = source.submitter
        self._episode_verdict = getattr(produced, "verdict", None)
        # Plan 7: new episode → reset the persist flag so the verdict
        # gets exactly one record() call when its scene fires.
        self._episode_verdict_persisted = False
        self._episode_scenes.extend(scenes)
        # now-roasting is NOT published here anymore (2026-06-01, Q2): compile
        # time is the NEXT repo (compile-ahead), not what's on screen. It now
        # flips in `_sync_playback_current` when this repo's audio actually
        # starts (its scene reaches the front of the in-flight speech queue).

        # Chat row: mark fired now that the ack+roast are queued. (For seed
        # episodes chat_request_id is None — no row to mark.)
        if source.chat_request_id is not None and self._chat_queue is not None:
            try:
                self._chat_queue.mark_fired(source.chat_request_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.episode_mark_fired_failed id=%s error=%s",
                    source.chat_request_id, str(e)[:160],
                )
            # C1: compile succeeded → drop the re-serve attempt counter for
            # this row so the dict stays bounded over multi-day runs.
            _attempts = getattr(self, "_chat_compile_attempts", None)
            if _attempts is not None:
                _attempts.pop(source.chat_request_id, None)

        # Plan 6: record this episode's summary so the NEXT author call's
        # `memory=` includes it. Recorded at compile time (we have the
        # verdict + roast beats here); the plan's known limitation: a
        # cut-short episode still gets recorded, which is fine for
        # anti-repeat purposes.
        if self._episode_verdict is not None:
            try:
                self._show_ledger.record(
                    EpisodeSummary(
                        repo=_repo_slug_from_url(source.url),
                        score=int(getattr(self._episode_verdict, "score", 0)),
                        verdict_line=str(getattr(self._episode_verdict, "line", "")),
                        beats=tuple(seg.title for seg in roast),
                        submitter=source.submitter,
                    )
                )
            except Exception as e:  # noqa: BLE001 - ledger must never crash the show
                logger.warning(
                    "autonomous_loop.episode_ledger_record_failed url=%s error=%s",
                    source.url, str(e)[:160],
                )
        logger.info(
            "autonomous_loop.episode_compiled url=%s submitter=%s scenes=%s verdict=%s",
            source.url, source.submitter, len(scenes),
            getattr(self._episode_verdict, "score", None),
        )
        self._emit_debug(
            "episode_compiled",
            {
                "url": source.url,
                "submitter": source.submitter,
                "scenes": len(scenes),
            },
        )

    async def _resolve_trending_map_or_timeout(self):
        """Resolve the trending map (await an in-flight preflight, else run one),
        bounded by a HARD TIMEOUT.

        The underlying preflight is a network/Playwright capture of /trending
        with no inner deadline. If it hangs, the caller's compile-ahead task
        runs forever, `_maybe_kick_compile_ahead` never replaces it, and the
        deque starves into standby filler — the avatar underfeeds and the stream
        degrades (verified soak 2026-06-04: a silent preflight hang drip-fed 26
        standby scenes over ~5 min, runway crashed to -147, operator killed it).

        On timeout: log ERROR (so a recurrence is catchable in logs, not silent)
        and return None — the caller falls through to slop/standby instead of
        hanging. Returns the TrendingMap on success, or None on timeout/failure.
        """
        timeout = getattr(self._config, "trending_preflight_timeout_sec", 45.0)

        async def _resolve():
            inflight = getattr(self, "_trending_preflight_task", None)
            if inflight is not None and not inflight.done():
                await inflight
                cached = self._pending_trending_map
                self._pending_trending_map = None
                if cached is not None:
                    return cached
            return await self._preflight_trending()

        try:
            return await asyncio.wait_for(_resolve(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(
                "autonomous_loop.trending_preflight_timeout timeout_sec=%.0f — "
                "preflight hung (network/capture with no inner deadline); aborting "
                "to slop/standby so the queue can't starve into standby filler",
                timeout,
            )
            self._emit_debug("trending_preflight_timeout", {"timeout_sec": timeout})
            return None
        except Exception as e:  # noqa: BLE001 - preflight must not crash the loop
            logger.warning("autonomous_loop.trending_preflight_failed error=%s", str(e)[:160])
            return None

    async def _compile_next_episode_streaming(self) -> None:
        """Streaming counterpart of `_compile_next_episode`.

        Differences vs. the one-shot path:
        - The chat-ack `nav_plan` (when present) is appended IMMEDIATELY so
          the pusher can serve "alex dropped vercel/next.js, let's see…"
          before the LLM has emitted a single roast scene.
        - The producer call runs in a background asyncio.Task. Scenes are
          appended to `_episode_scenes` as they arrive. The pusher pops
          them at runway pace (~20s of speech apart) while the LLM is still
          authoring scenes 2..N.
        - `mark_fired` only runs after the first roast scene arrives (the
          producer demonstrated it can generate at least one scene). An
          empty stream leaves the chat row pending — same lifecycle as the
          one-shot path.
        - For seed episodes (no nav_plan), this method waits up to ~60s for
          the first scene so the caller's `_next_episode_scene` finds
          something to pop. For chat episodes the nav_plan is already in
          the deque, so this method returns immediately and the stream
          fills in the roast in the background.
        """
        if self._episode_stream_task is not None and not self._episode_stream_task.done():
            # A stream is already in flight — don't start a second one.
            # The caller's `_next_episode_scene` should be waiting on the
            # scene event instead of recompiling.
            return
        # Flush the chat-vibe buffer once per episode compile. Returns
        # None when buffer is empty / chat is neutral / summarizer fails;
        # otherwise one of {"hype","impatient","hostile","curious","supportive"}.
        # Threaded through TransitionContext + episode_producer_stream
        # so the trending pick AND the roast author both see it.
        chat_messages = await self._flush_chat_vibe()
        source = self._select_next_episode_source()
        if source is None:
            return
        # Slop source forced PRIMARY for this run (SHOWRUNNER_SLOP_SOURCE_FIRST):
        # substitute a slop repo AHEAD of the trending ladder so the operator can
        # watch the full pipeline (search → capture → author → roast → cursor) on
        # a slop repo immediately, without waiting for trending to drain. Only the
        # autonomous TRENDING_BROWSE slot is overridden — chat drops and the seed
        # bootstrap still take precedence. Default OFF keeps slop the fallback.
        if (
            getattr(self, "_slop_source_first", False)
            and source.transition is TransitionKind.TRENDING_BROWSE
        ):
            slop_source = await self._resolve_slop_source()
            if slop_source is not None:
                logger.info("slop_source.picked repo=%s reason=slop_first", slop_source.url)
                source = slop_source
        nav_plan = source.nav_scene.plan if source.nav_scene is not None else None

        # Bad chat URL: identical to the one-shot path — apology only, mark
        # skipped, no producer call.
        if source.bad_url:
            if nav_plan is not None:
                self._episode_scenes.append(nav_plan)
            self._episode_repo_url = ""
            if source.chat_request_id is not None and self._chat_queue is not None:
                try:
                    self._chat_queue.mark_skipped(source.chat_request_id, "bad_url")
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "autonomous_loop.episode_mark_skipped_failed error=%s",
                        str(e)[:160],
                    )
            self._mark_collapsed_callbacks_skipped(source.collapsed_chat_request_ids)
            logger.info(
                "autonomous_loop.episode_bad_url id=%s submitter=%s",
                source.chat_request_id, source.submitter,
            )
            self._emit_debug(
                "episode_bad_url",
                {"id": source.chat_request_id, "submitter": source.submitter},
            )
            return

        # §7+§8 — TRENDING_BROWSE: resolve URL via cached map + author browse+pick.
        if source.transition is TransitionKind.TRENDING_BROWSE:
            tm = self._pending_trending_map
            self._pending_trending_map = None  # consume one-shot cache
            # Fix 1 (2026-05-31): a MISSING cache is NOT exhaustion. At boot
            # (seed skipped as already-roasted) the preflight hasn't been
            # kicked yet, so `_pending_trending_map is None`. Treating that as
            # exhausted standby'd immediately and never authored anything (the
            # 00:39 storm). Run the preflight now — await an in-flight one if
            # present, else run it directly — and only standby if a REAL
            # preflight returns an empty map.
            if tm is None:
                logger.info("autonomous_loop.trending_preflight_missing_cache")
                if getattr(self, "_preflight_executor", None) is None:
                    # No hidden executor to capture /trending — can't recover.
                    logger.warning("autonomous_loop.trending_no_preflight_executor_standby")
                    self._enqueue_standby_scene()
                    return
                # Resolve the trending map under a HARD TIMEOUT. The underlying
                # preflight is a network/Playwright capture of /trending with no
                # inner deadline; without this bound, a silent hang makes the
                # compile-ahead task run forever — _maybe_kick_compile_ahead never
                # kicks a replacement, the deque starves, and the show drip-feeds
                # standby filler (verified soak 2026-06-04: 26 standby scenes over
                # ~5 min, runway crashed to -147, operator killed the stream).
                tm = await self._resolve_trending_map_or_timeout()
            # Re-filter the (cached or just-captured) map at CONSUMPTION time.
            # The durable roasted set may have grown since preflight, and the
            # repo we just started roasting is now in flight. Exclude the
            # durable set + the active/roasting slug.
            if tm is not None and tm.entries:
                fresh_excl = set(self._durable_roasted_slugs())
                active = _repo_slug_from_url(self._episode_repo_url or "")
                if active:
                    fresh_excl.add(active.lower())
                tm = tm.filter_against(frozenset(fresh_excl)).filter_low_signal()
            if tm is None or not tm.entries:
                # Trending exhausted: a preflight ran and every window (today/
                # weekly/monthly) was already roasted, or the map emptied after
                # re-filter. Before going silent, fall to the SLOP SOURCE — the
                # never-go-silent autonomous fuel BELOW trending. The slop repo
                # roasts via the GOOGLE_ACK direct path (browser navigates to it
                # at episode-open, author roasts it with no submitter). Standby
                # is the LAST resort — only when slop is ALSO dry (no token / no
                # fresh repo), and the next preflight keeps looking for fresh
                # trending repos meanwhile.
                slop_source = await self._resolve_slop_source()
                if slop_source is None:
                    logger.warning("autonomous_loop.trending_source_exhausted")
                    self._enqueue_standby_scene()
                    return
                logger.info(
                    "slop_source.picked repo=%s reason=trending_exhausted",
                    slop_source.url,
                )
                source = slop_source
                trending_browse_segments = ()
                trending_pick_segment = None
            else:
                # The transition author calls `.complete()` on the supplied
                # client. self._planner is the reactive scene planner
                # (plan_next_scene), NOT a text client — using it crashes
                # silently into the template fallback (verified 2026-05-28).
                # Use the dedicated episode_client wired by
                # tools/run_autonomous_loop.py. If missing, author_transition's
                # exception handler still produces a template scene, so the
                # trending branch degrades to canned narration rather than
                # crashing.
                txt_client = self._episode_client or self._planner

                # ONE LLM call produces both browse + pick scenes (the
                # TRENDING_BROWSE transition prompt emits scenes=2 by
                # contract). produce_trending_pick captures /trending, calls
                # author_transition once, picks the chosen entry, and returns
                # (entry, browse_scene, pick_scene). Verified 2026-05-28:
                # calling author_transition separately HERE and inside
                # produce_trending_pick produced TWO "pick" scenes in the
                # deque (one from each LLM call) AND doubled the compile
                # latency.
                # Issue 3 (2026-05-31): hand the browse scene the STRUCTURED prior
                # verdict (newest ledger entry) so its first sentence bridges from
                # it, instead of leaving the model to infer it from memory prose.
                prior_summary = None
                if self._show_ledger is not None:
                    _recent = self._show_ledger.recent(1)
                    if _recent:
                        prior_summary = _recent[0]
                try:
                    pick_result = await produce_trending_pick(
                        self._preflight_executor, txt_client,
                        memory=self._show_ledger.render() if self._show_ledger else "",
                        chat_messages=chat_messages,
                        # Pass the already-filtered preflight map as the source
                        # of truth. Without this produce_trending_pick recaptured
                        # raw /trending and could re-pick a repo the filter just
                        # excluded (2026-05-30 duplicate-rank-1 bug).
                        trending_map=tm,
                        prior_summary=prior_summary,
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.trending_pick_failed error=%s", str(e)[:160])
                    return
                if pick_result is None:
                    logger.info("autonomous_loop.trending_pick_empty")
                    return
                entry, browse_scene, pick_scene, trending_map_for_grounding = pick_result

                # Build SegmentPlans WITH page-changing cues for browse + pick.
                # The browse scene's early-anchored `navigate`/`back` cue takes
                # the visible browser from the previous repo to /trending; the
                # pick scene's late-anchored `click` cue takes it from /trending
                # to entry.repo_url. Without these the browser never moves and
                # the divergence guard cancels the just-spawned stream (verified
                # live 2026-05-28 — 3 trending compiles in a row dropped 3
                # scenes each because browse/pick were cue-less narration).
                #
                # Pass the captured TrendingMap so the builders can ground the
                # LLM's `cue_intents` ("point at rank three", "highlight the
                # markitdown card") against the entries' stable selectors —
                # without that, the cursor never moved on /trending while the
                # avatar named entries (verified live 2026-05-28; the prompt's
                # CUE DENSITY mandate was being respected by the LLM but the
                # builders silently dropped every emitted cue_intent).
                #
                # Pass the current visible URL so the browse segment can use the
                # browser `back` op when the avatar is returning to /trending
                # from a github repo (preserves the back-button feel — no
                # white-flash reload). Falls back to `navigate` when current
                # URL is not a repo (first trending episode, Google page, etc.).
                # CRITICAL (B): navigate/back to the EXACT board the chosen repo
                # came from — the map's `source_url` (e.g.
                # /trending/go?since=weekly), NOT a hardcoded /trending. The pick's
                # click selector is `href$="/owner/name"`; if the browse lands on a
                # different board the card isn't there and the click misses. Fall
                # back to the period URL only when source_url is absent (older maps).
                trending_url = _browse_board_url(trending_map_for_grounding)
                current_url = self._safe_visible_url()
                trending_browse_segments = (
                    _build_trending_browse_segment(
                        browse_scene, trending_url,
                        trending_map=trending_map_for_grounding,
                        current_url=current_url,
                    ),
                )
                trending_pick_segment = _build_trending_pick_segment(
                    pick_scene, entry.selector,
                    trending_map=trending_map_for_grounding,
                )

                # (`_episode_in_transitions` flag is now set unconditionally
                # below for ALL transition kinds, right before the URL update.)

                # Rebuild source: collapsed callback prepend stays in
                # transition_scenes (queued via _scene_to_segment below);
                # browse + pick segments append directly to the deque after
                # that loop because they need cue-bearing SegmentPlans, not
                # bare Scenes.
                source = _EpisodeSource(
                    transition=source.transition,
                    url=entry.repo_url,
                    submitter=None,
                    chat_request_id=None,
                    nav_scene=None,
                    transition_scenes=source.transition_scenes,
                    prior_summary=None,
                    collapsed_chat_request_ids=source.collapsed_chat_request_ids,
                    bad_url=False,
                )
        else:
            trending_browse_segments = ()
            trending_pick_segment = None

        # §7+§8 — set the transitions flag BEFORE updating _episode_repo_url
        # so the divergence guard is suppressed while the next episode's
        # URL doesn't yet match the visible browser. The flag clears in
        # `_mark_completed` when a pushed scene's projected_url matches
        # _episode_repo_url — i.e., when the navigate/click cue has fired
        # AND the browser has caught up. For SEED bootstrap (no page-change
        # cue), the visible URL already matches the seed URL so divergence
        # would be False anyway; setting the flag is harmless and clears
        # naturally on the first roast scene's completion. Critically: with
        # compile-ahead firing at deque<=1, _episode_repo_url updates while
        # the current episode's last scene is still in queue/playing — the
        # flag is the ONLY thing keeping that last scene alive.
        # Snapshot the PRIOR episode globals so a zero-scene compile (e.g. a
        # non-repo trending pick like a profile/org page → 0 roast scenes) can
        # be fully discarded: we restore these in the stream's finally if no
        # scene streamed, so the global `_episode_repo_url` never points at a
        # repo the audience never saw and the divergence guard can't navigate
        # to it (2026-05-31 social-auto-upload case).
        prev_episode_repo_url = self._episode_repo_url
        prev_episode_submitter = self._episode_submitter
        prev_episode_verdict = self._episode_verdict
        prev_episode_in_transitions = self._episode_in_transitions
        prev_episode_in_transitions_set_at = self._episode_in_transitions_set_at
        self._episode_in_transitions = True
        self._episode_in_transitions_set_at = self._clock()
        # Good repo: stash submitter + URL BEFORE starting the stream so the
        # divergence guard and submitter-attribution work for every scene the
        # stream emits.
        self._episode_repo_url = source.url
        self._episode_submitter = source.submitter
        self._episode_verdict = None  # filled when the Verdict event arrives

        # Per-episode context bound to THIS episode's scenes at enqueue. The
        # global state above is for the divergence guard / now_roasting; the
        # ctx is what each scene's PUSH snapshot reads, so a compile-ahead
        # that overwrites the globals for the NEXT episode can't corrupt a
        # still-queued scene from THIS one (esp. the verdict scene).
        episode_ctx = _EpisodeCtx(repo_url=source.url, submitter=source.submitter)

        # Track every SegmentPlan THIS compile enqueues (transition browse/pick,
        # nav ack, and roast scenes). On a zero-scene outcome we remove the
        # still-unpushed ones so the avatar never navigates/clicks into a repo
        # that produced no roast (the 2026-05-31 social-auto-upload case: the
        # browse+pick were queued before the producer proved the pick was a
        # real repo). See the finally block.
        appended_plans: list[SegmentPlan] = []

        def _append(plan: SegmentPlan) -> None:
            appended_plans.append(plan)
            self._episode_append(plan, episode_ctx)

        # Item 1 (2026-06-01): for viewer-submitted episodes, RECORD the
        # direct visible navigation now but DON'T fire it yet. This runs at
        # compile-ahead time — while the PREVIOUS episode is still roasting —
        # so firing here would yank the visible page mid-roast (the old eager
        # google_visit did exactly that). Instead the navigate fires at the
        # EPISODE-OPEN boundary (the first scene of THIS episode is served),
        # tying the page change to the episode lifecycle. No Google search:
        # the URL is HEAD-validated and the hidden _preflight_executor already
        # captured the page; the google_visit path tripped google.com/sorry
        # captchas and poisoned the visible page (verified live: sagent).
        if (
            source.transition is TransitionKind.GOOGLE_ACK
            and not source.bad_url
            and source.url
        ):
            navs = getattr(self, "_pending_chat_nav", None)
            if navs is None:
                navs = self._pending_chat_nav = {}
            navs[_normalize_url_for_match(source.url)] = source.url
        # Plan 7: streaming compile — reset persist flag per episode.
        self._episode_verdict_persisted = False
        self._episode_stream_complete = False
        self._episode_stream_scene_event = asyncio.Event()
        # now-roasting is published from `_sync_playback_current` when this
        # repo's audio actually starts (2026-06-01, Q2) — NOT here at compile
        # time, which is the NEXT repo (compile-ahead) and showed the wrong
        # repo as "currently roasting" while the prior one was still spoken.

        # §7+§8 — queue prepended transition_scenes (callback ack scene)
        # BEFORE the legacy nav_plan path so the deque order matches the user's
        # expected viewing order.
        any_transition_queued = False
        for scene in source.transition_scenes:
            _append(_scene_to_segment(scene, source.url))
            any_transition_queued = True
        # §7+§8 — append the cue-bearing trending browse + pick segments
        # (only populated when transition is TRENDING_BROWSE).
        for seg in trending_browse_segments:
            _append(seg)
            any_transition_queued = True
        if trending_pick_segment is not None:
            _append(trending_pick_segment)
            any_transition_queued = True
        if any_transition_queued:
            self._episode_stream_scene_event.set()

        # The legacy nav_plan path (chat-ack ScenePlannerResult) — still used
        # by the existing chat tests. Coexists with transition_scenes; in the
        # new selector path, GOOGLE_ACK populates one or the other.
        if nav_plan is not None:
            _append(nav_plan)
            self._episode_stream_scene_event.set()

        # Capture closure state so the task body is independent of any
        # `source` mutation upstream.
        repo_url = source.url
        chat_request_id = source.chat_request_id
        submitter = source.submitter
        collapsed_callback_ids = source.collapsed_chat_request_ids
        # Plan 6: render the cross-episode ledger BEFORE opening the stream
        # so the LLM sees prior episode summaries and picks fresh angles.
        memory = self._render_host_memory()
        producer_stream = self._episode_producer_stream
        chat_queue = self._chat_queue
        first_scene_event = asyncio.Event()
        roast_scene_count = 0
        # Plan 6: accumulate beat titles as scenes arrive so we can record
        # an EpisodeSummary in the stream's `finally` block. Reading from
        # `self._episode_scenes` at finally-time is unreliable — the
        # pusher may have already popped some by then.
        beats_collected: list[str] = []
        # Timing instrumentation — the streaming path's whole reason to
        # exist is "scene 1 ready faster." Capture these and log them.
        stream_started_at = self._clock()
        first_scene_at: float | None = None

        # Stream-open log (paired with episode_stream_done). Operator can
        # diff timestamps in the live log to see capture + first-chunk
        # latency without the debug sink.
        logger.info(
            "autonomous_loop.episode_stream_opened url=%s submitter=%s ack_queued=%s",
            repo_url, submitter, nav_plan is not None,
        )
        self._emit_debug(
            "episode_stream_opened",
            {"url": repo_url, "submitter": submitter, "ack_queued": nav_plan is not None},
        )

        async def _stream_runner() -> None:
            nonlocal roast_scene_count, first_scene_at
            from .episode_author import Verdict as _Verdict  # local import: cycle-safe
            try:
                async for item in producer_stream(
                    repo_url, memory=memory, chat_messages=chat_messages,
                    submitter=submitter,
                ):
                    now = self._clock()
                    if isinstance(item, _Verdict):
                        self._episode_verdict = item
                        # Bind the verdict to THIS episode's ctx too, so a
                        # still-queued verdict scene persists the RIGHT score
                        # even after compile-ahead reset the global verdict.
                        episode_ctx.verdict = item
                        # DURABLE DEDUP (2026-06-01): the score is known NOW —
                        # write the "roasted" ledger row immediately, decoupled
                        # from audio-complete. If playback is interrupted before
                        # the verdict finishes speaking, the repo is still
                        # recorded and won't be re-roasted. The SPOKEN leaderboard
                        # row (repo_scores) is still written later at audio-complete
                        # via `_persist_verdict`, so the on-screen score timing is
                        # unchanged. Best-effort — never blocks the stream.
                        if self._verdict_store is not None and repo_url:
                            try:
                                self._verdict_store.mark_roasted(
                                    repo=_repo_slug_from_url(repo_url),
                                    score=int(getattr(item, "score", 0)),
                                    verdict_line=str(getattr(item, "line", "")),
                                    submitter=submitter,
                                )
                            except Exception as e:  # noqa: BLE001 — dedup write must not break the show
                                logger.warning(
                                    "autonomous_loop.mark_roasted_failed url=%s error=%s",
                                    repo_url, str(e)[:160],
                                )
                        logger.info(
                            "autonomous_loop.episode_stream_verdict_arrived url=%s "
                            "score=%s elapsed_sec=%.2f",
                            repo_url, item.score, now - stream_started_at,
                        )
                        continue
                    # SegmentPlan — append to deque so the pusher can pop it
                    # next cycle.
                    # 2026-06-02: prepend the reading beat before this episode's
                    # FIRST scene — the avatar navigates + visibly reads the page
                    # top before the claim roast. Synthetic (not from the LLM);
                    # shares episode_ctx via _append; the claim's repo-navigate
                    # then no-ops. Opt-in via config.episode_reading_beat.
                    # SKIPPED on chat-submitted episodes (submitter set): the
                    # chat-ack scene already navigated + introduced the repo, so a
                    # reading beat there is redundant AND adds ~6s of latency to a
                    # viewer's request — exactly where we want to stay snappy.
                    if (
                        roast_scene_count == 0
                        and repo_url
                        and not submitter
                        and getattr(self._config, "episode_reading_beat", False)
                    ):
                        _append(self._reading_beat_plan(repo_url))
                    _append(item)
                    roast_scene_count += 1
                    # Plan 6: remember the beat title so the summary records
                    # the full ordered beat list even after the pusher pops
                    # scenes off the deque.
                    beats_collected.append(item.title)
                    elapsed = now - stream_started_at
                    self._episode_stream_scene_event.set()
                    # Per-scene-arrival log — operator sees real-time pacing
                    # without needing the debug sink. The `index` is 1-based
                    # (scene 1 is the first roast scene; ack — if any — is
                    # NOT counted here because it didn't come from the LLM).
                    logger.info(
                        "autonomous_loop.episode_stream_scene_arrived url=%s "
                        "index=%s title=%s cues=%s elapsed_sec=%.2f",
                        repo_url, roast_scene_count, item.title,
                        len(item.cues), elapsed,
                    )
                    self._emit_debug(
                        "episode_stream_scene_arrived",
                        {
                            "url": repo_url,
                            "index": roast_scene_count,
                            "title": item.title,
                            "cues": len(item.cues),
                            "elapsed_sec": round(elapsed, 3),
                        },
                    )
                    if not first_scene_event.is_set():
                        first_scene_at = now
                        # NOTE: do NOT clear `_episode_in_transitions` here.
                        # The LLM stream produces roast scenes FAST (first
                        # scene arrives ~8-10s after compile), but the
                        # browse + pick scenes are still PLAYING — their
                        # navigate + click cues haven't fired yet. Clearing
                        # the flag here re-enables the divergence guard
                        # while the visible browser is still in transition,
                        # which cancels the just-spawned stream (verified
                        # live 2026-05-28: divergence fired 9ms after the
                        # premature flag clear, killed 3 scenes). The flag
                        # is cleared in `_mark_completed` when the pick
                        # segment finishes — by then the click cue has
                        # fired and the browser is on entry.repo_url.
                        # This is THE metric streaming exists to improve.
                        # Log it prominently and as a structured field so
                        # trace tooling can plot it across runs.
                        logger.info(
                            "autonomous_loop.episode_stream_first_scene url=%s "
                            "first_scene_sec=%.2f title=%s",
                            repo_url, elapsed, item.title,
                        )
                        self._emit_debug(
                            "episode_stream_first_scene",
                            {
                                "url": repo_url,
                                "first_scene_sec": round(elapsed, 3),
                                "title": item.title,
                            },
                        )
                        first_scene_event.set()
                        # mark_fired on first scene — the producer worked.
                        if chat_request_id is not None and chat_queue is not None:
                            try:
                                chat_queue.mark_fired(chat_request_id)
                            except Exception as e:  # noqa: BLE001
                                logger.warning(
                                    "autonomous_loop.episode_mark_fired_failed id=%s error=%s",
                                    chat_request_id, str(e)[:160],
                                )
            except asyncio.CancelledError:
                logger.info(
                    "autonomous_loop.episode_stream_cancelled url=%s scenes_so_far=%s "
                    "elapsed_sec=%.2f",
                    repo_url, roast_scene_count, self._clock() - stream_started_at,
                )
                raise
            except Exception as e:  # noqa: BLE001 - stream failure must not crash the loop
                logger.warning(
                    "autonomous_loop.episode_stream_failed url=%s error=%s "
                    "scenes_so_far=%s elapsed_sec=%.2f",
                    repo_url, str(e)[:160], roast_scene_count,
                    self._clock() - stream_started_at,
                )
                self._emit_debug(
                    "episode_stream_failed",
                    {
                        "url": repo_url, "error": str(e)[:160],
                        "scenes": roast_scene_count,
                        "elapsed_sec": round(self._clock() - stream_started_at, 3),
                    },
                )
            finally:
                self._episode_stream_complete = True
                # Wake any waiter that was blocked on "is the next scene
                # coming?" — they must see complete=True and bail out.
                self._episode_stream_scene_event.set()
                first_scene_event.set()
                # §7+§8 — clear the transition flag ONLY when no roast
                # scenes streamed (capture / author / parse failed). On
                # success, the flag must stay until visible URL arrives
                # at `_episode_repo_url` (cleared in `_mark_completed`)
                # OR the safety timeout in `_episode_url_diverged` force-
                # clears it. The earlier "always clear in finally" version
                # fired ~30s into the avatar's ~90s narration, which let
                # the divergence guard drop the pick + early roast scenes
                # before their click cue ever ran (verified live in the
                # 8 episodes of the 08:01-08:16 run: 9 dropped-N events
                # totalling 39 scenes lost). Empty stream + safety
                # timeout together cover the "truly broken" cases.
                if roast_scene_count == 0:
                    # Zero-scene compile (non-repo pick / capture / author /
                    # parse failed). Discard it: restore the PRIOR episode's
                    # global repo state so divergence recovery can't navigate
                    # to a repo that produced nothing — but ONLY if nothing
                    # newer has overwritten the globals since (it shouldn't,
                    # since compile-ahead can't kick while this stream task is
                    # alive). The backlog cap keeps this rare.
                    if self._episode_repo_url == repo_url:
                        self._episode_repo_url = prev_episode_repo_url
                        self._episode_submitter = prev_episode_submitter
                        self._episode_verdict = prev_episode_verdict
                        self._episode_in_transitions = prev_episode_in_transitions
                        self._episode_in_transitions_set_at = prev_episode_in_transitions_set_at
                        # Remove THIS compile's still-queued scenes (the
                        # TRENDING_BROWSE browse/pick + nav ack) so the avatar
                        # never navigates/clicks into the dud repo, and drop
                        # their ctx entries. Only unpushed ones are in the
                        # deque; any already-pushed scene is left alone (and its
                        # ctx was already popped at push).
                        remove_ids = {id(p) for p in appended_plans}
                        dropped_scenes = 0
                        if remove_ids and self._episode_scenes:
                            kept = deque()
                            for s in self._episode_scenes:
                                if id(s) in remove_ids:
                                    self._drop_scene_ctx(s)
                                    dropped_scenes += 1
                                else:
                                    kept.append(s)
                            self._episode_scenes = kept
                        # Also clear a failed scene already popped into the
                        # planner slot (out of the deque, pre-push) — same
                        # dud-repo footgun, slot edition. Under _slot_lock so we
                        # don't race the pusher reading the slot.
                        slot_lock = getattr(self, "_slot_lock", None)
                        if slot_lock is not None:
                            async with slot_lock:
                                dropped_planned = self._discard_planned_slot_if(remove_ids)
                        else:
                            dropped_planned = self._discard_planned_slot_if(remove_ids)
                        logger.info(
                            "autonomous_loop.episode_zero_scene_discarded url=%s restored_repo=%s "
                            "dropped_scenes=%s dropped_planned=%s",
                            repo_url, prev_episode_repo_url or "(none)", dropped_scenes, dropped_planned,
                        )
                    else:
                        # Something newer owns the globals — just clear the
                        # transition flag we set, leave the rest alone.
                        if self._episode_in_transitions:
                            self._episode_in_transitions = False
                            self._episode_in_transitions_set_at = None
                # §7+§8 — mark collapsed callback rows as skipped now that
                # the stream has finished (success OR failure). The rows
                # have been acknowledged via the prepended callback scene;
                # leaving them pending would re-trigger collapse next cycle.
                if collapsed_callback_ids and chat_queue is not None:
                    for row_id in collapsed_callback_ids:
                        try:
                            chat_queue.mark_skipped(row_id, "callback")
                        except Exception as e:  # noqa: BLE001
                            logger.warning(
                                "autonomous_loop.callback_mark_skipped_failed id=%s error=%s",
                                row_id, str(e)[:160],
                            )
                # Plan 6: record this episode's summary into the cross-
                # episode ledger so the NEXT author call sees it as
                # anti-repeat memory. Only records if a verdict arrived
                # (no verdict ⇒ stream was cancelled or failed mid-flight;
                # an incomplete episode would mislead the next LLM call).
                #
                # KNOWN TIMING GAP (2026-05-31, flagged not fixed): this fires
                # at AUTHORING-complete time, not AIR time. So a compile-ahead'd
                # episode whose scenes are still QUEUED (never spoken) — or the
                # in-flight episode when the run is stopped — still enters the
                # anti-repeat ledger as "covered", and `_durable_roasted_slugs`
                # then excludes a repo the audience never saw. The backlog cap
                # makes this small (≤1 episode ahead, which airs next), so it's
                # left as-is. Smallest safe follow-up: move this record() to
                # `_mark_completed` of the verdict scene (air time), mirroring
                # VerdictStore.record, so only AIRED episodes become memory.
                if self._episode_verdict is not None and roast_scene_count > 0:
                    try:
                        self._show_ledger.record(
                            EpisodeSummary(
                                repo=_repo_slug_from_url(repo_url),
                                score=int(getattr(self._episode_verdict, "score", 0)),
                                verdict_line=str(getattr(self._episode_verdict, "line", "")),
                                beats=tuple(beats_collected),
                                submitter=submitter,
                            )
                        )
                    except Exception as e:  # noqa: BLE001 - ledger must never crash the show
                        logger.warning(
                            "autonomous_loop.episode_ledger_record_failed url=%s error=%s",
                            repo_url, str(e)[:160],
                        )
                total_elapsed = self._clock() - stream_started_at
                first_scene_sec = (
                    first_scene_at - stream_started_at if first_scene_at is not None else None
                )
                logger.info(
                    "autonomous_loop.episode_stream_done url=%s scenes=%s "
                    "verdict=%s first_scene_sec=%s total_elapsed_sec=%.2f",
                    repo_url, roast_scene_count,
                    getattr(self._episode_verdict, "score", None),
                    f"{first_scene_sec:.2f}" if first_scene_sec is not None else "none",
                    total_elapsed,
                )
                self._emit_debug(
                    "episode_stream_done",
                    {
                        "url": repo_url,
                        "scenes": roast_scene_count,
                        "verdict": getattr(self._episode_verdict, "score", None),
                        "first_scene_sec": (
                            round(first_scene_sec, 3) if first_scene_sec is not None else None
                        ),
                        "total_elapsed_sec": round(total_elapsed, 3),
                    },
                )

        self._episode_stream_task = asyncio.create_task(_stream_runner())

        # For seed episodes there is NO nav_plan, so the deque is still
        # empty here. Wait briefly for the first scene so the caller's
        # `_next_episode_scene` has something to pop. Capture + first chunk
        # is usually ~10-15s; 60s is generous and bounds the worst case.
        if nav_plan is None:
            try:
                await asyncio.wait_for(
                    first_scene_event.wait(),
                    timeout=self._episode_stream_first_scene_wait_sec,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "autonomous_loop.episode_stream_first_scene_timeout url=%s",
                    repo_url,
                )
                self._episode_stream_task.cancel()
                try:
                    await self._episode_stream_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._episode_repo_url = ""
                self._episode_stream_complete = True
                return

        logger.info(
            "autonomous_loop.episode_stream_compiled url=%s submitter=%s "
            "ack_queued=%s",
            repo_url, submitter, nav_plan is not None,
        )
        self._emit_debug(
            "episode_stream_compiled",
            {
                "url": repo_url,
                "submitter": submitter,
                "ack_queued": nav_plan is not None,
            },
        )

    def _stream_active(self) -> bool:
        """True when the streaming producer's background task is still
        running (i.e., more scenes may still arrive). Used by
        `_next_episode_scene` to choose "wait for the next scene" vs
        "compile the next episode."""
        t = self._episode_stream_task
        return t is not None and not t.done()

    def _episode_url_diverged(self) -> bool:
        """True if the visible browser is no longer on the episode's repo.

        v1 episodes don't navigate, so divergence means something external
        moved the page (a stale reactive scene, a chat handoff). When that
        happens we drop the rest of the episode rather than fire its cues on
        the wrong page (Component 4 — the cheap URL-match guard).

        §7+§8 — TRENDING_BROWSE transitions navigate the visible browser
        in stages (prev_repo → /trending → entry.repo_url). The flag
        `_episode_in_transitions` is set while those intermediate scenes
        are pending; when True the URL mismatch is expected and the guard
        must NOT cancel. Cleared on first roast scene OR stream-end so the
        normal divergence semantics resume immediately after."""
        if self._episode_in_transitions:
            # Safety: if a transition cue truly fails (executor crash,
            # browser stuck on a 404), the flag would otherwise stay True
            # forever — the divergence guard would never fire, the planner
            # would never unblock from stale_visible_snapshot. Force-clear
            # after `_episode_transition_max_sec` (90s default — bounded by
            # the typical episode's 110-120s audio length).
            if self._episode_in_transitions_set_at is not None:
                age = self._clock() - self._episode_in_transitions_set_at
                if age >= self._episode_transition_max_sec:
                    logger.warning(
                        "autonomous_loop.episode_transitions_safety_timeout "
                        "age_sec=%.2f max_sec=%.2f",
                        age, self._episode_transition_max_sec,
                    )
                    self._episode_in_transitions = False
                    self._episode_in_transitions_set_at = None
                    # Fall through to the normal divergence check below.
                else:
                    return False
            else:
                return False
        if not self._episode_repo_url:
            return False
        try:
            live = self._safe_visible_url()
        except Exception:  # noqa: BLE001
            return False
        if not live:
            return False
        live_base = live.split("#")[0].rstrip("/")
        repo_base = self._episode_repo_url.split("#")[0].rstrip("/")
        if live_base == repo_base:
            return False
        # 2026-06-01: the avatar opening the repo's OWN source files (blob/tree
        # pages UNDER the same repo) during a code-review scene is EXPECTED, not
        # divergence. Only a jump to a different repo / off-repo page counts.
        if live_base.startswith(repo_base + "/blob/") or live_base.startswith(repo_base + "/tree/"):
            return False
        return True

    async def _next_episode_scene(self) -> ScenePlannerResult | None:
        """Return the next pre-grounded episode scene, or None to fall back to
        the reactive planner.

        Streaming-aware: when an episode stream is in flight and the deque
        is empty, wait briefly for the next scene to arrive instead of
        recompiling. URL divergence triggers a force-navigate recovery
        (was: drop the whole episode) — the visible browser is realigned
        with `_episode_repo_url` and the queued scenes continue. This
        handles the cascade where a transition's click cue never fires
        (e.g. audio stalled before the click anchor word was spoken):
        instead of waiting 90s for the safety timeout and then dropping
        the entire authored episode, we navigate ourselves and keep the
        show moving (verified live 2026-05-29: that cascade lost twenty
        + Lum1104 episodes in one run)."""
        # Cold-start (issue 2): on the FIRST need-a-scene with nothing ready,
        # serve a deterministic cold-open and kick the real episode compile in
        # the background. The opener is push-ready immediately, so the first
        # push lands as soon as the player clock is ready (~10-15s) instead of
        # after ~30s of preflight + capture + authoring. One-time; no storm.
        if (
            not getattr(self, "_cold_open_done", False)
            and not self._episode_scenes
            and not self._stream_active()
            and not self._compile_ahead_running()
            and not getattr(self, "_in_flight", {})
        ):
            self._cold_open_done = True
            self._enqueue_cold_open_scene()
            try:
                self._maybe_kick_compile_ahead(runway_sec=0.0)
            except Exception as e:  # noqa: BLE001 - cold-open must not crash the loop
                logger.warning("autonomous_loop.cold_open_compile_kick_failed error=%s", str(e)[:120])
            seg = self._episode_scenes.popleft()
            return self._wrap_episode_scene(seg)
        if (self._episode_scenes or self._stream_active()) and self._episode_url_diverged():
            target = self._episode_repo_url
            visible = self._safe_visible_url()
            scenes_queued = len(self._episode_scenes)
            # FORWARD-divergence guard (2026-05-31): do NOT navigate the
            # visible browser to the global `target` (`_episode_repo_url`)
            # while any scene that's currently PLAYING or about-to-play belongs
            # to a DIFFERENT repo. `target` may be a compile-ahead'd FUTURE
            # episode; navigating there yanks the screen ahead of the audio
            # (the wrong-repo desync). We check BOTH the queue head AND the
            # in-flight scenes — the original guard only checked the head and
            # missed in-flight VoxCPM scenes still being spoken while the
            # global had moved to train-llm (verified 2026-05-31 01:07).
            norm_target = _normalize_url_for_match(target) if target else ""
            head_repo = ""
            if self._episode_scenes:
                head_repo, _, _ = self._episode_snapshot_for(self._episode_scenes[0])
            inflight_repos = self._inflight_repo_urls()
            mismatched = set()
            if head_repo and norm_target and _normalize_url_for_match(head_repo) != norm_target:
                mismatched.add(head_repo)
            for r in inflight_repos:
                if norm_target and _normalize_url_for_match(r) != norm_target:
                    mismatched.add(r)
            forward_divergence = bool(target) and bool(mismatched)
            executor = getattr(self, "_executor", None)
            browse_pending = self._browsing_trending_with_pending_pick()
            if self._transition_navigation_pending():
                # Fix 1 (2026-05-31): a browse/pick transition is still queued or
                # in-flight — its own cues will navigate old-repo -> /trending ->
                # new-repo. Do NOT force-navigate to the target here (that caused
                # the Hermes -> train-llm -> /trending -> train-llm flash while
                # visible was still the OLD repo). Lifecycle-gated regardless of
                # the current visible URL; recovery is a last resort only after
                # no pending transition navigation remains.
                logger.warning(
                    "autonomous_loop.divergence_transition_pending_suppressed "
                    "target=%s visible=%s queued=%s",
                    target, visible, scenes_queued,
                )
                self._emit_debug(
                    "divergence_transition_pending_suppressed",
                    {"target": target, "visible": visible, "queued": scenes_queued},
                )
                # fall through to serve the head scene; the browse/pick cues run
                # when their audio is reached.
            elif browse_pending:
                # Issue 2 (2026-05-31): on /trending with the pick's click still
                # pending — do NOT force-navigate to the repo (that's the
                # teleport-not-browse yank). Let the click land naturally; serve
                # the head text now (its cues are anchored to audio that plays
                # AFTER the click). Lifecycle-gated, not the 45s wall-clock.
                logger.warning(
                    "autonomous_loop.divergence_browse_pending_suppressed "
                    "target=%s visible=%s queued=%s",
                    target, visible, scenes_queued,
                )
                self._emit_debug(
                    "divergence_browse_pending_suppressed",
                    {"target": target, "visible": visible, "queued": scenes_queued},
                )
                # fall through to serve the head scene; the pick click fires when
                # its audio is reached, then the browser is on the repo.
            elif forward_divergence:
                logger.warning(
                    "autonomous_loop.divergence_inflight_suppressed "
                    "target=%s visible=%s head_repo=%s inflight_repos=%s queued=%s",
                    target, visible, head_repo or "(none)", sorted(inflight_repos), scenes_queued,
                )
                self._emit_debug(
                    "divergence_inflight_suppressed",
                    {"target": target, "visible": visible, "head_repo": head_repo,
                     "inflight_repos": sorted(inflight_repos), "queued": scenes_queued},
                )
                # fall through to serve the head (current-episode) scene; the
                # old in-flight scenes keep the screen where the audio is.
            elif target and executor is not None:
                # Recovery path: navigate to the expected URL ourselves.
                # The visible browser will then match _episode_repo_url
                # so subsequent divergence checks pass, and the queued
                # scenes can continue serving on the right page.
                logger.warning(
                    "autonomous_loop.episode_url_divergence_recovering "
                    "expected=%s visible=%s scenes_queued=%s",
                    target, visible, scenes_queued,
                )
                self._emit_debug(
                    "episode_url_divergence_recovering",
                    {"expected": target, "visible": visible,
                     "scenes_queued": scenes_queued},
                )
                try:
                    await executor.execute(
                        BrowserCue(op="navigate", target=target)
                    )
                except Exception as e:  # noqa: BLE001
                    # Navigation failed (network error, unreachable, etc.) —
                    # falling back to the old drop-everything behavior is
                    # the only safe choice. Logging the failure so the
                    # next operator can grep for it.
                    dropped = len(self._episode_scenes)
                    for _s in self._episode_scenes:
                        self._drop_scene_ctx(_s)
                    self._episode_scenes.clear()
                    self._episode_repo_url = ""
                    if self._stream_active():
                        self._episode_stream_task.cancel()
                    logger.warning(
                        "autonomous_loop.episode_url_diverged_recovery_failed "
                        "error=%s dropped=%s",
                        str(e)[:160], dropped,
                    )
                    self._emit_debug(
                        "episode_url_diverged",
                        {"dropped": dropped, "recovery_error": str(e)[:160]},
                    )
                    return None
                # Navigation succeeded — fall through to serve the next
                # queued scene. The visible URL now matches the expected
                # repo URL, so the divergence check on the next iteration
                # of this method (called once per scene) will pass.
                logger.info(
                    "autonomous_loop.episode_url_divergence_recovered "
                    "visible=%s scenes_remaining=%s",
                    self._safe_visible_url(), scenes_queued,
                )
                self._emit_debug(
                    "episode_url_divergence_recovered",
                    {"visible": self._safe_visible_url(),
                     "scenes_remaining": scenes_queued},
                )
            else:
                # No executor or no target — can't recover, drop as before.
                dropped = len(self._episode_scenes)
                for _s in self._episode_scenes:
                    self._drop_scene_ctx(_s)
                self._episode_scenes.clear()
                self._episode_repo_url = ""
                if self._stream_active():
                    self._episode_stream_task.cancel()
                logger.info("autonomous_loop.episode_url_diverged dropped=%s", dropped)
                self._emit_debug("episode_url_diverged", {"dropped": dropped})
                return None
        if not self._episode_scenes and (self._stream_active() or self._compile_ahead_running()):
            # A scene is in flight — OR a compile-ahead is mid-flight (its
            # inner stream task doesn't exist yet, e.g. still awaiting
            # produce_trending_pick). Wait for the scene event instead of
            # churning back to reactive. Default 12s leaves headroom for
            # single-scene generation (~5-8s); the in-flight compile/stream
            # task keeps running in the background on timeout so the next
            # call picks up whatever it produced. Wait window configurable.
            self._episode_stream_scene_event.clear()
            try:
                await asyncio.wait_for(
                    self._episode_stream_scene_event.wait(),
                    timeout=self._episode_stream_scene_wait_sec,
                )
            except asyncio.TimeoutError:
                # Startup grace (2026-06-01): on the FIRST episode the buffer
                # isn't filled yet (capture+author+source-select run cold), so a
                # one-off wait timeout is expected, not a problem — log it at INFO.
                # A starve AFTER scenes have completed is a real WARNING.
                cold_start = getattr(getattr(self, "_state", None), "scenes_completed", 0) == 0
                logger.log(
                    logging.INFO if cold_start else logging.WARNING,
                    "autonomous_loop.episode_stream_starved url=%s cold_start=%s",
                    self._episode_repo_url, cold_start,
                )
        if not self._episode_scenes and not self._compile_ahead_running():
            # No active stream AND no compile-ahead in flight — compile the
            # next episode directly. Guarding on `_compile_ahead_running()`
            # prevents a SECOND source-selection/compile racing the one
            # compile-ahead already kicked (the two would double-select and
            # queue duplicate/standby scenes). If compile-ahead is still
            # running here, we leave the deque empty for this tick; the next
            # call serves whatever it queued.
            await self._compile_next_episode()
        if not self._episode_scenes:
            if self._compile_ahead_running():
                # Compile-ahead is still authoring the next episode (slow LLM
                # call) and may have ALREADY set the next episode's globals.
                # Stay DETERMINISTIC on the episode path — emit a standby
                # scene instead of returning None (which would fall through to
                # reactive). clear_episode_state=False so we don't clobber the
                # globals compile-ahead set; the repo-less standby ctx keeps
                # the standby scene itself repo-less. Next call serves the
                # real episode once compile-ahead queues it.
                self._enqueue_standby_scene(clear_episode_state=False)
            else:
                return None
        seg = self._episode_scenes.popleft()
        # Log the scene's OWN repo (from its bound ctx) alongside the global
        # `_episode_repo_url`. A mismatch means the global has run ahead of
        # what's actually playing (compile-ahead lead) — makes the wrong-repo
        # desync obvious at a glance next time.
        seg_repo, _, _ = self._episode_snapshot_for(seg)
        # NOTE (2026-06-01, Q5): the pending chat-nav is NO LONGER fired here at
        # serve/push — that ran ~50s ahead of playback (the prior episode was
        # still being spoken). It now fires from `_sync_playback_current` when
        # this repo's scene reaches the front of the in-flight speech queue
        # (its audio actually starts).
        logger.info(
            "autonomous_loop.episode_scene_served title=%s scene_repo=%s global_repo=%s cues=%s remaining=%s",
            seg.title, seg_repo, self._episode_repo_url, len(seg.cues), len(self._episode_scenes),
        )
        self._emit_debug(
            "episode_scene_served",
            {"title": seg.title, "scene_repo": seg_repo, "global_repo": self._episode_repo_url,
             "cues": len(seg.cues), "remaining": len(self._episode_scenes)},
        )
        # Plan 7 — verdict persist lifecycle (revised 2026-05-28):
        # the persist call has moved to `_mark_completed` (audio actually
        # delivered) instead of here (audio just queued). Live measurement
        # of the 09:20 ruff verdict showed the leaderboard row appeared
        # ~45s BEFORE the avatar spoke the score, because serve-time fires
        # while ~3 scenes are still buffered ahead in HeyGen's queue.
        # _mark_completed fires when the verdict scene's browser cues have
        # been observed — roughly synced to the spoken score (the last
        # cue is usually anchored on the score word). As a bonus, this
        # also correctly skips cut-short episodes: if URL divergence
        # drops the verdict scene before completion, _mark_completed
        # never fires for it, so no premature leaderboard row.
        return self._wrap_episode_scene(seg)

    def _persist_episode_verdict(self, pushed: "_PushedScene | None" = None) -> None:
        """Write the episode's verdict to the durable store backing the
        leaderboard overlay. Best-effort + idempotent: a DB hiccup must
        never break the show. Skipped when no store is wired, no verdict
        has arrived yet, the verdict was already persisted for this
        episode, or there's no repo URL to key on.

        When `pushed` is supplied, reads verdict/repo/submitter from the
        SCENE'S SNAPSHOT (captured at push time) rather than the loop's
        current global state. This is what scene_completed should pass
        in — otherwise a compile-ahead reset of `_episode_verdict` can
        cause the persist to write the WRONG episode's data on this
        scene's completion (verified live 2026-05-28: ruff verdict
        scene completed at 23:36:12 with crawl4ai's score/repo in
        global state, wrote crawl4ai/48 on ruff's trigger).

        When `pushed` is None (legacy callers, or no snapshot available),
        falls back to the loop's current state."""
        if pushed is not None:
            # Prefer the snapshot. Fall back to the loop's current state
            # when the snapshot is unset — happens in tests that build
            # _PushedScene without snapshot fields, and as a safety net
            # if a scene was created before the snapshot mechanism existed.
            if pushed.episode_ctx is not None:
                # ctx present → it is THIS episode's authoritative identity,
                # even when submitter is None (autonomous/trending episodes
                # have no submitter). The global state may already belong to
                # the NEXT episode after a compile-ahead, so it must NOT be a
                # fallback here — doing so would attribute an autonomous
                # episode to the next viewer-submitted one. The verdict is
                # read from the live ctx too: the verdict scene can be pushed
                # before the stream yields the Verdict object (snapshot froze
                # None), but by completion `ctx.verdict` is populated.
                repo_url = pushed.episode_ctx.repo_url or pushed.episode_repo_url_snapshot
                submitter = pushed.episode_ctx.submitter
                verdict = pushed.episode_ctx.verdict or pushed.episode_verdict_snapshot
            else:
                verdict = pushed.episode_verdict_snapshot or self._episode_verdict
                repo_url = pushed.episode_repo_url_snapshot or self._episode_repo_url
                submitter = (
                    pushed.episode_submitter_snapshot
                    if pushed.episode_submitter_snapshot is not None
                    else self._episode_submitter
                )
            seg_id = pushed.segment_id
        else:
            verdict = self._episode_verdict
            repo_url = self._episode_repo_url
            submitter = self._episode_submitter
            seg_id = None
        if (
            self._verdict_store is None
            or verdict is None
            or not repo_url
        ):
            return
        # Idempotency: per-segment for snapshot-based callers (a verdict
        # scene completes at most once per segment_id); fall back to the
        # per-episode flag for legacy callers. Defensive: tests build
        # AutonomousLoop via __new__ which skips __init__, so the set
        # attribute may be absent — getattr returns an empty set then.
        persisted_seg_ids: set[str] = getattr(self, "_persisted_verdict_segment_ids", set())
        if seg_id is not None:
            if seg_id in persisted_seg_ids:
                return
        elif self._episode_verdict_persisted:
            return
        try:
            ok = self._verdict_store.record(
                repo=_repo_slug_from_url(repo_url),
                score=int(getattr(verdict, "score", 0)),
                verdict_line=str(getattr(verdict, "line", "")),
                submitter=submitter,
            )
            if seg_id is not None:
                # Defensive: __new__-bypassing tests may not have initialized this set.
                if not hasattr(self, "_persisted_verdict_segment_ids"):
                    self._persisted_verdict_segment_ids = set()
                self._persisted_verdict_segment_ids.add(seg_id)
            self._episode_verdict_persisted = True
            # Score-stamp reveal (2026-06-01): same instant as the leaderboard
            # persist — i.e. just as the avatar lands the number — so the OBS
            # overlay slams the verdict card in on the spoken score. reveal_id =
            # the verdict segment_id (unique per verdict) so it fires once.
            _reveal_path = getattr(self, "_score_reveal_state_path", None)
            if _reveal_path is not None:
                try:
                    from .now_roasting_store import publish_score_reveal
                    publish_score_reveal(
                        _reveal_path,
                        reveal_id=str(seg_id or f"{_repo_slug_from_url(repo_url)}:{int(getattr(verdict, 'score', 0))}"),
                        repo=_repo_slug_from_url(repo_url),
                        score=int(getattr(verdict, "score", 0)),
                    )
                except Exception as e:  # noqa: BLE001 — overlay state is a side-effect
                    logger.warning("autonomous_loop.score_reveal_publish_failed err=%s", str(e)[:120])
            _conversation = getattr(self, "_show_conversation", None)
            if _conversation is not None:
                try:
                    _conversation.append_verdict(
                        repo_url=repo_url,
                        repo_slug=_repo_slug_from_url(repo_url),
                        score=int(getattr(verdict, "score", 0)),
                        verdict_line=str(getattr(verdict, "line", "")),
                        submitter=submitter,
                    )
                except Exception as e:  # noqa: BLE001 - conversation log must not crash
                    logger.warning("show_conversation.verdict_failed err=%s", str(e)[:120])
            logger.info(
                "autonomous_loop.verdict_persisted repo=%s score=%s submitter=%s ok=%s",
                _repo_slug_from_url(repo_url),
                getattr(verdict, "score", None),
                submitter,
                ok,
            )
        except Exception as e:  # noqa: BLE001 — persistence must never crash the show
            logger.warning(
                "autonomous_loop.verdict_persist_failed repo=%s error=%s",
                self._episode_repo_url, str(e)[:160],
            )

    def _wrap_episode_scene(self, seg: SegmentPlan) -> ScenePlannerResult:
        # Use the scene's OWN episode repo URL (bound at enqueue) so a
        # leftover previous-episode scene isn't wrapped against the next
        # episode's URL after a compile-ahead.
        _repo_url, _, _ = self._episode_snapshot_for(seg)
        request = BrowserSceneRequest(
            url=_repo_url,
            topic=seg.title,
            fallback_url=self._config.fallback_url,
            source_label="episode",
        )
        return ScenePlannerResult(
            request=request,
            plan=seg,
            raw_response="",
            used_fallback=False,
            scene_attempt_count=1,
        )

    def _has_ready_episode_scene(self) -> bool:
        """True when a pre-grounded episode scene is queued and can be served
        WITHOUT a fresh visible snapshot.

        The stale-visible guard in the planner worker exists to keep REACTIVE
        planning off a page that's mid-navigation. But scenes already sitting
        in `_episode_scenes` were authored AND grounded earlier — serving the
        head pops it and wraps it (no `executor.snapshot()`), and during a
        transition the divergence check is suppressed so no navigation fires
        either. So a dirty visible browser (a transition click/back still
        in-flight) must not hold these scenes: the text can reach HeyGen now,
        and the scene's browser cues fire later when the audio reaches them.
        """
        return bool(getattr(self._config, "episode_mode", False)) and bool(
            self._episode_scenes
        )

    async def _plan_one_scene(self) -> ScenePlannerResult:
        # Episode v2: serve a pre-grounded episode scene if available.
        # On None (no episode / failure / divergence) fall through to the
        # reactive path below — which is the episode mode's safety net.
        if self._config.episode_mode and (
            self._episode_producer is not None
            or self._episode_producer_stream is not None
        ):
            episode_scene = await self._next_episode_scene()
            if episode_scene is not None:
                return episode_scene
        used_pending_preflight = False
        page_screenshot: bytes | None = None
        if self._pending_preflight_page is not None:
            page = self._pending_preflight_page
            page_screenshot = self._pending_preflight_screenshot
            scout_hint = self._pending_preflight_hint
            used_pending_preflight = True
        else:
            page = await self._executor.snapshot()
            scout_hint = ""
        memory = self._latest_memory or _seed_prompt_memory(self._config)
        if used_pending_preflight:
            pass
        elif self._skip_next_scout_once:
            self._skip_next_scout_once = False
            scout_hint = _scout_hint(page.url, topic=page.title or page.url)
        elif self._config.two_phase_planning:
            scout_scene, page, scout_hint = await self._maybe_scout_page(page=page, memory=memory)
            if scout_scene is not None:
                return scout_scene

        if self._config.vision_enabled and page_screenshot is None and not used_pending_preflight:
            try:
                page_screenshot = await self._executor.screenshot_bytes(full_page=False, jpeg_quality=70)
            except Exception as e:  # noqa: BLE001 - vision is optional; text fallback is fine
                logger.warning("autonomous_loop.vision_screenshot_failed", extra={"error": str(e)})
        context = ScenePlannerContext(
            page=page,
            fallback_url=self._config.fallback_url,
            memory=memory,
            show_goal=self._config.show_goal,
            recently_visited_urls=tuple(self._recently_visited),
            chat_summary=scout_hint or None,
            page_screenshot=page_screenshot,
            screenshot_mime="image/jpeg",
            show_state=self._show_state,
            recent_spoken_texts=tuple(self._recent_spoken_texts),
            locked_hosts=tuple(sorted(self._config.locked_hosts)),
        )
        result = await self._planner.plan_next_scene(context)
        if used_pending_preflight:
            self._pending_preflight_page = None
            self._pending_preflight_screenshot = None
            self._pending_preflight_hint = ""
        return result

    async def _maybe_scout_page(
        self,
        *,
        page: PageSnapshot,
        memory: PromptMemory,
    ) -> tuple[ScenePlannerResult | None, PageSnapshot, str]:
        scout_fn = getattr(self._planner, "scout_next_page", None)
        if scout_fn is None:
            return None, page, ""
        context = ScenePlannerContext(
            page=page,
            fallback_url=self._config.fallback_url,
            memory=memory,
            show_goal=self._config.show_goal,
            recently_visited_urls=tuple(self._recently_visited),
            locked_hosts=tuple(sorted(self._config.locked_hosts)),
        )
        try:
            scout = await scout_fn(context)
        except Exception as e:  # noqa: BLE001 - scouting is advisory
            logger.warning("autonomous_loop.scout_failed", extra={"error": str(e)})
            return None, page, ""
        target_url = str(getattr(scout, "url", "") or "").strip()
        if not target_url or target_url.rstrip("/") == page.url.rstrip("/"):
            topic = str(getattr(scout, "topic", "") or page.title or page.url).strip()
            return None, page, _scout_hint(page.url, topic=topic)

        # 3d-3: README-on-root rewrite. If the scout chose the README
        # blob URL of the current repo, drop the scout choice and let
        # the primary planner author from the current page — the
        # README is already rendered INLINE below the file tree;
        # navigating to /blob/main/README.md is the same content with
        # different chrome, NOT new evidence. Must run BEFORE the
        # visible-link rewrite below, otherwise we'd "fix" a navigate
        # into a click on the README.md file-tree entry, which is
        # still wrong (it leaves the inline view).
        if _is_readme_blob_of_current_repo(page.url, target_url):
            logger.info(
                "autonomous_loop.scout_readme_on_root_skipped",
                extra={"current_url": page.url, "scout_url": target_url},
            )
            topic = str(getattr(scout, "topic", "") or page.title or page.url).strip()
            return None, page, _scout_hint(
                page.url,
                topic=topic + " (inline README already on the page; scroll to it)",
            )

        # 3d-1: host lock. Reject scout URLs outside the lock BEFORE
        # the shadow preflight runs (preflight would otherwise load a
        # non-locked URL in the shadow browser, wasting a request).
        # Empty locked_hosts = no constraint (legacy).
        if self._config.locked_hosts and not host_matches_set(target_url, self._config.locked_hosts):
            logger.info(
                "autonomous_loop.scout_outside_host_lock_skipped",
                extra={
                    "scout_url": target_url,
                    "locked_hosts": sorted(self._config.locked_hosts),
                },
            )
            topic = str(getattr(scout, "topic", "") or page.title or page.url).strip()
            return None, page, _scout_hint(
                page.url,
                topic=topic + " (target outside host lock; staying on current page)",
            )

        if self._config.scout_navigation_mode == "shadow_preflight":
            topic = str(getattr(scout, "topic", "") or target_url).strip()
            if await self._preflight_target(target_url=target_url, topic=topic):
                logger.info(
                    "autonomous_loop.scout_preflight_observed",
                    extra={"url": target_url, "topic": topic},
                )
                return self._build_rotating_scout_handoff(
                    current_page=page,
                    target_url=target_url,
                    topic=topic,
                    source_label=str(getattr(scout, "source_label", "") or "scout"),
                    raw_response=str(getattr(scout, "raw_response", "") or "scout_handoff"),
                ), page, _scout_hint(target_url, topic=topic)

        if self._config.scout_navigation_mode != "immediate_observe":
            topic = str(getattr(scout, "topic", "") or target_url).strip()
            logger.info(
                "autonomous_loop.scout_handoff_planned",
                extra={"url": target_url, "topic": topic},
            )
            return self._build_rotating_scout_handoff(
                current_page=page,
                target_url=target_url,
                topic=topic,
                source_label=str(getattr(scout, "source_label", "") or "scout"),
                raw_response=str(getattr(scout, "raw_response", "") or "scout_handoff"),
            ), page, _scout_hint(target_url, topic=topic)

        try:
            await self._executor.execute(BrowserCue(op="navigate", target=target_url))
            observed = await self._executor.snapshot()
        except Exception as e:  # noqa: BLE001 - failed scout should not kill planning
            logger.warning(
                "autonomous_loop.scout_navigation_failed",
                extra={"url": target_url, "error": str(e)},
            )
            return None, page, ""
        topic = str(getattr(scout, "topic", "") or observed.title or observed.url).strip()
        logger.info(
            "autonomous_loop.scout_observed",
            extra={"url": observed.url, "topic": topic},
        )
        return None, observed, _scout_hint(observed.url, topic=topic)

    async def _preflight_target(self, *, target_url: str, topic: str) -> bool:
        if self._preflight_executor is None:
            return False
        try:
            await self._preflight_executor.execute(BrowserCue(op="navigate", target=target_url))
            observed = await self._preflight_executor.snapshot()
            screenshot = None
            if self._config.vision_enabled:
                screenshot = await self._preflight_executor.screenshot_bytes(full_page=False, jpeg_quality=70)
        except Exception as e:  # noqa: BLE001 - preflight is an optimization; timed handoff is the fallback
            logger.warning(
                "autonomous_loop.scout_preflight_failed",
                extra={"url": target_url, "error": str(e)},
            )
            return False
        self._pending_preflight_page = observed
        self._pending_preflight_screenshot = screenshot
        self._pending_preflight_hint = _preflight_hint(observed.url, topic=topic)
        return True

    def _effective_runway(self, status) -> "tuple[float, str]":
        """The runway the pusher gate should TRUST.

        Two signals: the player-clock runway (cumulative − video.currentTime =
        the REAL buffered audio) and the wall-derived producer estimate
        (cumulative − wall_elapsed = what the buffer WOULD be at perfect
        real-time playback). They diverge by the accumulated playback lag
        (wall_elapsed − currentTime).

        We TRUST the player clock — it's the true buffer — and only fall back to
        the producer estimate when the player clock is actually UNRELIABLE
        (currentTime frozen ≥ _PLAYER_STALL_FROZEN_SEC, or no fresh anchor; see
        `_player_clock_stalled`):
          - Frozen/stale player clock OVERSTATES (cumulative − frozen currentTime
            stays high) — verified live 2026-05-31: gate read 54.6s while the
            real buffer was ~17s and the producer estimate was 4.39s. There the
            producer estimate is the safe drain signal → use it (anti-starve).
          - But a RELIABLE, advancing player clock that merely lags real-time is
            the accurate buffer; the producer estimate then reads falsely LOW
            (the lag artifact), and trusting it OVER-pushes — the buffer balloons
            toward the cap whenever the avatar runs behind real-time (verified
            live 2026-06-02: player clock climbed 32→47s while the producer
            estimate stayed pinned ~30 and the gate kept force-feeding). So when
            the clock is advancing, the player clock wins even if the producer
            estimate is lower.

        (2026-06-02: reverses the prior unconditional min(), which fired in BOTH
        directions — it caught the freeze-overstate case but ALSO force-fed on
        the lag-understate case, which is the overshoot above.) Returns
        (effective_runway_sec, source). Falls back to the gate runway when the
        producer estimate is absent (older M1 / pre-streaming).

        SUPERSEDED 2026-06-04 (#2 word_end backlog gate): M1's runway_sec IS the
        trusted signal now — player-backlog B (latest_word_end − currentTime) when
        words are fresh, else a CEILING-clamped wall estimate under the
        words-stale fuse. The min(player-clock, producer-estimate) /
        _player_clock_stalled combiner below is RETIRED: B does not overstate
        during a stall (it stays accurately high → hold), so there is nothing to
        correct here — trust runway_sec directly. (`_player_clock_stalled` is kept;
        the `above_cap` guard in `_wait_until_runway_low` still uses it.)
        See docs/word-end-backlog-gate-spec.md §4d."""
        pp = getattr(status, "producer_payload", {}) or {}
        gate_runway = float(status.snapshot.heygen_runway_sec)
        return gate_runway, (pp.get("runway_clock_source") or "producer_estimate")

    def _player_clock_stalled(self, status) -> bool:
        """True when the player is NOT advancing — a genuine stall, distinct
        from HeyGen's normal decode-ahead (a few seconds of decoded buffer while
        currentTime advances steadily).

        Signals: `player_clock_ready is False` (no fresh anchor — stale/missing),
        OR `player_clock_current_time_sec` frozen for >= `_PLAYER_STALL_FROZEN_SEC`
        of wall time. Defaults to NOT stalled when uncertain (no currentTime, no
        prior sample) so the real-buffer override stays dormant and can't
        re-introduce the unbounded push. Stateful across the gate's 0.5s polls;
        robust to irregular sampling because it tracks the wall time at which
        currentTime LAST advanced, not a fixed-interval delta."""
        pp = getattr(status, "producer_payload", {}) or {}
        if pp.get("player_clock_ready") is False:
            return True
        ct = pp.get("player_clock_current_time_sec")
        if isinstance(ct, bool) or not isinstance(ct, (int, float)):
            return False  # unknown → assume healthy (keep override dormant)
        now = self._clock()
        last_ct = getattr(self, "_last_pc_ct_sec", None)
        if last_ct is None or float(ct) > last_ct + _CT_ADVANCE_EPS:
            # currentTime advanced (or first sample) → record progress.
            self._last_pc_ct_sec = float(ct)
            self._last_pc_advance_wall = now
            return False
        last_advance = getattr(self, "_last_pc_advance_wall", None)
        if last_advance is None:
            self._last_pc_advance_wall = now
            return False
        return (now - last_advance) >= _PLAYER_STALL_FROZEN_SEC

    def _log_runway_signals(self, event: str, status, *, effective=None, effective_source=None) -> None:
        """Surface ALL runway signals side by side (Finding 3 audit + 2026-05-31
        effective-runway fix).

        `gate_runway_sec` is the player-clock runway (overstates during HLS
        stalls / after a currentTime reset). `producer_estimate_sec` is the
        wall-derived estimate that drains in real time. `effective_runway_sec`
        is the min() of the two — what the gate now actually keys off — and
        `effective_runway_source` says which one bound."""
        pp = getattr(status, "producer_payload", {}) or {}
        if effective is None:
            effective, effective_source = self._effective_runway(status)
        payload = {
            "gate_runway_sec": round(status.snapshot.heygen_runway_sec, 2),
            "producer_estimate_sec": pp.get("producer_estimated_runway_sec"),
            "effective_runway_sec": round(float(effective), 2),
            "effective_runway_source": effective_source,
            "clock_source": pp.get("runway_clock_source"),
            "player_clock_ready": pp.get("player_clock_ready"),
            "player_clock_age_ms": pp.get("player_clock_age_ms"),
            "threshold_sec": self._config.heygen_push_below_sec,
        }
        logger.info(
            "autonomous_loop.%s gate_runway_sec=%.1f producer_estimate_sec=%s "
            "effective_runway_sec=%.1f effective_runway_source=%s "
            "clock_source=%s player_clock_ready=%s threshold_sec=%.1f",
            event,
            payload["gate_runway_sec"],
            payload["producer_estimate_sec"],
            payload["effective_runway_sec"],
            payload["effective_runway_source"],
            payload["clock_source"],
            payload["player_clock_ready"],
            payload["threshold_sec"],
        )
        self._emit_debug(event, payload)

    def _note_session_id(self, session_id: str) -> None:
        """Track the live HeyGen session id and re-stamp the durable stores
        when it changes (M1 rotates sessions ~every 50 min; a mid-run change
        here IS the rotation signal from the showrunner's viewpoint)."""
        # getattr, not attribute access: several tests exercise the gate
        # methods on partially-constructed loop objects that skip __init__.
        previous = getattr(self, "_heygen_session_id", None)
        if session_id == previous:
            return
        self._heygen_session_id = session_id
        # getattr-guarded: tests drive the loop with minimal fakes that
        # predate set_session_id (or skip __init__ entirely).
        for sink in (getattr(self, "_event_log", None), getattr(self, "_verdict_store", None)):
            setter = getattr(sink, "set_session_id", None)
            if callable(setter):
                setter(session_id)
        logger.info(
            "autonomous_loop.heygen_session_observed",
            extra={"session_id": session_id, "previous_session_id": previous},
        )

    async def _wait_until_runway_low(self) -> bool:
        wait_started_at = self._clock()
        max_wait_sec = getattr(self._config, "runway_gate_max_wait_sec", 90.0)
        while not self._stop_event.is_set():
            try:
                status = await self._runtime.status()
            except Exception as e:  # noqa: BLE001 - producer hiccups must not crash the loop
                logger.warning("autonomous_loop.runtime_status_failed", extra={"error": str(e)})
                await asyncio.sleep(self._config.push_poll_interval_sec)
                continue
            self._latest_runtime_status = status
            session_id = status.producer_payload.get("session_id")
            if isinstance(session_id, str) and session_id:
                self._note_session_id(session_id)
            if not isinstance(session_id, str) or not session_id:
                logger.info("autonomous_loop.waiting_for_streaming_session")
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                    )
                except asyncio.TimeoutError:
                    continue
                return False
            push_below = self._config.heygen_push_below_sec
            high_water = getattr(self._config, "heygen_target_high_sec", 55.0)
            gate_runway = float(status.snapshot.heygen_runway_sec)
            effective, effective_source = self._effective_runway(status)
            # Low-water: open when the conservative effective runway = min(
            # player-clock, producer-estimate) is at/below the push threshold —
            # feed when EITHER signal says we're getting hungry (anti-starve).
            #
            # High-water (2026-06-02): NEVER open when the player-clock runway —
            # the real buffered audio / true time-to-air — is at/above the cap.
            # This is the missing stop: the gate used to open at gate_runway=78
            # because the producer estimate read ~35, ballooning the buffer to
            # ~94s. (The real_buffer_low override is removed — it was
            # structurally always-on and is what forced the overshoot.)
            #
            # The cap applies ONLY when the player clock is RELIABLE. A reliable
            # runway at/above the cap is genuinely-buffered audio → block. A
            # stale / not-ready / frozen player clock can read high while the
            # real buffer is empty, so we must NOT trust it to cap (that would
            # starve the show) — fall back to the effective-runway low-water,
            # exactly as before this change.
            player_unreliable = self._player_clock_stalled(status)
            # When M1's runway falls back to producer_estimate_fuse (words SSE
            # stale), gate_runway is the fuse clamp (60s) — a fake value that
            # exceeds high_water (55s). Treating that as above_cap blocks ALL
            # pushes permanently and starves HeyGen's TTS pipeline (verified
            # 2026-06-10: both dark spells caused by this chain). When fuse is
            # active we cannot measure real runway, so skip the cap check.
            fuse_active = (
                status.producer_payload.get("runway_clock_source") == "producer_estimate_fuse"
            )
            above_cap = gate_runway >= high_water and not player_unreliable and not fuse_active
            # #2b over-push bound: also withhold when the pushed-but-unspoken
            # backlog is already at the ceiling. B (gate_runway) can't see this
            # backlog (it's HeyGen's TTS'd-ahead, doesn't rise on push), so this
            # is the real "talks-after-kill" cap. When the queue is this deep,
            # HeyGen already HAS the text — a low B means its TTS is behind, and
            # pushing more can't help — so this correctly takes precedence.
            pending_over = self._pending_over_ceiling()
            critical = effective <= push_below and not above_cap and not pending_over
            # Player-clock-not-ready BOOT protection (Fix 3, 2026-05-31): a push
            # while the clock isn't ready is rejected ("player clock not ready")
            # — pre-fix that became a browser-failure standby storm. Wait it out
            # — UNLESS the producer estimate is already low/critical (the real
            # buffer is draining): a stale/switched player clock must NOT starve
            # the producer. Boot (high estimate) still waits; the max_wait
            # timeout escape still applies.
            waited_for_clock = self._clock() - wait_started_at
            if (
                status.producer_payload.get("player_clock_ready") is False
                and not critical
                and waited_for_clock <= max_wait_sec
            ):
                logger.info(
                    "autonomous_loop.waiting_for_player_clock waited_sec=%.1f",
                    waited_for_clock,
                )
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                    )
                except asyncio.TimeoutError:
                    continue
                return False
            if critical:
                # Gate keys off the EFFECTIVE runway = min(player-clock,
                # producer-estimate). The player clock alone overstates during a
                # stall / after a currentTime reset (54.6s while the real buffer
                # was ~17s), which used to make the pusher wait the full 45s
                # before the timeout escape (verified live 2026-05-31). Using
                # min() opens the gate as soon as the wall-derived estimate says
                # the buffer is actually low.
                time_waiting_for_runway = max(0.0, self._clock() - wait_started_at)
                self._state.last_time_waiting_for_runway_sec = round(time_waiting_for_runway, 2)
                # Force past the runtime's OWN low-water gate (which keys off the
                # player-clock runway) only in the [push_below, high_water)
                # window: the player clock reads above push_below but the
                # wall-derived estimate says we're actually low. `critical`
                # already required gate_runway < high_water, so this force can no
                # longer drive the overshoot (the runtime high-water backstop
                # blocks anything at/above the cap regardless). real_buffer_low
                # force removed (2026-06-02). Ordinary low-runway case
                # (gate already <= threshold) needs no force.
                if gate_runway > push_below and effective_source == "producer_estimate":
                    self._force_next_push = True
                self._log_runway_signals(
                    "runway_gate_open", status,
                    effective=effective, effective_source=effective_source,
                )
                return True
            # 2026-05-29: runway-gate timeout escape hatch.
            #
            # The runway calc assumes HeyGen's TTS pipeline is producing
            # audio at roughly real-time pace. When it stalls upstream —
            # the producer still tracks N appends queued, but the actual
            # audio player freezes and no new HLS segments come out — the
            # runway estimate stays high forever and this loop becomes a
            # silent infinite wait. Verified live 2026-05-29: pusher hung
            # for 4+ minutes with runway stuck at 63.67s while the audio
            # was frozen at current_time=231.93s. No error logged. Show
            # just went silent.
            #
            # Escape: if we've been at the gate longer than
            # `runway_gate_max_wait_sec`, force-push anyway and log a
            # WARNING with both numbers so operators can grep for the
            # stall pattern. Worst case we over-commit by one scene
            # (HeyGen will accept it); typical case (this case) we
            # un-stick the show.
            waited_sec = self._clock() - wait_started_at
            if waited_sec > max_wait_sec:
                _pp = status.producer_payload
                _eff, _eff_src = self._effective_runway(status)
                # High-water guard (2026-06-02): the escape force-pushes only when
                # the real buffered audio is BELOW the cap (the "estimate diverged
                # but the buffer is genuinely low" case the escape was built for).
                # When the player-clock runway is AT/ABOVE the cap we're almost
                # certainly in a real stall (currentTime frozen high) — pushing
                # more text can't fill a buffer HeyGen has stopped rendering, and
                # forcing would breach the cap. Log a stall signal (so the soak
                # surfaces it) and let the starvation watchdog / recovery handle
                # it instead of overshooting. Only a session-finalize push is
                # exempt from the cap, and that path doesn't run here. The cap is
                # reliable-clock-only (same as the gate above): a stale/frozen
                # clock reading high still escapes via the normal force below.
                if above_cap:
                    logger.warning(
                        "autonomous_loop.runway_gate_high_water_stall waited_sec=%.1f "
                        "gate_runway_sec=%.1f high_water_sec=%.1f producer_estimate_sec=%s "
                        "player_clock_stalled=%s — NOT forcing (buffer above cap; likely a real stall)",
                        waited_sec, gate_runway, high_water,
                        _pp.get("producer_estimated_runway_sec"),
                        self._player_clock_stalled(status),
                    )
                    self._emit_debug(
                        "runway_gate_high_water_stall",
                        {
                            "waited_sec": round(waited_sec, 2),
                            "gate_runway_sec": round(gate_runway, 2),
                            "high_water_sec": high_water,
                            "player_clock_stalled": self._player_clock_stalled(status),
                        },
                    )
                    self._state.last_time_waiting_for_runway_sec = round(waited_sec, 2)
                    # Return (don't force) so the pusher re-enters the gate — the
                    # buffer is above the cap, so we WAIT for it to drain rather
                    # than overshoot. The pusher's next call restarts the wait;
                    # the moment gate_runway drops below the cap the normal
                    # `critical` path opens it. Bounded re-log: once per max_wait.
                    return False
                logger.warning(
                    "autonomous_loop.runway_gate_timeout waited_sec=%.1f "
                    "gate_runway_sec=%.1f producer_estimate_sec=%s "
                    "effective_runway_sec=%.1f effective_runway_source=%s clock_source=%s "
                    "threshold_sec=%.1f max_wait_sec=%.1f "
                    "— forcing push (HeyGen runway calc likely diverged from reality)",
                    waited_sec,
                    status.snapshot.heygen_runway_sec,
                    _pp.get("producer_estimated_runway_sec"),
                    _eff, _eff_src,
                    _pp.get("runway_clock_source"),
                    self._config.heygen_push_below_sec,
                    max_wait_sec,
                )
                self._emit_debug(
                    "runway_gate_timeout",
                    {
                        "waited_sec": round(waited_sec, 2),
                        "runway_sec": round(status.snapshot.heygen_runway_sec, 2),
                        "producer_estimate_sec": _pp.get("producer_estimated_runway_sec"),
                        "effective_runway_sec": round(float(_eff), 2),
                        "effective_runway_source": _eff_src,
                        "clock_source": _pp.get("runway_clock_source"),
                        "threshold_sec": self._config.heygen_push_below_sec,
                        "max_wait_sec": max_wait_sec,
                    },
                )
                self._state.last_time_waiting_for_runway_sec = round(waited_sec, 2)
                # Signal `_push_committed_segment` (called next by the
                # pusher) to bypass the runtime's runway check AND tell
                # HeyGen to skip its own server-side check. Without this
                # the runtime would re-reject because IT also has a
                # heygen_push_below_sec guard, and we'd be back in the
                # same wait loop one layer deeper.
                self._force_next_push = True
                return True
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                )
            except asyncio.TimeoutError:
                continue
        return False

    def _budget_check(self, started_at: float) -> str | None:
        if (
            self._config.max_scenes is not None
            and self._max_scene_goal_reached()
        ):
            return "max_scenes_reached"
        if (
            self._config.timeout_sec is not None
            and (self._clock() - started_at) >= self._config.timeout_sec
        ):
            return "timeout_reached"
        return None

    def _scene_push_budget_exhausted(self) -> bool:
        # Throttle is the in-flight COUNT cap (+ runway gate in the
        # pusher), NOT "wait for the prior page-changing cue to fire".
        #
        # History (2026-05-26 timing trace): the old gate here was
        #   `if any(scene.blocks_additional_push ...): return True`
        # which withheld pushing scene N+1 until scene N's navigate/click
        # cue actually fired in the browser. That cue fires LATE — it's
        # bound to a word near the end of N's narration, and N's audio
        # doesn't even start until the ~48s seed_text drains. Result:
        # scene N+1 sat fully-authored for ~34s while the audio buffer
        # drained to zero → stall. (Scene 0002 was ready at t=29s,
        # runway already below the gate, but didn't push until t=63.86s
        # — 4.7s after scene 0001's click finally fired at t=59.1s.)
        #
        # Why dropping the block is SAFE: scene N+1's cues are bound to
        # N+1's words, which the avatar speaks AFTER scene N's entire
        # audio (audio is sequential). Scene N's navigation is bound to
        # a word inside N. So N's navigation always fires before N+1's
        # cues, regardless of when N+1's TEXT is pushed. The block was
        # redundant with the word-timestamp ordering. If N's navigation
        # fails outright, N+1's cues fail cleanly (point/highlight on a
        # missing target is a no-op, not a wrong action).
        #
        # The runway gate (pusher's _wait_until_runway_low) still bounds
        # queue depth; the in-flight count still bounds scene fan-out.
        if len(self._in_flight) >= max(1, self._config.max_in_flight_scenes):
            return True
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        )

    def _pending_speech_sec(self, now: float) -> float:
        """Estimated seconds of pushed-but-not-yet-spoken speech across the
        in-flight set — i.e. how long the avatar would keep talking if we stopped
        pushing right now (the "talks-after-kill" backlog). This is the over-push
        bound the runway B cannot provide: B is HeyGen's TTS'd-ahead position and
        does not rise when we push, so it never hits the high-water; this DOES.

        Per-scene drain (no whole-run drift):
          • Cue fired (`first_observed_at`) → speech really reached it; drain its
            REMAINING from that real signal.
          • No cue yet → it has NOT started speaking. The v1 bug counted these
            from `pushed_at`, so a freshly-pushed scene "drained" in `est` seconds
            even though, behind a backlog, it won't START for tens of seconds —
            the cap never engaged and we over-pushed to ~45-85s (kill-test:
            avatar spoke ~45s after kill). FIX: a no-cue scene won't FINISH until
            ~`pushed_at + runway_at_push + est`, so count it (capped at full est)
            until then. A just-pushed scene reads as fully pending → the cap
            engages on a burst → and it self-drains by its finish estimate, so a
            spoken-but-cue-less scene never lingers as a phantom backlog (no
            dead-air). Bounded set ⇒ no whole-run drift."""
        total = 0.0
        for s in getattr(self, "_in_flight", {}).values():
            est = float(getattr(s, "estimated_speech_sec", 0.0) or 0.0)
            if est <= 0.0:
                continue
            first = getattr(s, "first_observed_at", None)
            if first is not None:
                remaining = est - (now - float(first))
            else:
                backlog = max(0.0, float(getattr(s, "runway_at_push_sec", 0.0) or 0.0))
                remaining = min(est, (s.pushed_at + backlog + est) - now)
            if remaining > 0.0:
                total += remaining
        return total

    def _pending_over_ceiling(self) -> bool:
        """True when the pushed-but-unspoken backlog is at/above the ceiling —
        withhold further pushes (incl. the audio-bypass) to bound over-push."""
        ceiling = float(getattr(self._config, "pending_speech_ceiling_sec", 35.0))
        return self._pending_speech_sec(self._clock()) >= ceiling

    def _push_capped_by_in_flight_only(self) -> bool:
        """True when the ONLY reason the push budget is exhausted is the
        in-flight scene COUNT cap — not the `max_scenes` run limit.

        The in-flight cap is a scene-fan-out heuristic, NOT a buffer-health
        signal. `_in_flight` only clears when a scene COMPLETES (its full cue
        lifecycle, bound to a word late in sequentially-buffered audio → 30-50s
        after push). With any backlog the count saturates at the cap and the
        pusher stalls for a whole scene's duration while NO text reaches HeyGen
        — the real decoded buffer drains to empty and the avatar freezes
        (verified live 2026-06-01 23:14: pushes #7/#8/#9 in 19s → in_flight=3 →
        #10 waited 30s for #7 to complete → HeyGen TTS starved → auto-eofr).
        The runway gate is the real queue-depth bound, so when audio is at risk
        this cap must yield (audio uptime wins). The `max_scenes` run limit is a
        hard stop and is never bypassed."""
        in_flight_capped = len(self._in_flight) >= max(1, self._config.max_in_flight_scenes)
        max_scenes_reached = (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        )
        return in_flight_capped and not max_scenes_reached

    def _planning_budget_exhausted(self) -> bool:
        """Planning may run while a scene is in-flight; pushing may not.

        Keeping one prepared scene ready is what prevents silence between
        avatar chunks. `max_in_flight_scenes` still caps text that has already
        been sent to HeyGen; it should not stop Claude from drafting the next
        near-term scene.

        Refinement (2026-05-26): a scene with a page-changing cue only blocks
        preplanning UNTIL that page-changing cue fires. After it fires, the
        visible browser is on its new state; planning can resume against the
        projected page even though later visual cues (highlight/point) in the
        same scene haven't run yet. Without this, the planner sits idle for
        most of each scene's wall-clock duration after any navigation.

        2026-06-02 — EPISODE MODE EXEMPTION: in episode mode the next scene is
        already authored AND grounded (the whole episode is captured + authored
        + grounded upfront against fixed snapshots), so it does NOT need the
        current scene's page-changing cue to fire before it can be served. Its
        own cues fire on its own words, AFTER the current scene's, and the
        "don't run the next scene's cues while still on the cutaway page" case
        is enforced separately by the pusher's round-trip return gate — not
        here. Blocking a pre-grounded scene on a LAGGING nav cue only starves
        the pusher: verified live 2026-06-02, a `benchmark_check` scene sat
        ~30s in `planning_blocked` until `preplanning_block_timed_out` while
        the runway drained 40 → -3s. Reactive (live-authored) scenes still need
        the block — they snapshot the LIVE page to author — so it stays for
        them; episode mode never authors against the live page here.
        """
        if getattr(self._config, "episode_mode", False):
            # Pre-grounded episode scenes skip the page-changing-cue block, but
            # the max_scenes secondary bound (mirrored at the end of this method)
            # must still apply so episode mode honors a finite --max-scenes.
            return (
                self._config.max_scenes is not None
                and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
            )

        now = self._clock()
        for scene in self._in_flight.values():
            if not scene.blocks_preplanning:
                continue
            if _page_changing_cue_fired(self._event_log, segment_id=scene.segment_id):
                continue
            # Time-box the block. A page-changing cue is bound to a word
            # in the scene's narration; if the avatar never reaches that
            # word (audio ran out, scene didn't finish speaking) the cue
            # NEVER fires — neither success nor error — and the old code
            # waited forever, deadlocking the planner. (Live deadlock
            # 2026-05-26 17:36: scene's highlight fired on the wrong page
            # and failed, its page-changing cue never fired, planner
            # blocked indefinitely, producer runway fell to -23.9s.)
            # Once the scene's audio is comfortably done, the page is
            # wherever it ended up; the planner re-snapshots the actual
            # visible browser and authors from there — coherent, just not
            # the intended hop. Margin covers HeyGen text→audible lag plus
            # cue lead time.
            audio_done_after = scene.estimated_speech_sec + 15.0
            if scene.estimated_speech_sec > 0 and (now - scene.pushed_at) > audio_done_after:
                logger.info(
                    "autonomous_loop.preplanning_block_timed_out",
                    extra={
                        "segment_id": scene.segment_id,
                        "waited_sec": round(now - scene.pushed_at, 1),
                        "estimated_speech_sec": scene.estimated_speech_sec,
                    },
                )
                continue
            return True
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        )

    def _safe_visible_url(self) -> str:
        """Current visible-browser URL, defensively (for debug fields)."""
        try:
            return self._executor.page.url or "?"
        except Exception:
            return "?"

    async def _fire_chat_url_navigate(self, url: str, submitter: str | None) -> None:
        """Background task: navigate the visible browser DIRECTLY to a viewer-
        submitted repo URL. Mirrors the trending lifecycle (visible navigation
        at the episode boundary), not a Google search.

        2026-06-01: replaced the `google_visit` compound op (open google, type
        `<owner/repo> github`, click the result) with a direct `navigate`. The
        Google path tripped google.com/sorry captchas on chat repos (verified
        live: example-org/sagent → google.com/sorry, which poisoned the page and
        forced a divergence recovery). The repo URL is HEAD-validated upstream,
        so we go straight there; any search/preflight work stays on the HIDDEN
        _preflight_executor (the visible browser only ever shows the repo).

        Fired when the repo's audio ACTUALLY STARTS (its scene reaches the front
        of the in-flight speech queue — see `_sync_playback_current`), NOT at
        serve/push (that ran ~50s ahead of playback while the PREVIOUS episode
        was still being spoken) and NOT via a word-anchored cue (~78s late).

        Best-effort: any error is logged and the show keeps running. The
        divergence-recovery path in `_next_episode_scene` is the safety net.
        """
        try:
            await self._executor.execute(BrowserCue(op="navigate", target=url))
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "autonomous_loop.chat_url_navigate_failed url=%s submitter=%s error=%s",
                url, submitter, str(e)[:160],
            )
            self._emit_debug(
                "chat_url_navigate_failed",
                {"url": url, "submitter": submitter, "error": str(e)[:160]},
            )
            return
        logger.info(
            "autonomous_loop.chat_url_navigate_fired url=%s submitter=%s",
            url, submitter,
        )
        self._emit_debug(
            "chat_url_navigate_fired",
            {"url": url, "submitter": submitter},
        )

    def _visible_browser_dirty_reason(self) -> str | None:
        """Reason the visible browser is "scheduled dirty", else None.

        The visible browser is dirty when an in-flight scene carries an
        unfired page-changing cue (navigate / click-into-link /
        google_search / back / etc.): its on-screen page is about to
        change, so snapshotting it now and authoring new content would
        plan against a page that will not be there when the new scene
        speaks.

        Unlike `_scene_blocks_preplanning`, this does NOT exempt
        `scout_handoff` scenes. A handoff's navigate cue IS the page
        change we must not plan across — that exemption was the root of
        the 2026-05-26 Trending→UA failure (the planner re-snapshotted
        the still-visible Trending page while a queued click to UA was
        pending, authored an ECC scene, and the ECC highlight later fired
        on UA). `_PushedScene.blocks_additional_push` already flags any
        scene with a page-changing cue (handoffs included), so we key off
        that.

        Release is LIFECYCLE-based, never push-wall-time based. Dirtiness
        clears only when:
          (a) the page-changing cue has fired AND the live visible URL
              matches the scene's projected destination (the fast path —
              the view has caught up to the projection), or
          (b) the scene leaves `_in_flight` entirely — the watcher pops a
              scene on word-tracker abandonment, full completion, or its
              120s browser-failure backstop. A scene that is no longer
              in-flight cannot contribute here, so this loop naturally
              stops treating it as a pending page change.

        We deliberately do NOT time out from `pushed_at + estimated_speech
        _sec`: a segment can sit queued behind earlier audio, so its
        page-changing cue fires LATER than that wall-clock would suggest
        (live failure 2026-05-27: segment 0009's navigate to Trending
        fired well after the push-time timeout, the guard released early,
        segment 0010 planned from install.sh, then 0009 navigated to
        Trending and 0010's install.sh cues fired on the wrong page). The
        only expiry is the lifecycle expiry in (b).
        """
        visible_url = self._safe_visible_url()
        for scene in self._in_flight.values():
            if not scene.blocks_additional_push:
                continue  # no page-changing cue → can't dirty the view

            # Cue-fired is necessary but NOT sufficient. A click can fire
            # successfully yet land on the WRONG link, or a navigate can
            # redirect somewhere unexpected. We only treat the visible
            # browser as "caught up to the projection" when the cue has
            # fired AND the live visible URL actually matches the scene's
            # projected destination. If the cue fired but the URL doesn't
            # match (mis-landed), stay dirty until it matches or the scene
            # leaves _in_flight (watcher abandonment / completion / backstop).
            if _page_changing_cue_fired(self._event_log, segment_id=scene.segment_id):
                if scene.projected_url and _normalize_url_for_match(
                    visible_url
                ) == _normalize_url_for_match(scene.projected_url):
                    continue  # fired AND visible URL matches projection
                # Fired but URL not (yet) matching, OR no knowable
                # projection to verify against → remain dirty.
            return f"in_flight_page_change_pending:{scene.segment_id}"
        return None

    def _build_rotating_scout_handoff(
        self,
        *,
        current_page: PageSnapshot,
        target_url: str,
        topic: str,
        source_label: str,
        raw_response: str,
    ) -> ScenePlannerResult:
        """Pick a scout_handoff variant and build the scene.

        Owns the LRU bookkeeping and the emergency-LRU warning log.
        Calls `_pick_scout_handoff_variant` (pure) and
        `_build_scout_handoff_scene` (also pure). Same accountability
        shape as safe_fallback: if every variant overlaps recent
        history, emit the absolute-LRU variant and log so the
        repetition is observable.
        """
        self._scout_handoff_call_order += 1
        idx, emergency = _pick_scout_handoff_variant(
            topic=topic,
            recent_spoken_texts=tuple(self._recent_spoken_texts),
            used_phrases=self._show_state.used_phrases,
            last_used=self._scout_handoff_variant_last_used,
        )
        self._scout_handoff_variant_last_used[idx] = self._scout_handoff_call_order
        if emergency:
            logger.warning(
                "autonomous_loop.scout_handoff_emergency_lru_pick",
                extra={
                    "variant_index": idx,
                    "topic": topic,
                    "target_url": target_url,
                    "recent_count": len(self._recent_spoken_texts),
                },
            )
        return _build_scout_handoff_scene(
            current_page=current_page,
            target_url=target_url,
            topic=topic,
            fallback_url=self._config.fallback_url,
            source_label=source_label,
            raw_response=raw_response,
            variant_index=idx,
        )

    def _refresh_show_state_after_push(self, scene: ScenePlannerResult) -> None:
        """Update the deterministic show-state scoreboard.

        Called right after a scene's text is pushed to HeyGen. The
        scoreboard tracks what the avatar has said so far on the
        current repo arc, so the next plan call has visible signals
        about what's already covered. Updates the rolling spoken-text
        history that anti-repeat reads.

        Persists a SHOW_STATE_SNAPSHOT event so a process restart can
        reconstruct the scoreboard from event_log.

        Errors here must not crash the loop — observability layer.
        """
        # Strip voice-control tags before storing — the anti-repeat
        # validator compares against compiled.word_tracking_text (also
        # stripped). Storing raw narration here would make the comparison
        # asymmetric: n-grams that span a tag location (e.g.
        # "alone [deadpan] could feed") would only appear on the recent-
        # texts side, dropping the shared-gram count below threshold and
        # letting repeats slip past. Pre-2026-05-28 this was a minor edge
        # case because tags were optional; with the REQUIRED-one-tag
        # voice prompt it hits every comparison.
        # Humanize slugs to match what was actually SPOKEN (Gap 2), THEN strip
        # voice tags for the n-gram comparison space.
        narration = strip_voice_control_tags(
            humanize_repo_slugs(scene.plan.narration or "", slugs_from_cues(scene.plan.cues))
        ).strip()
        if not narration:
            return
        # Add to recent-spoken history first; anti-repeat needs this
        # for the FOLLOWING scene, not this one.
        self._recent_spoken_texts.appendleft(narration)

        # Resolve repo identity from the planner's snapshot (the page
        # the planner authored against). If repo_map exists, that's
        # the most reliable signal; falls back to URL classification.
        snapshot = scene.request.snapshot
        repo_owner_name: str | None = None
        repo_map = getattr(snapshot, "repo_map", None)
        if repo_map is not None and repo_map.owner and repo_map.name:
            repo_owner_name = f"{repo_map.owner}/{repo_map.name}"
        # snapshot can be None for scenes that don't carry a planner
        # snapshot — chat-ack scenes are the main case (the page hasn't
        # been navigated to yet at scene-author time). Fall back to the
        # request's url and an empty title; the show-state update is
        # observability-only and doesn't need richer page data for
        # these handoff scenes.
        snapshot_url = snapshot.url if snapshot is not None else ""
        snapshot_title = snapshot.title if snapshot is not None else ""
        page_url = scene.request.url or snapshot_url or ""
        page_title = snapshot_title or ""
        prior_state = self._show_state
        try:
            self._show_state = update_show_state(
                self._show_state,
                spoken_text=narration,
                repo_owner_name=repo_owner_name,
                page_url=page_url,
                page_title=page_title,
                scene_source=scene.plan.source,
            )
        except Exception as e:  # noqa: BLE001 — observability must not affect the show
            logger.warning("autonomous_loop.show_state_update_failed", extra={"error": str(e)})
            return

        # Phase 3c: arc_milestone event when a verdict-eligibility-
        # critical signal flips. demo_seen flips the first time the
        # camera lands on a demo page; demo_inspected flips the first
        # time the host actually narrates concrete evidence on it.
        # The trace consumer / debug UI can join these to the
        # surrounding scene_pushed and beat_decision events.
        milestones: list[str] = []
        if not prior_state.demo_seen and self._show_state.demo_seen:
            milestones.append("demo_seen")
        if not prior_state.demo_inspected and self._show_state.demo_inspected:
            milestones.append("demo_inspected")
        for milestone in milestones:
            self._emit_debug(
                "arc_milestone",
                {
                    "milestone": milestone,
                    "segment_id": self._state.last_segment_id,
                    "scene_title": scene.plan.title,
                    "current_repo": self._show_state.current_repo,
                    "current_page_kind": self._show_state.current_page_kind,
                    "scenes_on_current_repo": self._show_state.scenes_on_current_repo,
                },
            )

        try:
            self._event_log.append(
                StreamEvent(
                    type=EventType.SHOW_STATE_SNAPSHOT,
                    payload=self._show_state.to_payload(),
                )
            )
        except Exception as e:  # noqa: BLE001 — persistence is best-effort
            logger.warning("autonomous_loop.show_state_persist_failed", extra={"error": str(e)})

    def _emit_debug(self, kind: str, payload: dict[str, object]) -> None:
        """Best-effort observability bridge — never let it break the loop."""
        if self._on_debug_event is None:
            return
        try:
            self._on_debug_event(kind, payload)
        except Exception:  # noqa: BLE001 — observability must not affect the show
            pass

    def _planning_blocked_reason(self) -> str:
        """Diff C observability: a short string describing WHY the planner
        is currently blocked, for use in `autonomous_loop.planning_blocked`
        log entries. Snapshot — not stable history.
        """
        blocking = [
            s
            for s in self._in_flight.values()
            if s.blocks_preplanning
            and not _page_changing_cue_fired(self._event_log, segment_id=s.segment_id)
        ]
        if blocking:
            ids = ",".join(sorted(s.segment_id for s in blocking))
            return f"in_flight_blocks_preplanning:{ids}"
        if (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        ):
            return "max_scenes_reached"
        return "unknown"

    def _max_scene_goal_reached(self) -> bool:
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed >= self._config.max_scenes
        )

    def _next_segment_id(self) -> str:
        nonce = self._state.scenes_pushed + self._state.scenes_failed + 1
        return f"auto-{int(self._clock() * 1000):x}-{nonce:04d}"

    def _mark_completed(self, pushed: _PushedScene) -> None:
        self._state.scenes_completed += 1
        self._state.consecutive_browser_failures = 0
        # §7+§8 — clear the transition-window flag when a completed scene's
        # projected_url matches `_episode_repo_url`. For TRENDING_BROWSE
        # that means the pick segment's click cue has fired AND the browser
        # is now on entry.repo_url. After this point the divergence guard
        # resumes normal operation against the now-arrived URL. The stream
        # task's finally block also clears the flag as a safety net for
        # cancel/fail paths where no transition scene ever completes.
        if self._episode_in_transitions and pushed.projected_url and self._episode_repo_url:
            norm_target = _normalize_url_for_match(self._episode_repo_url)
            norm_proj = _normalize_url_for_match(pushed.projected_url)
            if norm_target and norm_proj == norm_target:
                self._episode_in_transitions = False
                self._episode_in_transitions_set_at = None
                logger.info(
                    "autonomous_loop.episode_transitions_cleared segment_id=%s projected=%s",
                    pushed.segment_id, pushed.projected_url,
                )
        # Plan 7 — verdict persist lifecycle (revised 2026-05-28).
        # Fires here (on COMPLETION) rather than at serve time so the
        # leaderboard row appears when the avatar actually speaks the
        # score, not ~30-45s earlier while the audio is still queued
        # behind 3-4 buffered scenes. _mark_completed runs after the
        # scene's browser cues have been observed in the live page —
        # the last cue of a verdict scene is typically anchored on the
        # score word, so this trigger lands within 0-3s of the spoken
        # number. As a bonus correctness win: cut-short episodes (URL
        # divergence dropped the verdict before completion) skip the
        # persist entirely — no leaderboard row for an unheard score.
        if (pushed.title or "").lower() == "verdict":
            self._persist_episode_verdict(pushed)
        self._event_log.append(
            StreamEvent(
                type=EventType.SEGMENT_COMPLETED,
                segment_id=pushed.segment_id,
                payload={
                    "title": pushed.title,
                    "actions_observed": pushed.target_actions,
                    "used_fallback": pushed.used_fallback,
                    "fallback_reason": pushed.fallback_reason,
                },
            )
        )
        logger.info(
            "autonomous_loop.scene_completed",
            extra={
                "segment_id": pushed.segment_id,
                "title": pushed.title,
                "scenes_completed": self._state.scenes_completed,
                "max_scenes": self._config.max_scenes,
            },
        )
        # Durable conversation log: record the spoken scene (best-effort).
        # getattr default: tests build the loop via __new__ (no __init__).
        _conversation = getattr(self, "_show_conversation", None)
        if _conversation is not None:
            try:
                # Attribute the scene to ITS OWN repo (bound ctx → push
                # snapshot), NEVER the live global. Compile-ahead may have
                # advanced `_episode_repo_url` to the NEXT repo while this
                # scene was queued — the old `or self._episode_repo_url`
                # fallback resurrected that future repo and mis-attributed the
                # scene (verified live: a source-exhausted standby got logged
                # under Lum1104/Understand-Anything, whose episode hadn't
                # started). A standby carries a repo-less ctx → repo_url=None.
                _ctx = getattr(pushed, "episode_ctx", None)
                if _ctx is not None:
                    repo_url = _ctx.repo_url or ""
                    submitter = _ctx.submitter
                else:
                    repo_url = pushed.episode_repo_url_snapshot or ""
                    submitter = pushed.episode_submitter_snapshot
                _conversation.append_scene_spoken(
                    repo_url=repo_url or None,
                    repo_slug=(_repo_slug_from_url(repo_url) or None) if repo_url else None,
                    scene_title=pushed.title or "",
                    source="episode",
                    narration=pushed.spoken_text or "",
                    submitter=submitter,
                    duration_sec=pushed.estimated_speech_sec or None,
                )
            except Exception as e:  # noqa: BLE001 - conversation log must not crash the loop
                logger.warning("show_conversation.scene_spoken_failed err=%s", str(e)[:120])
        # Plan 10: remember the title of the LAST completed scene so the
        # chat reactor can tell the LLM "the avatar just finished the
        # install beat" — narration context that helps the reaction
        # flow back into the show instead of landing as a cold cut.
        self._last_completed_title = pushed.title or ""
        if self._state.scenes_completed % self._config.memory_compact_every_n_scenes == 0:
            self._latest_memory = compact_memory(
                self._event_log,
                current_state=(
                    f"Pipelined autonomous loop in flight. "
                    f"Scenes completed: {self._state.scenes_completed}. "
                    f"Last title: {pushed.title}."
                ),
            )
        # 2026-05-29 Plan 9: persist the anti-repeat snapshot after every
        # scene completion. The save is atomic (~250 bytes, temp+fsync+
        # rename). A restart between scenes loses at most one scene's
        # worth of state — typically the most-recently-spoken narration,
        # which is exactly what we don't want to repeat. Best-effort:
        # save_state() returns False on disk failure but never raises.
        self._persist_anti_repeat_state()

    def _persist_anti_repeat_state(self) -> None:
        """Write the current anti-repeat deques to disk if a path is
        configured. Idempotent best-effort — disk errors log but don't
        crash. Called once per `_mark_completed` so the saved snapshot
        is always at most one scene out of date.

        getattr-with-default: tests that construct the loop via __new__
        skip __init__ and never set `_anti_repeat_state_path`. None
        falls through cleanly (same as production with no path
        configured)."""
        path = getattr(self, "_anti_repeat_state_path", None)
        if path is None:
            return
        snapshot = _ARState(
            recently_visited=tuple(getattr(self, "_recently_visited", ())),
            recent_spoken_texts=tuple(getattr(self, "_recent_spoken_texts", ())),
        )
        _ar_save_state(path, snapshot)

    def _current_playback_ctx(self) -> "tuple[str, str | None]":
        """The (repo_url, submitter) of the scene currently being SPOKEN — the
        oldest in-flight pushed scene (scenes speak in push order, FIFO). This
        is playback-truth: the repo whose AUDIO is on right now, NOT the global
        `_episode_repo_url` (which compile-ahead advances to the NEXT repo). A
        repo-less scene (standby/reaction) yields ("", None). getattr-defensive
        for __new__-built test loops."""
        inflight = list(getattr(self, "_in_flight", {}).values())
        if not inflight:
            return "", None
        oldest = min(inflight, key=lambda ps: getattr(ps, "pushed_at", 0.0))
        ctx = getattr(oldest, "episode_ctx", None)
        if ctx is not None:
            return (ctx.repo_url or "", ctx.submitter)
        return (
            getattr(oldest, "episode_repo_url_snapshot", "") or "",
            getattr(oldest, "episode_submitter_snapshot", None),
        )

    def _sync_playback_current(self) -> None:
        """Re-tie playback-keyed actions to the SPOKEN repo (2026-06-01, Q5+Q2).
        Called whenever in-flight changes (push adds, completion removes), so it
        fires exactly when a new repo's scene reaches the front of the speech
        FIFO — i.e. its audio starts, after the prior episode's scenes drain.

          • #3 chat-nav: fire the pending visible navigation when its repo
            becomes the spoken repo — NOT at serve/push (which ran ~50s early
            while the prior episode was still being spoken).
          • #4 now-roasting: flip the overlay to the spoken repo, on change —
            NOT at compile/push (which showed the NEXT repo as 'current')."""
        repo, submitter = self._current_playback_ctx()
        if not repo:
            return
        self._fire_pending_chat_nav_for(repo)
        # now-roasting: flip the overlay ONLY once the VISIBLE browser is actually
        # ON this repo (post-click navigation) — NOT the moment it becomes
        # spoken-current. During the pick scene the chosen repo is spoken-current
        # while the browser is still on /trending; flipping then showed the repo
        # as "now roasting" over the trending page (2026-06-01). This is
        # re-checked every watcher tick, so it flips as soon as the nav lands.
        if (
            repo != getattr(self, "_now_roasting_published_repo", None)
            and self._visible_on_repo(repo)
        ):
            self._now_roasting_published_repo = repo
            self._publish_now_roasting_for(repo, submitter)

    def _visible_on_repo(self, repo_url: str) -> bool:
        """True when the VISIBLE browser is on `repo_url` — its root or a
        sub-page (/blob, /tree). Gates the now-roasting flip so the overlay never
        names a repo the audience can't see yet."""
        nv = _normalize_url_for_match(self._safe_visible_url() or "")
        nr = _normalize_url_for_match(repo_url or "")
        if not nv or not nr:
            return False
        return nv == nr or nv.startswith(nr + "/")

    def _fire_pending_chat_nav_for(self, repo_url: str) -> None:
        """Fire the pending visible direct-navigation for `repo_url` (the repo
        whose audio just started) and clear it. No-op if none pending."""
        navs = getattr(self, "_pending_chat_nav", None)
        if not navs or not repo_url:
            return
        target = navs.pop(_normalize_url_for_match(repo_url), None)
        if not target or getattr(self, "_executor", None) is None:
            return
        asyncio.create_task(
            self._fire_chat_url_navigate(target, None),
            name=f"chat_url_navigate:{target[:40]}",
        )

    def _publish_now_roasting_for(self, repo_url: str, submitter: "str | None") -> None:
        """Write the SPOKEN repo + submitter to the now-roasting snapshot the
        orchestrator overlay reads. Keyed off playback (the repo whose audio is
        on), NOT compile/push. No-op when no path was wired (test loops)."""
        path = getattr(self, "_now_roasting_state_path", None)
        if path is None or not repo_url:
            return
        repo_slug = _repo_slug_from_url(repo_url)
        try:
            from .now_roasting_store import publish_now_roasting
            publish_now_roasting(
                path,
                repo_url=repo_url,
                submitter=submitter,
                repo_slug=repo_slug,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "autonomous_loop.now_roasting_publish_failed error=%s",
                str(e)[:160],
            )

    def _record_planner_failure(self, segment_id: str | None, error: Exception) -> None:
        self._state.scenes_failed += 1
        self._state.consecutive_planner_failures += 1
        self._state.total_planner_failures += 1
        self._state.last_error = f"planner: {error}"
        self._event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id=segment_id,
                payload={
                    "source": "autonomous_loop",
                    "kind": "planner_failure",
                    "consecutive": self._state.consecutive_planner_failures,
                    "error": str(error),
                },
            )
        )
        if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
            logger.error(
                "autonomous_loop.planner_failure_alarm",
                extra={
                    "consecutive": self._state.consecutive_planner_failures,
                    "total": self._state.total_planner_failures,
                    "last_error": str(error),
                },
            )
            self._dispatch_alarm_alert(
                kind="planner_failure_alarm",
                title="Showrunner planner failure alarm",
                body=(
                    f"{self._state.consecutive_planner_failures} consecutive planner failures "
                    f"(total {self._state.total_planner_failures}). Last error: {str(error)[:200]}"
                ),
                fields={
                    "consecutive": self._state.consecutive_planner_failures,
                    "total": self._state.total_planner_failures,
                    "last_error": str(error)[:300],
                },
            )

    def _record_browser_failure(self, segment_id: str, reason: str) -> None:
        self._state.scenes_failed += 1
        self._state.consecutive_browser_failures += 1
        self._state.total_browser_failures += 1
        self._state.last_error = f"browser: {reason}"
        self._event_log.append(
            StreamEvent(
                type=EventType.SEGMENT_ABANDONED,
                segment_id=segment_id,
                payload={
                    "source": "autonomous_loop",
                    "kind": "browser_failure",
                    "consecutive": self._state.consecutive_browser_failures,
                    "reason": reason,
                },
            )
        )
        if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
            logger.error(
                "autonomous_loop.browser_failure_alarm",
                extra={
                    "consecutive": self._state.consecutive_browser_failures,
                    "total": self._state.total_browser_failures,
                    "last_reason": reason,
                },
            )
            self._dispatch_alarm_alert(
                kind="browser_failure_alarm",
                title="Showrunner browser failure alarm",
                body=(
                    f"{self._state.consecutive_browser_failures} consecutive browser failures "
                    f"(total {self._state.total_browser_failures}). Last reason: {reason[:200]}"
                ),
                fields={
                    "consecutive": self._state.consecutive_browser_failures,
                    "total": self._state.total_browser_failures,
                    "last_reason": reason[:300],
                },
            )

    def _dispatch_alarm_alert(self, *, kind: str, title: str, body: str, fields: dict) -> None:
        """Send a structured alert through the Notifier when one is wired.

        No-op when `_notifier` is None — preserves pre-Notifier-wiring
        behavior exactly. Wrapped in a broad try/except: an alerting
        sink that's misconfigured (bad webhook, OSAScript missing on
        non-Darwin) must NEVER crash the loop. The Notifier itself is
        already best-effort, but defense-in-depth here costs nothing.
        """
        if self._notifier is None:
            return
        try:
            from .notify import Severity
            self._notifier.alert(
                kind=kind,
                title=title,
                body=body,
                severity=Severity.ERROR,
                fields=fields,
            )
        except Exception as e:  # noqa: BLE001 - alerts must never crash
            logger.warning("notifier.alarm_dispatch_failed kind=%s err=%s", kind, str(e)[:160])

    def _raise_stop(self, reason: str) -> None:
        if self._stop_reason is None:
            self._stop_reason = reason
        self._stop_event.set()


def _format_chat_event_for_reactor(
    event: "ChatEvent", accepted_slugs: "frozenset[str]" = frozenset()
) -> str:
    """Render one ChatEvent into a single string the reactor LLM consumes.

    QUEUE TRUTH (2026-06-01): raw chat_events are NOT queue truth — a URL can be
    cooldown-deduped, duplicate, or dropped (queue full) and never enter
    chat_requests. Tag URL drops with their actual acceptance so the reactor
    can't promise a queue slot that doesn't exist:
      • `[QUEUED: owner/repo from @user]`    — slug is in the accepted queue.
      • `[MENTIONED: owner/repo from @user]` — named but NOT accepted.
    `accepted_slugs` is the lowercased set of repo slugs pending in chat_requests
    (see `_accepted_chat_repo_slugs`). Plain chatter renders as `@user: <text>`
    (the prompt's HARD RULES forbid the LLM echoing @handles).
    """
    user = (event.twitch_user or "").strip() or "anon"
    text = (event.text or "").strip()
    if event.github_repo:
        # A repo drop is ALREADY acknowledged when its episode airs — tag it so
        # the reactor does NOT spend its one reaction on the drop (2026-06-01).
        slug = (_repo_slug_from_url(event.github_url or "") or event.github_repo or "").lower()
        tag = "QUEUED" if slug and slug in accepted_slugs else "MENTIONED"
        return (
            f"[{tag}: {event.github_repo} from @{user} — already acknowledged at "
            f"its episode; do NOT spend the reaction on this drop]: {text}"
        )
    if _is_directed_at_host(text):
        # Aimed at the host/show — a question, feedback, or criticism. These are
        # the PRIORITY targets for a reaction (see the reactor prompt).
        return f"[DIRECTED from @{user}]: {text}"
    return f"@{user}: {text}"


# Second-person / show-criticism / question markers — a message carrying any of
# these is "directed at the host", the reactor's priority over a repo drop.
_DIRECTED_AT_HOST_MARKERS: tuple[str, ...] = (
    "you", "your", "ur ", "u r", " u ", "host", "stream", "review", "reviews",
    "take", "takes", "roast", "harsh", "mid", "suck", "trash", "boring",
    "wrong", "based", "cope", "fair", "agree", "disagree", "facts",
)


def _is_directed_at_host(text: str) -> bool:
    """Heuristic: is this chat message aimed AT the host / show (a question,
    feedback, criticism, or banter) rather than ambient chatter? A question
    mark, second-person address, or a show-criticism keyword counts. Used only
    to TAG the message as a priority target; the reactor LLM makes the call, so
    over-tagging just means "consider reacting" — the safe direction here."""
    low = (text or "").lower()
    if not low:
        return False
    if "?" in low:
        return True
    return any(m in low for m in _DIRECTED_AT_HOST_MARKERS)


def _count_browser_actions(event_log: EventLog, *, segment_id: str) -> int:
    """Count CUE outcomes — successful executions AND failed/skipped attempts.

    Counts BOTH BROWSER_ACTION events (the success path) AND ERROR events
    that carry marker_type='CUE' (action_failed, skipped_blocked_segment).
    Each represents one CUE marker that has been resolved for this segment.

    Why count failures too: the pusher worker uses this count to decide
    when a segment's actions are 'done observing,' so it can push the next
    scene. If a CUE fails or skips (e.g. page got blocked after navigate
    and subsequent scroll/highlight CUEs are skipped), it's still RESOLVED
    — just with a non-success outcome. The previous behavior left those
    segments in_flight indefinitely, deadlocking the pusher and starving
    HeyGen's audio buffer until the server idle-timed-out the session.

    Excludes ERRORs with no marker_type (e.g. page_blocked_after_navigation,
    post_navigation_snapshot_failed) because those are side-channel
    warnings, not CUE-level outcomes.
    """
    count = 0
    for event in event_log.by_type(EventType.BROWSER_ACTION, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("marker_type") == "CUE":
            count += 1
    for event in event_log.by_type(EventType.ERROR, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("marker_type") == "CUE":
            count += 1
    return count


def _observed_cue_details(event_log: EventLog, *, segment_id: str) -> list[dict]:
    """Per-cue outcomes observed for this segment, for failure diagnostics.

    Returns one dict per resolved CUE — {op, target, result} — drawn from
    BROWSER_ACTION events (result='fired') and CUE-tagged ERROR events
    (result='error'). Best-effort: never raises; an unreadable event is
    skipped. Used by `_log_browser_failure_context` to name which cues
    landed vs which the scene was waiting on.
    """
    details: list[dict] = []
    for result, etype in (("fired", EventType.BROWSER_ACTION), ("error", EventType.ERROR)):
        for event in event_log.by_type(etype, limit=500):
            if event.get("segment_id") != segment_id:
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict) or payload.get("marker_type") != "CUE":
                continue
            cue = payload.get("cue") if isinstance(payload.get("cue"), dict) else {}
            details.append({
                "op": str(cue.get("op") or ""),
                "target": str(cue.get("target") or ""),
                "result": result,
            })
    return details


def _fired_page_changing_cue(event_log: EventLog, *, segment_id: str) -> dict | None:
    """The cue payload of the first page-changing cue observed firing for
    this segment_id (a successful BROWSER_ACTION), else None.

    Returns the cue dict (op/target/...) so callers can both detect that a
    page change fired AND report WHICH cue it was (e.g. in a
    page_change_mismatch alarm).
    """
    for event in event_log.by_type(EventType.BROWSER_ACTION, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        cue_payload = payload.get("cue")
        if isinstance(cue_payload, dict) and cue_payload.get("op") in _PAGE_CHANGING_OPS:
            return cue_payload
    return None


_RETURN_OPS = frozenset({"back", "close_tab"})


def _return_cue_observed(event_log: EventLog, *, segment_id: str) -> bool:
    """True if this segment's RETURN cue (back / close_tab) has fired — i.e. a
    visit_link/inspect_link round-trip has come back to origin. Distinct from
    `_page_changing_cue_fired`, which would trip on the OUTBOUND click/new_tab."""
    for event in event_log.by_type(EventType.BROWSER_ACTION, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        cue_payload = payload.get("cue")
        if isinstance(cue_payload, dict) and cue_payload.get("op") in _RETURN_OPS:
            return True
    return False


def _page_changing_cue_fired(event_log: EventLog, *, segment_id: str) -> bool:
    """True if a page-changing cue (navigate, click, back, etc.) has been
    observed firing successfully for this segment_id.

    This means ONLY that a page-changing browser action succeeded — NOT
    that the visible browser is on the scene's projected page. A click can
    fire and follow the wrong link; a navigate can redirect. Whether the
    browser actually reached the projection is verified separately by the
    dirty guard (`_visible_browser_dirty_reason`) and the
    `page_change_mismatch` alarm, both of which compare the live URL
    against `projected_url`. This predicate is the cheap "did a page change
    happen at all" gate that those URL checks build on.
    """
    return _fired_page_changing_cue(event_log, segment_id=segment_id) is not None


def _speech_tracking_abandonment(event_log: EventLog, *, segment_id: str) -> dict | None:
    """Return the word_tracker abandonment payload for a pushed segment.

    If HeyGen rotates the session before /words reaches a pushed segment,
    the browser cues can never fire. The live loop should mark that scene
    failed immediately instead of burning the full browser-action timeout.
    """
    for event in event_log.by_type(EventType.ERROR, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("source") == "word_tracker"
            and payload.get("kind") == "speech_tracking_abandoned"
        ):
            return payload
    return None


def _click_vs_navigate_decision(scene: ScenePlannerResult) -> str:
    """Classify what visible action the scene primarily performs.

    Used in the `scene_pushed` debug payload so a consumer can see, at
    a glance, whether the avatar is clicking visible links (the
    natural action), modal-dismissing onboarding UI (3c benign click),
    direct-navigating (no visible link was available), or doing only
    passive cues (reading / pointing).

    Categories (mutually exclusive, first match wins, evaluated in
    order of "visible action weight"):
      - "visible_click_link"   — click cue on a real link in viewport
      - "visible_click_ui"     — click cue on a benign UI button (modal)
      - "direct_navigate"      — navigate / new_tab / google_search
      - "scroll_to_anchor"     — anchor-based scroll (mid-strength)
      - "scroll_only"          — generic scroll only
      - "passive"              — only point/highlight/wait/wander
    """
    from .browser_director import _click_target_is_benign_ui
    snapshot = scene.request.snapshot
    has_click = False
    has_link_click = False
    has_ui_click = False
    has_direct_nav = False
    has_anchor_scroll = False
    has_scroll = False
    for sc in scene.plan.cues:
        op = sc.cue.op
        if op == "click":
            has_click = True
            if _click_target_is_benign_ui(sc.cue, snapshot):
                has_ui_click = True
            else:
                has_link_click = True
        elif op in ("navigate", "navigate_address_bar", "google_search", "new_tab"):
            has_direct_nav = True
        elif op == "scroll_to_anchor":
            has_anchor_scroll = True
        elif op == "scroll":
            has_scroll = True
    if has_link_click:
        return "visible_click_link"
    if has_ui_click:
        return "visible_click_ui"
    if has_direct_nav:
        return "direct_navigate"
    if has_anchor_scroll:
        return "scroll_to_anchor"
    if has_scroll:
        return "scroll_only"
    return "passive"


def _build_beat_decision_payload(
    state: RepoRoastState,
    scene: ScenePlannerResult,
) -> dict[str, object]:
    """Pure helper — build the `beat_decision` debug-event payload.

    Phase 3a observability: emit this every time the planner produces
    a scene, so the trace records WHAT the show-state scoreboard looked
    like when the LLM was authoring. Consumers join with `scene_planned`
    on `scene_title` / `scene_url` for the full picture.

    For 3a this is observability-only — nothing reads `verdict_eligibility.allowed`
    to reject scenes. 3b's enforcer will read the same payload to gate
    premature verdict scenes and forbidden-beat picks.
    """
    eligibility = verdict_eligible(state)
    return {
        # Show-state snapshot the planner saw.
        "current_repo": state.current_repo,
        "current_page_kind": state.current_page_kind,
        "phase": state.phase,
        "covered_beats": list(state.covered_beats),
        "next_candidate_beats": list(state.next_candidate_beats),
        "forbidden_next_beats": list(state.forbidden_next_beats),
        "open_questions": list(state.open_questions[:5]),
        "demo_seen": state.demo_seen,
        "demo_inspected": state.demo_inspected,
        "scenes_on_current_repo": state.scenes_on_current_repo,
        "verdict_eligibility": eligibility.to_payload(),
        # Cross-reference fields so a consumer can join with scene_planned.
        "scene_title": scene.plan.title,
        "scene_url": scene.request.url,
        "scene_source": scene.plan.source,
        "scene_used_fallback": scene.used_fallback,
    }


def _scene_to_segment(scene: "Scene", fallback_url: str) -> SegmentPlan:
    """Wrap a transition Scene (cue_intents, no grounded cues) as a SegmentPlan
    for the episode deque.

    Transition scenes are short narration beats (ack / callback) whose
    page-changing cue lives in the next roast scene (or in a separately-
    constructed nav scene). They get queued ahead of the roast and run
    through the normal pusher path. `fallback_url` is unused by the
    pusher today; left for future grounders.

    NOTE: TRENDING_BROWSE browse + pick scenes do NOT go through this
    function — they need explicit navigate/click cues. See
    `_build_trending_browse_segment` / `_build_trending_pick_segment`.
    """
    return SegmentPlan(
        title=scene.beat or "transition",
        narration=_trim_transition_to_caps(scene, kind=scene.beat or "transition"),
        cues=(),
        source="transition",
    )


def _trim_transition_to_caps(scene: "Scene", *, kind: str) -> str:
    """Trim a transition scene's narration through the SAME deterministic backstop
    episode scenes use — `episode_grounder._trim_narration_to_cap` — so browse /
    pick / ack obey the one ≤50-word (and ≤26s) ceiling too, with the scene's
    pointing-cue anchors protected (uncued filler is dropped first).

    2026-06-01: replaces the old seconds-only `_trim_transition_narration`. That
    one (a) used the 26s cap (~62 words), not the 50-word ceiling, so 52-55w
    scenes slipped through, and (b) the build path never calls `compile_segment`,
    so an over-length run-on it couldn't sentence-split passed through WHOLE — an
    82-word [browse] scene aired last run. This routes through the shared helper
    (no new trim logic) and logs `scene_truncated` when it fires."""
    from .episode_grounder import _trim_narration_to_cap, _spoken_word_count
    protect = tuple(
        SegmentCue(anchor=ci.anchor, cue=BrowserCue(op="point"))
        for ci in (scene.cue_intents or ())
        if getattr(ci, "anchor", None)
    )
    before = _spoken_word_count(scene.narration)
    out = _trim_narration_to_cap(scene.narration, cues=protect)
    after = _spoken_word_count(out)
    if after < before:
        logger.info(
            "episode.scene_truncated kind=%s words_before=%d words_after=%d",
            kind, before, after,
        )
    return out


def _is_github_repo_url(url: str) -> bool:
    """True iff `url` looks like a github.com/<owner>/<name> page —
    i.e. somewhere a back button would take us back to /trending.

    Excludes /trending itself, github user profiles (/<owner> only),
    and well-known github sub-paths (search, settings, etc.). When
    True the caller uses `back` instead of a hard `navigate` to kill
    the white-flash reload when returning to /trending from a repo
    page that was reached via /trending → click."""
    if not url:
        return False
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001 - any parse failure → treat as non-repo
        return False
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return False
    parts = [p for p in (parsed.path or "").strip("/").split("/") if p]
    if len(parts) < 2:
        return False
    # /<owner>/<name>[/...] — but reject github "system" namespaces.
    SYSTEM_OWNERS = {
        "trending", "search", "settings", "marketplace", "explore",
        "topics", "collections", "events", "issues", "pulls",
        "notifications", "stars", "watching", "discover", "login",
        "join", "new", "organizations", "orgs", "users", "site",
    }
    if parts[0].lower() in SYSTEM_OWNERS:
        return False
    return True


def _ground_trending_cue_intents(
    scene: "Scene",
    narration: str,
    trending_map: "TrendingMap | None",
    *,
    nav_anchor: str | None = None,
) -> tuple[SegmentCue, ...]:
    """Map the scene's `cue_intents` to `point` SegmentCues against the
    trending entries.

    Background: the TRENDING_BROWSE prompt MANDATES one `item` cue_intent
    per repo the narration names ("CUE DENSITY ON TRENDING PAGE
    (mandatory)"). Without grounding, those cue_intents are silently
    discarded by the segment builders and the cursor never moves on
    /trending while the avatar names entries — verified live 2026-05-28
    (the prompt's mandate was being respected by the LLM but the
    builders dropped every cue_intent the model emitted).

    Matches each intent to an entry by exact-then-substring on
    `headline_text` or `repo_slug`. Anchors against THIS scene's
    narration (must be a substring — compile_segment rejects otherwise).
    Drops cues whose anchor occurs BEFORE `nav_anchor` (used on the
    browse scene: a point cue can only fire AFTER the `navigate`/`back`
    cue has landed on /trending; pointing on the previous repo's DOM
    would 404 or land on the wrong element).

    Returns SegmentCues with op="point", target=entry.selector — the
    same stable `css=a[href$="/owner/name"]` form the pick's click uses,
    so Playwright resolves them against the live page at fire time."""
    if not trending_map or not trending_map.entries or not scene.cue_intents:
        return ()
    low_narration = narration.lower()
    nav_pos = low_narration.find(nav_anchor.lower()) if nav_anchor else -1
    grounded: list[SegmentCue] = []
    used_selectors: set[str] = set()  # de-dup if the LLM names the same repo twice
    for intent in scene.cue_intents:
        if not intent.text:
            continue
        intent_text_lower = intent.text.lower()
        matched_entry = None
        # 1) Exact match against headline_text or repo_slug.
        for e in trending_map.entries:
            if (e.headline_text.lower() == intent_text_lower
                    or e.repo_slug.lower() == intent_text_lower):
                matched_entry = e
                break
        # 2) Substring fallback (intent.text inside headline, or slug inside intent.text).
        if matched_entry is None:
            for e in trending_map.entries:
                if (e.headline_text.lower() and e.headline_text.lower() in intent_text_lower) \
                        or (e.repo_slug.lower() and e.repo_slug.lower() in intent_text_lower) \
                        or (intent_text_lower in e.headline_text.lower()):
                    matched_entry = e
                    break
        if matched_entry is None:
            logger.info(
                "autonomous_loop.trending_cue_intent_dropped reason=no_entry_match "
                "text=%r", intent.text[:60],
            )
            continue
        if matched_entry.selector in used_selectors:
            continue  # already pointed at this entry once in this scene
        # Resolve anchor: prefer LLM's intent.anchor; fall back to intent.text.
        anchor: str | None = None
        if intent.anchor and intent.anchor.lower() in low_narration:
            anchor = intent.anchor
        elif intent.text.lower() in low_narration:
            anchor = intent.text
        if anchor is None:
            logger.info(
                "autonomous_loop.trending_cue_intent_dropped reason=anchor_not_in_narration "
                "text=%r anchor=%r", intent.text[:60], intent.anchor[:60],
            )
            continue
        # Drop cues whose anchor lands BEFORE the page-change cue (would fire
        # on stale DOM). Only applies to the browse scene which has a nav cue.
        anchor_pos = low_narration.find(anchor.lower())
        if nav_pos >= 0 and anchor_pos < nav_pos:
            logger.info(
                "autonomous_loop.trending_cue_intent_dropped reason=anchor_before_nav "
                "text=%r anchor_pos=%s nav_pos=%s",
                intent.text[:60], anchor_pos, nav_pos,
            )
            continue
        grounded.append(SegmentCue(
            anchor=anchor,
            # Travel-lead the point so the cursor ARRIVES on the spoken repo name
            # instead of starting to move then (2026-06-03). The episode grounder
            # gives every point/highlight this -900ms lead via _TRAVEL_LED_MS_BY_OP,
            # but trending pick cues are built HERE and bypassed that rewrite, so
            # they fired with lead 0 and landed late (analyzer: pick point lag).
            cue=BrowserCue(op="point", target=matched_entry.selector, lead_ms=_TRENDING_POINT_CUE_LEAD_MS),
        ))
        used_selectors.add(matched_entry.selector)
    return tuple(grounded)


def _build_trending_browse_segment(
    scene: "Scene",
    trending_url: str,
    *,
    trending_map: "TrendingMap | None" = None,
    current_url: str | None = None,
) -> SegmentPlan:
    """Browse scene + early-anchored `navigate`/`back` cue to /trending,
    plus zero or more `point` cues on the entries the LLM named.

    Page-change cue selection:
    - When `current_url` is a github repo page (e.g. the avatar just
      finished roasting `/foo/bar`), uses `back` — `page.go_back()`
      restores the cached /trending page with the browser's smooth
      back animation, no white-flash reload. The divergence guard
      verifies post-fire that we actually landed on /trending; if
      `back` lands somewhere else (rare — multi-step history), the
      guard would re-navigate.
    - Otherwise (first trending episode, on Google, on a non-repo
      page) falls back to a hard `navigate` — there's no useful
      history to pop.

    Auto-trims narration to fit the speech cap (verified live 2026-05-28
    that the LLM overshoots 18-22s by 2× when given a trending_entries
    list, producing 40-second narrations the validator rejects silently).

    Without these page-change cues the browse scene plays as narration
    only and the visible browser stays on the previous repo. The
    divergence guard then cancels the just-spawned roast stream as soon
    as the planner asks for the next scene.

    Anchored EARLY (not late like chat-ack) — verified live 2026-05-28
    that late-anchored navigate cues miss when word_tracker hits
    prefix_timeout. The audience hears "alright, let's see what's
    trending —" and the page flips. The pick scene's click cue then
    runs against /trending instead of the previous repo's DOM.

    The `point` cues (when `trending_map` is supplied) fire on entries
    AFTER the nav cue — see `_ground_trending_cue_intents` for the
    anchor-ordering filter."""
    narration = _trim_transition_to_caps(scene, kind="browse")
    # Anchor the page-flip AFTER the prior-repo bridge sentence (force_prior_bridge
    # prepends it) so the avatar finishes talking about the PREVIOUS repo on the
    # previous repo's page, then flips to /trending for the browse patter — not
    # mid-summary (2026-06-01 "trending while still talking about the repo" fix).
    nav_anchor = _post_bridge_early_anchor(narration)
    # Pick back-vs-navigate based on the current visible URL. When using
    # `back`, set `target=trending_url` so the executor falls back to a
    # hard navigate if go_back returns no_history (which happens when
    # /trending isn't in the VISIBLE browser's history — the trending
    # preflight captures /trending in the HIDDEN executor's browser, so
    # the visible browser may never have visited it). Without this
    # fallback the avatar stays on the previous repo page and every
    # downstream point cue silently `offscreen_skip`s — verified live
    # 2026-05-28 (no_history → 5 cues skipped, episode dropped).
    # (A) 2026-06-01: FORWARD-ONLY — always `navigate` to /trending, never `back`.
    # `back` was a full GitHub reload that looked flip-floppy (open a repo, then
    # visibly reverse to the board). A deliberate forward navigate reads as the
    # host moving on. `current_url` is no longer consulted for back-vs-navigate.
    page_change_cue = SegmentCue(
        anchor=nav_anchor,
        # Fire the navigate EARLY (-1500ms) so the page is already flipping to
        # /trending as she says "let's see what's trending" — at lead 0 it fired
        # ON the word and the ~1.5s GitHub load landed the page change a couple
        # seconds LATE (operator 2026-06-03; navigate lag mean 1.7s). Mirrors the
        # content navigate's _EPISODE_NAV_CUE_LEAD_MS.
        cue=BrowserCue(op="navigate", target=trending_url, lead_ms=_TRENDING_NAV_CUE_LEAD_MS),
    )
    point_cues = _ground_trending_cue_intents(
        scene, narration, trending_map, nav_anchor=nav_anchor,
    )
    logger.info(
        "autonomous_loop.trending_browse_built page_change_op=%s point_cues=%s "
        "intents=%s",
        page_change_cue.cue.op, len(point_cues),
        len(scene.cue_intents) if scene.cue_intents else 0,
    )
    return SegmentPlan(
        title=scene.beat or "browse",
        narration=narration,
        cues=(page_change_cue,) + point_cues,
        source="transition",
    )


def _build_trending_pick_segment(
    scene: "Scene",
    entry_selector: str,
    *,
    trending_map: "TrendingMap | None" = None,
) -> SegmentPlan:
    """Pick scene + zero or more `point` cues on the entries the LLM
    named, then a late-anchored `click` cue on the chosen entry's link.

    Auto-trims narration to fit the speech cap (same overshooting
    behavior verified on the pick scene too — when the LLM enumerates
    multiple trending entries before naming the pick).

    `entry_selector` is the stable href-ends-with form the trending scout
    captures (`css=a[href$="/owner/name"]`); Playwright resolves it
    against the live /trending page at fire time, so the card position
    can shift without breaking the cue. Anchored late so the click fires
    as the avatar names the pick.

    The `point` cues (when `trending_map` is supplied) fire BEFORE the
    click — the avatar's cursor highlights each named entry in
    narration order, then lands on the picked card."""
    narration = _trim_transition_to_caps(scene, kind="pick")
    # Anchor the click EARLY in pick narration (was: late, via
    # _find_late_anchor). Verified live 2026-05-29: a late-anchored
    # click required the avatar's audio to advance ~12s into pick
    # before navigation could fire. If the audio stalled in that
    # window (which happens when the pusher is upstream-blocked and
    # HeyGen runs out of text), the click NEVER fired, the browser
    # stayed on /trending, the 90s safety timeout eventually dropped
    # the whole authored episode. Anchoring early means the navigation
    # fires within the first second of pick playback — by the time
    # the avatar finishes naming the repo, the page is already loading.
    # The audience reads it as decisive presenting ("Number five,
    # twenty — open-source CRM, let's see what's underneath") rather
    # than as a beat-the-clock click at the end.
    click_anchor = _find_early_anchor(narration)
    click_cue = SegmentCue(
        anchor=click_anchor,
        cue=BrowserCue(op="click", target=entry_selector),
    )
    # Pick scene starts already on /trending (browse already navigated),
    # so no nav-ordering filter is needed for the point cues. But we DO
    # want to drop any point cue whose anchor would fall AFTER the click
    # — pointing at a card after the avatar has already clicked away
    # would land on the wrong page's DOM. With the early-anchored click
    # this filter is more aggressive than before (most point cues would
    # land AFTER the click in narration order) — that's the trade-off.
    # The cursor still does a brief reveal at click time; the rest of
    # pick narration plays while the page loads.
    low_narration = narration.lower()
    click_pos = low_narration.find(click_anchor.lower())
    raw_points = _ground_trending_cue_intents(scene, narration, trending_map)
    point_cues = tuple(
        p for p in raw_points
        if click_pos < 0 or low_narration.find(p.anchor.lower()) < click_pos
    )
    if len(raw_points) != len(point_cues):
        logger.info(
            "autonomous_loop.trending_pick_point_cues_after_click_dropped "
            "raw=%s kept=%s", len(raw_points), len(point_cues),
        )
    logger.info(
        "autonomous_loop.trending_pick_built point_cues=%s intents=%s",
        len(point_cues), len(scene.cue_intents) if scene.cue_intents else 0,
    )
    return SegmentPlan(
        title=scene.beat or "pick",
        narration=narration,
        cues=point_cues + (click_cue,),
        source="transition",
    )


def _is_runway_deferral(reason: str | None) -> bool:
    if not reason:
        return False
    lowered = reason.lower()
    return "runway" in lowered and ("above" in lowered or "threshold" in lowered)


def _is_transient_push_deferral(reason: str | None) -> bool:
    """True for push rejections that are TRANSIENT — wait and retry the SAME
    committed segment rather than failing it + releasing the slot.

    Covers runway-high AND readiness states (player clock / producer session
    not ready, no committed segment ready yet) that resolve on their own as
    the HeyGen session warms up. Pre-fix, the readiness states were recorded as
    browser failures and released the slot, which — with the standby path —
    produced the 2026-05-31 00:39 storm (14,734 standby scenes, never authored,
    because each rejected push freed the planner to enqueue another standby and
    the committed queue then hit its hard cap on a tight loop)."""
    if _is_runway_deferral(reason):
        return True
    if not reason:
        return False
    lowered = reason.lower()
    readiness = (
        "player clock not ready",
        "player_clock_not_ready",
        "producer session not ready",
        "no committed segment ready",
    )
    return any(token in lowered for token in readiness)


def _scene_returns_to_origin(plan: SegmentPlan) -> bool:
    """True when the scene's page-changing cues are balanced — any
    navigation OUT is followed by a return cue (close_tab / back) inside
    the same scene, so the visible browser ends where it started.

    The §7+§8 visit_link grounder always emits paired cues on the SAME
    scene (new_tab → close_tab for off-host visits, click → back for
    on-host visits). Without this check, the demo scene with a visit_link
    blocks additional pushes for ~30s + triggers a stale-snapshot wait
    (verified live 2026-05-28: 3 of 6 ruff scenes never got pushed because
    the demo scene's new_tab+close_tab put the pusher in `planning_blocked`
    + `stale_visible_snapshot_blocked` for 50+ seconds).
    """
    page_ops = [c.cue.op for c in plan.cues if c.cue.op in _PAGE_CHANGING_OPS]
    if not page_ops:
        return True  # no page change at all → trivially returns to origin
    # A scene "returns to origin" when its LAST page-changing cue is a
    # return op. visit_link round-trips fit this: last cue is close_tab
    # or back, fired late in the narration so the avatar lands back on
    # the original page before the scene ends.
    return page_ops[-1] in ("close_tab", "back")


def _scene_blocks_preplanning(plan: SegmentPlan) -> bool:
    # scout_handoff, chat_ack, and transition are all narration-over-
    # navigation scenes that DON'T block preplanning. Why: the next
    # iteration's planner consumes a preflight snapshot of the post-
    # navigation page (set by _preflight_target / trending preflight
    # / chat preflight BEFORE this scene was emitted), so it can plan
    # while the navigate cue is still pending. Without this exception,
    # the planner stalls waiting for the navigate event in the log,
    # which only matters for LLM-authored mid-page scenes.
    # 2026-05-28: "transition" added — TRENDING_BROWSE browse + pick
    # scenes carry source="transition" and the trending preflight
    # already navigated the hidden executor to /trending. The planner
    # was stalling ~25s after browse was pushed (audio finished but
    # cue-fired event lagged) → 60s PBTO storm + dead air verified
    # live this run.
    if plan.source in ("scout_handoff", "chat_ack", "transition"):
        return False
    if not any(c.cue.op in _PAGE_CHANGING_OPS for c in plan.cues):
        return False
    # §7+§8 visit_link round-trips end on the original page; the next
    # scene plans against the same snapshot. Don't block.
    if _scene_returns_to_origin(plan):
        return False
    return True


def _scene_blocks_additional_push(plan: SegmentPlan) -> bool:
    if not any(c.cue.op in _PAGE_CHANGING_OPS for c in plan.cues):
        return False
    # A balanced visit_link/inspect_link round-trip ends on the origin, so it
    # does NOT dirty the visible page for PLANNING — keep it exempt here (the
    # 2026-05-28 fix that stopped 50s text starvation). The "don't run the NEXT
    # scene's cues while still on the destination" requirement (the 04:31 bug)
    # is enforced separately and precisely by the pusher's round-trip return
    # gate (`_inflight_round_trip_return_pending`), which holds the next PUSH
    # until the return cue fires — not by dirtying every page-changing scene.
    if _scene_returns_to_origin(plan):
        return False
    return True


def _scene_is_round_trip_cutaway(plan: SegmentPlan) -> bool:
    """True ONLY for a visit_link/inspect_link cutaway PAIR — the grounder emits
    exactly `click → back` (on-host) or `new_tab → close_tab` (off-host). This
    is the narrow set the pusher gate holds for. Deliberately excludes:
      * a trending browse's single back-to-/trending (one page op),
      * a scout/handoff `navigate → back` (first op is navigate, not click/
        new_tab) — that's a one-way handoff, not a cutaway."""
    page_ops = [c.cue.op for c in plan.cues if c.cue.op in _PAGE_CHANGING_OPS]
    if len(page_ops) < 2:
        return False
    first, last = page_ops[0], page_ops[-1]
    return (first == "click" and last == "back") or (
        first == "new_tab" and last == "close_tab"
    )


def _scene_projected_url(scene: ScenePlannerResult) -> str:
    """Where this scene's page-changing cue is expected to land.

    Prefer an explicit destination target (unambiguous). For a click-into-
    link handoff, google_search, etc. the destination isn't in the cue
    itself, so fall back to the scene's chosen `request.url` (for
    scout_handoff that IS the target). Empty when nothing is knowable —
    the dirty guard then keeps the view dirty until the scene leaves
    `_in_flight` (lifecycle completion/abandonment) rather than a URL
    match it can never satisfy.

    `back` is treated as an explicit destination ONLY when the cue
    carries a target URL. The trending_browse builder sets
    `target=trending_url` on its `back` cue so the executor can fall
    back to a hard navigate if go_back has no history. That target IS
    where the browse scene actually lands — NOT scene.request.url (which
    is the NEXT episode's URL, set by the streaming compile so the
    upcoming pick scene can resolve). Without recognising `back`'s
    target here, browse falls through to request.url, _mark_completed
    sees `projected_url == _episode_repo_url`, and `_episode_in_transitions`
    clears on browse completion instead of pick completion. The pick
    segment carries the click cue that ACTUALLY navigates to the new
    repo, so clearing the flag on browse — before the click has fired —
    lets the divergence guard drop the just-authored episode scenes the
    instant the pick segment finishes (verified live 2026-05-29: ECC,
    twentyhq/twenty, MoneyPrinterTurbo all dropped this way).

    ROUND-TRIP cutaways (2026-05-31): a visit_link/inspect_link scene ENDS on
    the origin, not on its outbound new_tab/click destination. So for a
    >=2-page-op scene whose last op is back/close_tab, the projection is the
    ORIGIN (`request.url`) — UNLESS the return `back` carries an explicit target
    (honor it). Without this, new_tab→close_tab projected to the OUTBOUND tab
    target, so the dirty/return logic cleared mid-cutaway on the destination
    instead of after returning home.
    """
    if _scene_is_round_trip_cutaway(scene.plan):
        # A click+back / new_tab+close_tab cutaway lands back at the ORIGIN,
        # NOT its outbound destination. (navigate→back is NOT a cutaway — it
        # falls through to the explicit-target logic below so navigate wins.)
        return getattr(scene.request, "url", "") or ""
    for sc in scene.plan.cues:
        op = sc.cue.op
        if op in {"navigate", "navigate_address_bar"} and sc.cue.target:
            return sc.cue.target
        if op == "new_tab" and (sc.cue.target or sc.cue.value):
            return sc.cue.target or sc.cue.value or ""
        if op == "back" and sc.cue.target:
            return sc.cue.target
    return getattr(scene.request, "url", "") or ""


# Scout-handoff narration corpus.
#
# Each variant is a (template, anchor) pair. The template gets the
# scout's chosen topic substituted via `{topic}` and serves as the
# 17–21s of speech the avatar delivers WHILE the navigate / visible
# click cue fires. The anchor phrase is where the cue lands.
#
# v3d-style: COMMENTATOR voice, not narrator voice. NO "I am opening",
# NO "moving the camera", NO "loading the next one now". The cursor
# and the page change already tell the audience the transition is
# happening. The host's line is a stream-grade opinion about the
# topic at hand — what makes that kind of repo good or bad, what the
# show looks for in it. Anchored to the topic, not to the mechanism.
_SCOUT_HANDOFF_VARIANTS: tuple[tuple[str, str], ...] = (
    (
        (
            "{topic} is up. The pitch in the link text promised something specific. "
            "The page now has to actually show it. Marketing above the fold counts for "
            "nothing if the install command sits six scrolls below the hero animation. "
            "The receipts decide this one fast."
        ),
        "pitch in the link text",
    ),
    (
        (
            "{topic}. Pitch versus product on stream. The headline never tells the truth — "
            "install lives below the fold or it does not, examples run or they do not, "
            "docs explain or they hide. The page argues for itself in a second."
        ),
        "Pitch versus product",
    ),
    (
        (
            "{topic}. Every public repo runs the same audition: does the README explain what "
            "this thing actually does inside the first viewport, or does it lead with badges "
            "and a sponsor button. Receipts in the first viewport is the only score that ever matters."
        ),
        "audition",
    ),
    (
        (
            "{topic}. Architecture decisions are usually visible in the file tree before any "
            "code reads at all. A docs folder, an examples folder, a single config at the "
            "root — that triangulation tells you whether the author wrote for humans or for the LinkedIn post."
        ),
        "Architecture decisions",
    ),
    (
        (
            "{topic}. The honest test of a public repo lives in the first viewport: claim, "
            "install command, one example, and a maintenance signal. Anything else is wallpaper. "
            "The pitch in the link text is the wrapping; the actual product is one scroll below."
        ),
        "honest test",
    ),
    (
        (
            "{topic} is on screen. The receipts that actually matter are the install command, "
            "the demo link if any exists, the docs path, and whether the last commit landed "
            "this month. Everything else is GitHub chrome and gets ignored on this show today."
        ),
        "receipts that actually matter",
    ),
)


def _pick_scout_handoff_variant(
    *,
    topic: str,
    recent_spoken_texts: tuple[str, ...],
    used_phrases: tuple[str, ...],
    last_used: list[int],
) -> tuple[int, bool]:
    """Return (variant_index, was_emergency).

    Iterates variants in least-recently-used order and runs the same
    `check_narration` validator the planner uses against each candidate
    (with the actual topic substituted in). Returns the first variant
    that passes. If all variants fail, returns the absolute-LRU variant
    with `was_emergency=True` so the caller can log the emergency path.

    Pure-ish: reads but does not write `last_used`. The caller is
    responsible for updating it after the pick (matches the
    safe_fallback pattern).
    """
    order = sorted(range(len(_SCOUT_HANDOFF_VARIANTS)), key=lambda i: last_used[i])
    recent = list(recent_spoken_texts)
    for idx in order:
        template, _anchor = _SCOUT_HANDOFF_VARIANTS[idx]
        candidate = template.format(topic=topic)
        verdict = check_narration(
            candidate,
            recent_spoken_texts=recent,
            used_phrases=used_phrases,
        )
        if verdict.ok:
            return idx, False
    return order[0], True


def _visible_link_target_for_url(
    target_url: str, snapshot: PageSnapshot | None
) -> dict | None:
    """Return the viewport element whose href matches `target_url`.

    Same matching semantics as the planner's visible-link gate: exact
    URL match after lowercasing + http/https collapse + trailing-slash
    strip + click/navigate affordance required. Used by the scout-
    handoff builder to swap `navigate` → `click element:N` when the
    target is already reachable by clicking a visible link.
    """
    if snapshot is None or not snapshot.viewport_elements:
        return None
    normalised_target = _normalize_url_for_match(target_url)
    if not normalised_target:
        return None
    for elem in snapshot.viewport_elements:
        if not isinstance(elem, dict):
            continue
        href = elem.get("href")
        if not isinstance(href, str) or not href:
            continue
        if _normalize_url_for_match(href) != normalised_target:
            continue
        affordances = elem.get("affordances") or []
        if not isinstance(affordances, (list, tuple)):
            continue
        if any(a in {"click", "navigate"} for a in affordances):
            return elem
    return None


def _browse_board_url(trending_map) -> str:
    """The board URL the browse/pick transition must navigate to: the chosen
    map's full `source_url` (e.g. /trending/go?since=weekly), falling back to
    the period URL only when source_url is absent (older maps / tests). Keeping
    the browse on the SAME board the repo came from is what makes the pick's
    `href$="/owner/name"` click selector land (B, 2026-05-31)."""
    src = (getattr(trending_map, "source_url", "") or "").strip()
    if src:
        return src
    return _trending_url_for_period(getattr(trending_map, "period", "today"))[1]


def _normalize_url_for_match(url: str) -> str:
    u = (url or "").strip().lower()
    if u.startswith("https://"):
        u = "http://" + u[len("https://"):]
    if u.endswith("/") and len(u) > len("http://") + 1:
        u = u.rstrip("/")
    return u


def _repo_slug_from_url(url: str) -> str:
    """Best-effort `owner/name` slug from a github repo URL.

    Used by Plan 6's ShowLedger to record a short identifier per episode
    (so the rendered memory block reads `vercel/next.js` rather than the
    full URL). Falls back to the raw URL if the path doesn't have at
    least two segments — that includes non-repo pages like
    `github.com/trending`, which the caller should not be recording
    anyway, but the fallback keeps us crash-safe.
    """
    try:
        from urllib.parse import urlparse

        parts = [p for p in urlparse(url).path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    except Exception:  # noqa: BLE001
        pass
    return url


def _build_scout_handoff_scene(
    *,
    current_page: PageSnapshot,
    target_url: str,
    topic: str,
    fallback_url: str,
    source_label: str,
    raw_response: str,
    variant_index: int = 0,
) -> ScenePlannerResult:
    template, anchor = _SCOUT_HANDOFF_VARIANTS[variant_index]
    narration = template.format(topic=topic)
    # 3d-2: visible-link rewrite. If the scout's target URL is already
    # clickable as a visible link on the current page, swap the
    # `navigate` cue for a `click` on the visible element. The
    # narration stays the same (variant template), so word_tracker
    # timing is unchanged; the audience just sees the cursor click a
    # real link instead of the page jumping mid-sentence. Runs AFTER
    # the README-on-root and host-lock checks upstream (3d-3, 3d-1).
    visible = _visible_link_target_for_url(target_url, current_page)
    if visible is not None and visible.get("index") is not None:
        # Use an href-based CSS selector instead of element:N. Why:
        # element:N is a snapshot-time INDEX into the viewport_elements
        # list. Between scout (when the index was assigned) and click
        # execution (which can be 30-60s later, while seed_text plays
        # and IdleWander scrolls the page), the page DOM can reshuffle
        # — on GitHub trending, the index ordering changes as elements
        # scroll in/out of viewport. Live regression 2026-05-26 09:55:
        # scout picked Lum1104 at element:3, but by click time element:3
        # resolved to rohitg00, and the cursor clicked the wrong repo.
        # An href-based selector is stable: Playwright re-resolves it
        # against current DOM at click time, finding the anchor by its
        # href regardless of reflow. If the anchor disappears entirely
        # (page truly changed), the click fails cleanly rather than
        # clicking a wrong neighbor.
        # Use ends-with match against the URL's PATH, not the full
        # absolute URL. Why: CSS attribute selectors match the LITERAL
        # `href` attribute value. GitHub emits relative hrefs:
        #   <a href="/Lum1104/Understand-Anything">  (literal)
        # Not the resolved absolute URL. Live-tested 2026-05-26:
        #   a[href="https://github.com/Lum1104/..."]  → 0 matches (BROKEN)
        #   a[href$="/Lum1104/..."]                   → 1 match (WORKS)
        # The $= ends-with form also matches absolute hrefs (if a site
        # uses them) since "https://...path" still ends with "/path".
        target_path = urlparse(target_url).path or target_url
        handoff_cue = BrowserCue(
            op="click",
            target=f"css=a[href$={json.dumps(target_path)}]",
        )
    else:
        handoff_cue = BrowserCue(op="navigate", target=target_url)
    plan = SegmentPlan(
        title=f"Open {topic}",
        narration=narration,
        cues=(
            SegmentCue(
                anchor=anchor,
                cue=handoff_cue,
            ),
        ),
        source="scout_handoff",
    )
    request = BrowserSceneRequest(
        url=target_url,
        topic=topic,
        fallback_url=fallback_url,
        source_label=source_label or "scout",
        snapshot=current_page,
    )
    return ScenePlannerResult(
        request=request,
        plan=plan,
        raw_response=raw_response,
    )


def _post_bridge_early_anchor(narration: str) -> str:
    """Early anchor for the browse `navigate`-to-/trending cue, placed AFTER the
    opening sentence when there is one.

    The TRENDING_BROWSE narration is prefixed with a deterministic prior-repo
    bridge (`force_prior_bridge` — e.g. "Svelte closed out at 78."). Anchoring
    the page-flip in that first sentence flips to /trending WHILE the avatar is
    still summarizing the PREVIOUS repo — the "on trending while still talking
    about the repo" bug (verified live 2026-06-01: the nav anchor landed in the
    bridge sentence). Keep the bridge on the prior repo's page; fire the nav at
    the START of the browse patter (sentence 2). Single-sentence narrations have
    no bridge to clear → fall back to the plain early anchor."""
    text = (narration or "").strip()
    # End of the first sentence (the prior-repo bridge): a . ! ? + whitespace.
    split_at = -1
    for i in range(len(text) - 1):
        if text[i] in ".!?" and text[i + 1].isspace():
            split_at = i + 1
            break
    if split_at > 0 and text[split_at:].strip():
        # Anchor on the LAST word(s) of the bridge sentence. word_tracker fires a
        # marker at the anchor's START position, so anchoring on the bridge's
        # tail flips the page right AS the bridge finishes: the bridge is spoken
        # on the prior repo, then the body (browse patter + entry point cues)
        # plays on /trending — and those point cues, all positioned AFTER this
        # anchor, survive the before-nav ordering filter.
        first = text[:split_at].rstrip(" .!?")
        words = first.split()
        if words:
            tail = " ".join(words[-2:]) if len(words) >= 2 else words[-1]
            if tail and tail in text:
                return tail
    return _find_early_anchor(narration)


def _find_early_anchor(narration: str) -> str:
    """Pick an anchor phrase near the START of a transition narration.

    Used for TRENDING_BROWSE's `browse` scene navigate cue: anchoring it
    LATE proved fragile in live runs (2026-05-28) — when word_tracker
    drifts or hits prefix_timeout late in a scene, the late-anchored
    marker never fires and the visible browser stays on the previous
    page, causing pick to click on the wrong DOM. Firing the navigate
    early (~25% into the narration) gives the page ~10-15s to load
    before the pick scene speaks, AND keeps the navigate cue well
    inside the window word_tracker can reliably resolve.

    Returns a substring of the first ~25% of the narration, trying common
    early phrases first ("alright", "let's", "okay", first comma/period).
    Falls back to the first 3 words.
    """
    text = (narration or "").strip()
    if not text:
        return "."
    # First sentence boundary inside the first quarter — the avatar will
    # naturally pause there, and that's a clean place to flip the page.
    quarter = max(20, len(text) // 4)
    head = text[:quarter]
    # Cue fires on a substring that exists IN the narration. Prefer the
    # FIRST punctuation pause inside the head; failing that, the first
    # few words.
    for sep in (". ", ", ", " — ", " - "):
        idx = head.find(sep)
        if 0 < idx < quarter - 2:
            # Anchor on the word just before the separator (single word,
            # so word_tracker prefix-matches it cleanly).
            phrase = head[:idx].split()[-1].strip(".,;:—-()'\"")
            if phrase:
                return phrase
    # Fallback: third word in. Single word, less likely to fragment.
    words = [w.strip(".,;:—-()'\"") for w in text.split() if w.strip(".,;:—-()'\"")]
    if len(words) >= 3:
        return words[2]
    if words:
        return words[0]
    return text


def _find_late_anchor(narration: str) -> str:
    """Pick an anchor phrase near the END of a chat-ack narration.

    The navigate cue should fire as the avatar finishes speaking — the
    transition is the punctuation. We try a few common late-narration
    phrases first; if none appear in the actual text, fall back to the
    last meaningful word.

    Used only for chat-ack scenes. The autonomous planner's authored
    cues set their own anchors per scene.
    """
    text = (narration or "").strip()
    if not text:
        return "claims."
    lowered = text.lower()
    # Phrases that the ack templates / LLM examples tend to end on.
    # Listed in reverse-occurrence priority — pick the phrase closest
    # to the end so the cue fires as late as possible.
    candidates = (
        "what shows up",
        "what it claims",
        "the receipts",
        "the page either earns",
        "let's roll",
        "let's see",
        "let's find out",
        "earns the pitch",
        "wearing a blazer",
        "earns the reputation",
        "see what's real",
        "see what we",
        "go.",
        "here we go",
        "ahead",
    )
    best_offset = -1
    best_phrase = ""
    for phrase in candidates:
        # Find LAST occurrence so the cue fires near the actual end.
        idx = lowered.rfind(phrase)
        if idx > best_offset:
            best_offset = idx
            best_phrase = text[idx : idx + len(phrase)]
    if best_phrase:
        return best_phrase
    # Fallback: the LAST word in the narration (no joining). Returning
    # "HTML Sure" from "HTML. Sure." breaks the anchor-in-narration
    # validator because punctuation between the two words is lost in the
    # join — verified live 2026-05-28 with the twentyhq/twenty browse
    # scene. Single-word anchor is always a substring of the narration.
    words = [w.strip(".,;:—-()'\"!?") for w in text.split() if w.strip(".,;:—-()'\"!?")]
    if words:
        return words[-1]
    return text


def _scout_hint(url: str, *, topic: str) -> str:
    return (
        f"Scout phase already opened {url} for topic {topic}. "
        "Author the spoken scene from the current observed page and viewport. "
        "Keep url as the current page unless the page is blocked."
    )


def _preflight_hint(url: str, *, topic: str) -> str:
    return (
        f"Shadow preflight loaded {url} for topic {topic}. "
        "Author the next scene from this hidden preflight snapshot. "
        "The visible browser is expected to navigate there via the prior timed handoff cue; "
        "do not add another opening navigate cue unless the page appears mismatched."
    )


def _seed_prompt_memory(config: AutonomousLoopConfig) -> PromptMemory:
    return PromptMemory(
        current_state="Autonomous loop is starting its first scene.",
        recent_summary="No prior scenes yet.",
        long_summary="The single-scene autonomous loop has been verified end-to-end against real HeyGen canary.",
        durable_rules=config.durable_rules,
    )
