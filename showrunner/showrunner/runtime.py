"""Minimal showrunner runtime coordinator."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .buffer_policy import (
    BufferDecision,
    BufferPolicy,
    BufferSnapshot,
    EventDisposition,
    decide_buffer_actions,
    event_disposition,
)
from .commit_queue import CommitQueue, PlannedSegment
from .producer_client import ProducerAppendResult
from .segment_plan import SegmentPlan, SegmentPlanError, compile_segment


class ProducerLike(Protocol):
    async def runway(self) -> dict[str, Any]: ...

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0) -> ProducerAppendResult: ...


def _coerce_real_buffer(value: Any) -> float | None:
    """Normalize the producer's `player_buffer_ahead_sec` to a float or None.

    The field is None on older wrappers / before any buffered range exists, and
    occasionally absent. Never raise on a malformed value — a bad reading just
    falls back to the script-runway gate."""
    if isinstance(value, bool):  # bool is an int subclass; reject it explicitly
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


@dataclass(frozen=True)
class PushResult:
    pushed: bool
    reason: str
    segment_id: str | None = None
    runway_sec: float | None = None


@dataclass(frozen=True)
class RuntimeStatus:
    """Current pacing state for the showrunner loop.

    This is the control-plane answer to "can I safely speak something new
    soon?" It keeps chat/events from blindly entering a stale speech buffer.
    """

    snapshot: BufferSnapshot
    decision: BufferDecision
    event_disposition: EventDisposition
    event_speak_eta_sec: float
    producer_payload: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "draft_backlog_sec": self.snapshot.draft_backlog_sec,
            "committed_queue_sec": self.snapshot.committed_queue_sec,
            "heygen_runway_sec": self.snapshot.heygen_runway_sec,
            "speak_eta_for_new_commit_sec": self.snapshot.speak_eta_for_new_commit_sec,
            "event_disposition": self.event_disposition.value,
            "event_speak_eta_sec": self.event_speak_eta_sec,
            "actions": [action.value for action in self.decision.actions],
            "reasons": list(self.decision.reasons),
            "producer": self.producer_payload,
        }


class ShowrunnerRuntime:
    """Coordinates the first safe loop: plan -> commit -> push when runway is low."""

    def __init__(
        self,
        *,
        queue: CommitQueue,
        producer: ProducerLike,
        policy: BufferPolicy = BufferPolicy(),
        on_segment_pushed: Callable[[PlannedSegment], Awaitable[None]] | None = None,
    ):
        self._queue = queue
        self._producer = producer
        self._policy = policy
        self._on_segment_pushed = on_segment_pushed

    @property
    def policy(self) -> BufferPolicy:
        return self._policy

    def accept_plan(
        self,
        plan: SegmentPlan,
        *,
        segment_id: str | None = None,
        extra_known_slugs=(),
    ):
        resolved_segment_id = segment_id or ""
        try:
            # extra_known_slugs (active repo + trending slugs) lets the spoken
            # narration drop compact "owner/repo" slugs even when no cue
            # references them — the TTS text, not just logs, stays clean.
            # drop_unresolved_cues: keep a scene whose narration is fine but one
            # cue's anchor won't resolve (drop just that cue) rather than
            # rejecting the whole segment. Matches the grounder's dry-run.
            compiled = compile_segment(
                plan, extra_known_slugs=extra_known_slugs, drop_unresolved_cues=True
            )
        except SegmentPlanError as e:
            from .commit_queue import CommitResult

            return CommitResult(
                accepted=False,
                segment_id=resolved_segment_id,
                reason=str(e),
            )
        planned = self._queue.plan(compiled, segment_id=segment_id)
        return self._queue.commit(planned)

    def discard_committed(self, segment_id: str) -> int:
        """Roll back a committed-but-unpushed segment by id (after a
        non-deferral push rejection) so it can't leak in the CommitQueue and
        eventually trip the committed-queue hard cap. Returns count removed."""
        return self._queue.discard(segment_id)

    async def status(self, *, draft_backlog_sec: float = 0.0, event_priority: str = "normal") -> RuntimeStatus:
        runway = await self._producer.runway()
        runway_sec = float(runway.get("runway_sec", 0.0))
        snapshot = BufferSnapshot(
            draft_backlog_sec=draft_backlog_sec,
            committed_queue_sec=self._queue.committed_speech_sec,
            heygen_runway_sec=runway_sec,
            real_buffer_sec=_coerce_real_buffer(runway.get("player_buffer_ahead_sec")),
        )
        disposition, eta = event_disposition(snapshot, priority=event_priority, policy=self._policy)
        return RuntimeStatus(
            snapshot=snapshot,
            decision=decide_buffer_actions(snapshot, policy=self._policy),
            event_disposition=disposition,
            event_speak_eta_sec=eta,
            producer_payload=runway,
        )

    async def push_next_if_needed(self, *, force: bool = False, final: bool = False) -> PushResult:
        """Push the next committed segment if HeyGen is hungry.

        When `force=True`, the runtime's own LOW-water runway gate AND the
        max_runway_sec passed to HeyGen are bypassed. Used by the loop's
        runway-gate timeout escape — when the runway estimate is
        diverged from reality (e.g., HeyGen's TTS pipeline stalled
        upstream while still reporting "63s of audio queued"), the
        loop times out at its own gate and force-pushes anyway. Worst
        case we over-commit one scene; typical case the forced push
        un-sticks the show and HeyGen accepts.

        The HIGH-water cap (`heygen_target_high_sec`) is an ABSOLUTE backstop
        (2026-06-02): no push lands when the player-clock runway is at/above the
        cap, even under `force` — the only exemption is `final=True` (session
        finalize). This is the structural stop that prevents the buffer
        overshoot; the loop's gate enforces the same cap, this is defense in
        depth so a stray force can't balloon the buffer.
        """
        runway = await self._producer.runway()
        runway_sec = float(runway.get("runway_sec", 0.0))
        session_id = runway.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return PushResult(pushed=False, reason="producer session not ready", runway_sec=runway_sec)
        if runway.get("player_clock_ready") is False:
            return PushResult(pushed=False, reason="player clock not ready", runway_sec=runway_sec)

        # When the words SSE goes stale, M1's runway falls back to
        # producer_estimate_fuse which clamps at 60s (above target_high=55s).
        # Both gates below would then block ALL pushes permanently, starving
        # HeyGen's TTS pipeline and crashing the GPU inference worker after a
        # 30-min audio starvation timeout (verified 2026-06-10: both dark
        # spells were caused by this exact sequence). When the fuse is active
        # we cannot measure real runway — bypass the gates and use force-mode
        # max_runway so text keeps flowing at a conservative pace.
        fuse_active = runway.get("runway_clock_source") == "producer_estimate_fuse"

        # High-water cap — absolute, applies even under force; only final pushes
        # bypass it. `runway_sec` is the player-clock runway (real buffered
        # audio / time-to-air).
        high_water = getattr(self._policy, "heygen_target_high_sec", 55.0)
        if not final and not fuse_active and runway_sec >= high_water:
            return PushResult(
                pushed=False,
                reason="heygen runway at/above high-water cap",
                runway_sec=runway_sec,
            )
        # Normal cadence is governed solely by the script runway: push at/below
        # the threshold, withhold above it. The real decoded-video buffer is NOT
        # a standalone trigger here (2026-06-01 Option A): HeyGen decodes just
        # ahead of playback, so the decoded buffer is structurally a few seconds
        # and a low reading is ~always true — treating it as a trigger ran the
        # runway to 284s / in_flight=19 with no back-pressure. A genuine stall
        # (player currentTime frozen while the text runway reads high) is
        # detected by the loop's gate, which `force`s the push through this
        # check. So the only ways past this gate are a low script runway, an
        # explicit force, or fuse_active (words SSE stale — see above).
        if not force and not fuse_active and runway_sec > self._policy.heygen_push_below_sec:
            return PushResult(pushed=False, reason="heygen runway above push threshold", runway_sec=runway_sec)

        next_segment = self._queue.peek_next_for_speech()
        if next_segment is None:
            return PushResult(pushed=False, reason="no committed segment ready", runway_sec=runway_sec)

        # When forcing, pass the LARGEST max_runway_sec M1 will accept so its
        # server-side runway check accepts even when the player-clock runway is
        # high (a stall / currentTime-reset overstatement). Otherwise pass the
        # policy threshold so HeyGen's check stays consistent with ours.
        #
        # Must satisfy M1's `/producer/push_segment` schema: max_runway_sec has
        # `le=300.0`. 2026-05-29 used `float('inf')` (→ invalid JSON `Infinity`),
        # 2026-05-31 used 86_400.0 — which is FINITE but violates `le=300.0`, so
        # M1 returned HTTP 422 and the forced push was abandoned, silencing the
        # show (verified live: auto-40122cf8-0005 segment_abandoned with
        # "Input should be less than or equal to 300 ... input 86400.0"). 300 is
        # well above any real runway (≈ max_in_flight × scene length) so it
        # bypasses the check while staying schema-valid.
        _RUNWAY_FORCE_OVERRIDE = 300.0  # == M1's max_runway_sec ceiling (le=300)
        max_runway_for_push = (
            _RUNWAY_FORCE_OVERRIDE if (force or fuse_active) else self._policy.heygen_push_below_sec
        )
        append_result = await self._producer.append_segment(
            next_segment,
            max_runway_sec=max_runway_for_push,
        )
        if not append_result.accepted:
            return PushResult(
                pushed=False,
                reason=append_result.reason or "producer did not accept segment",
                runway_sec=append_result.runway_sec,
            )
        spoken = self._queue.pop_for_speech()
        if spoken is not None and self._on_segment_pushed is not None:
            await self._on_segment_pushed(spoken)
        return PushResult(
            pushed=True,
            reason="pushed committed segment to producer",
            segment_id=spoken.segment_id if spoken is not None else next_segment.segment_id,
            runway_sec=runway_sec,
        )
