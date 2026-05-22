from showrunner.buffer_policy import (
    BufferAction,
    BufferSnapshot,
    EventDisposition,
    decide_buffer_actions,
    event_disposition,
)


def test_decision_pushes_when_committed_exists_and_heygen_runway_is_low():
    decision = decide_buffer_actions(
        BufferSnapshot(
            draft_backlog_sec=180,
            committed_queue_sec=40,
            heygen_runway_sec=10,
        )
    )

    assert decision.actions == (BufferAction.COMMIT_FROM_DRAFT, BufferAction.PUSH_TO_HEYGEN)


def test_decision_waits_when_buffer_bands_are_healthy():
    decision = decide_buffer_actions(
        BufferSnapshot(
            draft_backlog_sec=180,
            committed_queue_sec=60,
            heygen_runway_sec=32,
        )
    )

    assert decision.actions == (BufferAction.WAIT,)


def test_event_with_high_eta_is_visual_only_for_normal_priority():
    disposition, eta = event_disposition(
        BufferSnapshot(
            draft_backlog_sec=180,
            committed_queue_sec=75,
            heygen_runway_sec=30,
        )
    )

    assert disposition == EventDisposition.VISUAL_ONLY
    assert eta == 105


def test_high_priority_event_with_high_eta_goes_to_recap():
    disposition, eta = event_disposition(
        BufferSnapshot(
            draft_backlog_sec=180,
            committed_queue_sec=100,
            heygen_runway_sec=20,
        ),
        priority="high",
    )

    assert disposition == EventDisposition.RECAP_LATER
    assert eta == 120
