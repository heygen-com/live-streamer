import json

import pytest

from showrunner.buffer_policy import BufferAction, BufferPolicy, EventDisposition
from showrunner.commit_queue import CommitQueue
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.producer_client import ProducerAppendResult, ProducerClientError
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import DEFAULT_WORDS_PER_SECOND, MAX_SEGMENT_SPEECH_SEC, parse_segment_plan


class FakeProducer:
    def __init__(
        self,
        *,
        runway_sec: float = 0.0,
        fail_append: bool = False,
        accept_append: bool = True,
        session_id: str | None = "stream-1",
    ):
        self.runway_sec = runway_sec
        self.fail_append = fail_append
        self.accept_append = accept_append
        self.session_id = session_id
        self.appended = []

    async def runway(self):
        return {"runway_sec": self.runway_sec, "queue_depth_sentences": 0, "session_id": self.session_id}

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
        if self.fail_append:
            raise ProducerClientError("boom")
        self.appended.append(segment)
        if not self.accept_append:
            return ProducerAppendResult(False, self.runway_sec, 0, 0, "stream-1", reason="runway_above_direct_push_threshold")
        return ProducerAppendResult(True, self.runway_sec, 1, 1, "stream-1")


def _plan():
    return parse_segment_plan(
        json.dumps({
            "title": "Pricing scan",
            "narration": "I am opening the pricing page now.",
            "cues": [{"anchor": "pricing page", "op": "click", "target": "Pricing nav"}],
        })
    )


def _long_plan():
    words_needed = int(MAX_SEGMENT_SPEECH_SEC * DEFAULT_WORDS_PER_SECOND) + 10
    return parse_segment_plan(
        json.dumps({
            "title": "Too long",
            "narration": " ".join(["word"] * words_needed),
            "cues": [],
        })
    )


def test_accept_plan_commits_through_gate(tmp_path):
    event_log = EventLog(tmp_path / "events.db")
    event_log.open()
    try:
        queue = CommitQueue(event_log=event_log)
        runtime = ShowrunnerRuntime(queue=queue, producer=FakeProducer())

        result = runtime.accept_plan(_plan(), segment_id="seg-1")

        assert result.accepted is True
        assert queue.size == 1
        assert event_log.by_type(EventType.SEGMENT_COMMITTED)[0]["segment_id"] == "seg-1"
    finally:
        event_log.close()


def test_accept_plan_rejects_overlong_segment_without_committing():
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=FakeProducer())

    result = runtime.accept_plan(_long_plan(), segment_id="too-long")

    assert result.accepted is False
    assert result.segment_id == "too-long"
    assert "too long" in result.reason
    assert queue.size == 0


@pytest.mark.asyncio
async def test_push_next_uses_runway_only_and_ignores_extra_debug_fields():
    # 65s runway is above push_below_sec=55 (no push) and below
    # target_high_sec=80 (no aggressive wait) — purely in the
    # neutral band, which is what this test is checking.
    producer = FakeProducer(runway_sec=65.0)

    async def runway_with_extra_fields():
        return {"runway_sec": 65.0, "queue_depth_sentences": 0, "session_id": "stream-1", "legacy_field": "ignored"}

    producer.runway = runway_with_extra_fields
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "heygen runway above push threshold"
    assert producer.appended == []


@pytest.mark.asyncio
async def test_status_reports_buffer_actions_and_normal_event_eta():
    producer = FakeProducer(runway_sec=10.0)
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    status = await runtime.status(draft_backlog_sec=30.0)

    assert status.snapshot.draft_backlog_sec == 30.0
    assert status.snapshot.committed_queue_sec == queue.committed_speech_sec
    assert status.snapshot.heygen_runway_sec == 10.0
    assert BufferAction.DRAFT_MORE in status.decision.actions
    assert BufferAction.PUSH_TO_HEYGEN in status.decision.actions
    assert status.event_disposition == EventDisposition.VOICE_NOW
    assert status.event_speak_eta_sec == round(10.0 + queue.committed_speech_sec, 2)
    assert status.producer_payload["runway_sec"] == 10.0

    payload = status.to_payload()
    assert payload["event_disposition"] == "voice_now"
    assert payload["actions"] == [action.value for action in status.decision.actions]
    assert payload["speak_eta_for_new_commit_sec"] == status.snapshot.speak_eta_for_new_commit_sec


@pytest.mark.asyncio
async def test_status_routes_normal_event_to_visual_only_when_eta_is_too_high():
    policy = BufferPolicy(max_voice_eta_normal_sec=10.0, committed_max_sec=120.0)
    producer = FakeProducer(runway_sec=30.0)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    status = await runtime.status(event_priority="normal")

    assert status.event_disposition == EventDisposition.VISUAL_ONLY
    assert status.event_speak_eta_sec > policy.max_voice_eta_normal_sec


@pytest.mark.asyncio
async def test_status_routes_high_priority_event_to_recap_when_eta_is_too_high():
    policy = BufferPolicy(max_voice_eta_high_sec=10.0, committed_max_sec=120.0)
    producer = FakeProducer(runway_sec=30.0)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    status = await runtime.status(event_priority="high")

    assert status.event_disposition == EventDisposition.RECAP_LATER
    assert status.event_speak_eta_sec > policy.max_voice_eta_high_sec


@pytest.mark.asyncio
async def test_push_next_waits_when_heygen_runway_is_high():
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=FakeProducer(runway_sec=60.0))
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "heygen runway above push threshold"
    assert queue.size == 1


@pytest.mark.asyncio
async def test_push_next_waits_when_producer_session_is_not_ready():
    producer = FakeProducer(runway_sec=0.0, session_id=None)
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "producer session not ready"
    assert producer.appended == []
    assert queue.size == 1


@pytest.mark.asyncio
async def test_push_next_waits_when_player_clock_is_not_ready():
    producer = FakeProducer(runway_sec=10.0)

    async def runway_without_player_clock():
        return {
            "runway_sec": 10.0,
            "queue_depth_sentences": 0,
            "session_id": "stream-1",
            "player_clock_ready": False,
            "player_clock_reason": "missing",
        }

    producer.runway = runway_without_player_clock
    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "player clock not ready"
    assert producer.appended == []
    assert queue.size == 1


@pytest.mark.asyncio
async def test_push_next_does_not_push_on_low_real_buffer_without_force():
    """2026-06-01 Option A: the real decoded buffer is structurally low (HeyGen
    decodes just ahead of playback), so it is NOT a standalone push trigger in
    the runtime — treating it as one ran the runway to 284s / in_flight=19. With
    the script runway above the threshold and no force, the runtime withholds
    regardless of how empty the decoded buffer is. A genuine stall is handled by
    the loop's gate forcing the push (covered below)."""
    producer = FakeProducer(runway_sec=120.0)

    async def runway_high_empty_buffer():
        return {
            "runway_sec": 120.0,  # above push_below — plenty of text queued
            "queue_depth_sentences": 0,
            "session_id": "stream-1",
            "player_clock_ready": True,
            "player_buffer_ahead_sec": 0.04,  # structurally low, as always
        }

    producer.runway = runway_high_empty_buffer
    policy = BufferPolicy(heygen_push_below_sec=55.0, real_buffer_floor_sec=10.0)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "heygen runway above push threshold"
    assert producer.appended == []


@pytest.mark.asyncio
async def test_push_next_force_pushes_through_high_runway():
    """The loop's gate detects a genuine stall (currentTime frozen) and forces
    the push; the runtime must honor force and feed even though the script
    runway reads high."""
    producer = FakeProducer(runway_sec=120.0)

    async def runway_high():
        return {
            "runway_sec": 120.0,
            "queue_depth_sentences": 0,
            "session_id": "stream-1",
            "player_clock_ready": True,
            "player_buffer_ahead_sec": 0.04,
        }

    producer.runway = runway_high
    policy = BufferPolicy(heygen_push_below_sec=55.0, real_buffer_floor_sec=10.0)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed(force=True)

    assert result.pushed is True
    assert result.segment_id == "seg-1"
    assert producer.appended[0].segment_id == "seg-1"


@pytest.mark.asyncio
async def test_push_next_withholds_when_both_script_runway_and_real_buffer_healthy():
    producer = FakeProducer(runway_sec=60.0)

    async def runway_healthy():
        return {
            "runway_sec": 60.0,
            "queue_depth_sentences": 0,
            "session_id": "stream-1",
            "player_clock_ready": True,
            "player_buffer_ahead_sec": 30.0,  # buffer well above the floor
        }

    producer.runway = runway_healthy
    policy = BufferPolicy(heygen_push_below_sec=55.0, real_buffer_floor_sec=5.0)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "heygen runway above push threshold"
    assert producer.appended == []


def test_buffer_policy_pushes_on_low_real_buffer_above_script_threshold():
    from showrunner.buffer_policy import BufferSnapshot, decide_buffer_actions

    policy = BufferPolicy(heygen_push_below_sec=20.0, real_buffer_floor_sec=5.0)
    snapshot = BufferSnapshot(
        draft_backlog_sec=200.0,
        committed_queue_sec=24.0,
        heygen_runway_sec=50.0,  # above the script push threshold
        real_buffer_sec=0.04,    # but the real decoded buffer is empty
    )
    decision = decide_buffer_actions(snapshot, policy=policy)
    assert BufferAction.PUSH_TO_HEYGEN in decision.actions
    assert "real video buffer below floor" in decision.reasons


def test_buffer_policy_none_real_buffer_leaves_script_gate_unchanged():
    from showrunner.buffer_policy import BufferSnapshot, decide_buffer_actions

    policy = BufferPolicy(heygen_push_below_sec=20.0, real_buffer_floor_sec=5.0)
    snapshot = BufferSnapshot(
        draft_backlog_sec=200.0,
        committed_queue_sec=24.0,
        heygen_runway_sec=50.0,
        real_buffer_sec=None,  # unavailable → must NOT trigger a push
    )
    decision = decide_buffer_actions(snapshot, policy=policy)
    assert BufferAction.PUSH_TO_HEYGEN not in decision.actions


@pytest.mark.asyncio
async def test_push_next_appends_and_marks_speaking_when_runway_is_low(tmp_path):
    event_log = EventLog(tmp_path / "events.db")
    event_log.open()
    try:
        producer = FakeProducer(runway_sec=10.0)
        queue = CommitQueue(event_log=event_log)
        runtime = ShowrunnerRuntime(queue=queue, producer=producer)
        assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

        result = await runtime.push_next_if_needed()

        assert result.pushed is True
        assert result.segment_id == "seg-1"
        assert queue.size == 0
        assert producer.appended[0].segment_id == "seg-1"
        assert event_log.by_type(EventType.SEGMENT_SPEAKING)[0]["segment_id"] == "seg-1"
    finally:
        event_log.close()


@pytest.mark.asyncio
async def test_push_next_notifies_word_tracker_handoff_after_append():
    producer = FakeProducer(runway_sec=10.0)
    pushed_segments = []

    async def on_segment_pushed(segment):
        pushed_segments.append(segment)

    queue = CommitQueue()
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, on_segment_pushed=on_segment_pushed)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is True
    assert [segment.segment_id for segment in pushed_segments] == ["seg-1"]
    assert pushed_segments[0].compiled.markers_json()


@pytest.mark.asyncio
async def test_push_next_keeps_segment_queued_when_append_fails():
    producer = FakeProducer(runway_sec=10.0, fail_append=True)
    queue = CommitQueue(policy=BufferPolicy(committed_max_sec=90))
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    with pytest.raises(ProducerClientError):
        await runtime.push_next_if_needed()

    assert queue.size == 1


@pytest.mark.asyncio
async def test_push_next_keeps_segment_queued_when_producer_defers_for_runway_race():
    producer = FakeProducer(runway_sec=10.0, accept_append=False)
    queue = CommitQueue(policy=BufferPolicy(committed_max_sec=90))
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    result = await runtime.push_next_if_needed()

    assert result.pushed is False
    assert result.reason == "runway_above_direct_push_threshold"
    assert queue.size == 1


@pytest.mark.asyncio
async def test_push_next_force_bypasses_runway_check_and_appends():
    """Plan: the runway-gate force-push escape. When the showrunner's
    own runway-gate times out (HeyGen runway estimate diverged from
    reality — TTS pipeline stalled), the loop calls push_next_if_needed
    with force=True. That MUST bypass BOTH the runtime's runway gate
    AND the max_runway_sec we pass to the producer, otherwise we'd
    just hit the same gate one layer down and stay deadlocked."""
    # Runway high enough that the normal gate would reject.
    producer = FakeProducer(runway_sec=80.0, accept_append=True)
    queue = CommitQueue(policy=BufferPolicy(committed_max_sec=90))
    runtime = ShowrunnerRuntime(queue=queue, producer=producer)
    assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True

    # Without force, the runtime's own gate refuses.
    result_normal = await runtime.push_next_if_needed()
    assert result_normal.pushed is False
    assert "above push threshold" in (result_normal.reason or "")
    assert queue.size == 1

    # With force, the gate is bypassed and the producer is called.
    result_force = await runtime.push_next_if_needed(force=True)
    assert result_force.pushed is True
    assert len(producer.appended) == 1


@pytest.mark.asyncio
async def test_push_next_force_uses_json_safe_max_runway_sec():
    """Regression for 2026-05-29 AND 2026-05-31:

    - 2026-05-29: `float('inf')` serialized to invalid JSON `Infinity`.
    - 2026-05-31: `86_400.0` was finite but VIOLATED M1's
      `/producer/push_segment` schema (`max_runway_sec` has `le=300.0`), so M1
      returned HTTP 422 and the forced push was abandoned — silencing the show.

    The override must be finite, large enough to bypass the normal runway
    check, AND <= M1's 300s ceiling."""
    import json as _json
    import math
    captured: dict = {}

    class _CapturingProducer(FakeProducer):
        async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
            captured["max_runway_sec"] = max_runway_sec
            return await super().append_segment(segment, max_runway_sec=max_runway_sec)

    policy = BufferPolicy(committed_max_sec=90)
    producer = _CapturingProducer(runway_sec=80.0, accept_append=True)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    runtime.accept_plan(_plan(), segment_id="seg-1")

    await runtime.push_next_if_needed(force=True)

    forwarded = captured["max_runway_sec"]
    assert math.isfinite(forwarded), "max_runway_sec must be finite — Infinity breaks JSON"
    # Above the normal push threshold (so it bypasses the runway gate)...
    assert forwarded > policy.heygen_push_below_sec
    # ...but WITHIN M1's schema ceiling (le=300.0), or M1 returns HTTP 422.
    assert forwarded <= 300.0
    payload = _json.dumps({"max_runway_sec": forwarded})
    assert "Infinity" not in payload and "NaN" not in payload


_M1_MAX_RUNWAY_CEILING = 300.0  # stream_orchestrator _ProducerPushSegmentRequest: le=300.0


@pytest.mark.asyncio
async def test_force_push_accepted_by_producer_enforcing_m1_schema_cap():
    """Fix 3 (2026-05-31): the effective-runway force path (producer estimate
    binding while the player-clock runway is high) must push THROUGH a producer
    that enforces M1's `le=300.0` cap — no HTTP 422. Mirrors the live failure:
    runway high (80s), forced push, M1 would 422 anything over 300."""
    captured: dict = {}

    class _M1SchemaProducer(FakeProducer):
        async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
            captured["max_runway_sec"] = max_runway_sec
            if max_runway_sec > _M1_MAX_RUNWAY_CEILING:
                # What M1's FastAPI/Pydantic does: 422, surfaced as an error.
                raise ValueError(
                    "producer push_segment rejected with HTTP 422 ... max_runway_sec ... "
                    f"Input should be less than or equal to 300 ... input {max_runway_sec}"
                )
            return await super().append_segment(segment, max_runway_sec=max_runway_sec)

    policy = BufferPolicy(committed_max_sec=90)
    # runway_sec=80 mimics the high player-clock runway; force must still land.
    producer = _M1SchemaProducer(runway_sec=80.0, accept_append=True)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=producer, policy=policy)
    runtime.accept_plan(_plan(), segment_id="seg-1")

    result = await runtime.push_next_if_needed(force=True)

    assert result.pushed is True                       # no 422 — it went through
    assert captured["max_runway_sec"] <= _M1_MAX_RUNWAY_CEILING


def test_discard_committed_rolls_back_segment_and_queue_returns_to_zero(tmp_path):
    """Fix 4 (2026-05-31): a committed-but-unpushed segment must be removable
    by id after a non-deferral push rejection, so it can't leak in the
    CommitQueue and eventually trip the committed-queue hard cap."""
    event_log = EventLog(tmp_path / "events.db")
    event_log.open()
    try:
        queue = CommitQueue(event_log=event_log)
        runtime = ShowrunnerRuntime(queue=queue, producer=FakeProducer())
        assert runtime.accept_plan(_plan(), segment_id="seg-1").accepted is True
        assert queue.size == 1

        removed = runtime.discard_committed("seg-1")

        assert removed == 1
        assert queue.size == 0
    finally:
        event_log.close()
