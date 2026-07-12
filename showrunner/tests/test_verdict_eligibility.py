"""Tests for the verdict-eligibility scorer (Phase 3a)."""

from __future__ import annotations

from showrunner.show_state import RepoRoastState, update_show_state
from showrunner.verdict_eligibility import (
    CATEGORY_LABELS,
    MIN_CATEGORIES_FOR_VERDICT,
    verdict_eligible,
)


# ─── Basic shape ─────────────────────────────────────────────────────


def test_empty_state_is_not_eligible() -> None:
    """A fresh state has zero evidence; verdict must be blocked."""
    v = verdict_eligible(RepoRoastState())
    assert v.allowed is False
    assert v.score == 0
    assert v.threshold == MIN_CATEGORIES_FOR_VERDICT
    assert set(v.per_category.keys()) == set(CATEGORY_LABELS)
    assert all(value is False for value in v.per_category.values())
    assert "missing" in v.reason


def test_per_category_keys_are_complete_and_in_order() -> None:
    v = verdict_eligible(RepoRoastState())
    assert list(v.per_category.keys()) == list(CATEGORY_LABELS)


# ─── Threshold crossing ──────────────────────────────────────────────


def test_three_categories_reach_threshold() -> None:
    """Three categories with evidence → eligible (default threshold 3)."""
    state = RepoRoastState(
        covered_beats=("about_claim", "install", "docs"),
    )
    v = verdict_eligible(state)
    assert v.allowed is True
    assert v.score == 3
    assert v.per_category["claim_clarity"] is True
    assert v.per_category["install_quality"] is True
    assert v.per_category["docs"] is True
    assert "evidence covers 3/6 categories" in v.reason


def test_two_categories_blocks_verdict() -> None:
    state = RepoRoastState(
        covered_beats=("about_claim", "install"),
    )
    v = verdict_eligible(state)
    assert v.allowed is False
    assert v.score == 2
    assert "examples" in v.reason or "missing" in v.reason


# ─── Demo evidence gating ────────────────────────────────────────────


def test_demo_seen_alone_is_not_demo_reality() -> None:
    """Mentor: 'verdict blocked until evidence is seen'. Just landing
    on the demo page does NOT count — the host must actually have
    inspected something. demo_seen vs demo_inspected is the gate."""
    state = RepoRoastState(
        demo_seen=True,
        demo_inspected=False,
    )
    v = verdict_eligible(state)
    assert v.per_category["demo_reality"] is False


def test_demo_inspected_satisfies_demo_reality() -> None:
    state = RepoRoastState(demo_inspected=True)
    v = verdict_eligible(state)
    assert v.per_category["demo_reality"] is True


def test_demo_inspected_only_set_by_real_authoring_on_demo_page() -> None:
    """The producer rule: demo_inspected requires (a) on a demo page,
    (b) non-scaffolding scene, (c) at least one critique label fired.
    Verify all three branches."""
    base = RepoRoastState(current_repo="foo/bar", demo_seen=False)

    # safe_fallback on demo page with a critique — does NOT mark inspected
    after_fallback = update_show_state(
        base,
        spoken_text="One concrete fix: add an expected output snippet.",  # would fire missing_expected_output
        repo_owner_name="foo/bar",
        page_url="https://foo.bar.example/demo/",
        page_title="Demo page",
        scene_source="safe_fallback",
    )
    assert after_fallback.demo_seen is True
    assert after_fallback.demo_inspected is False, (
        "safe_fallback scaffolding should not mark demo_inspected"
    )

    # scout_handoff on demo page — does NOT mark inspected
    after_handoff = update_show_state(
        base,
        spoken_text="The About says graphs that teach. Buried install too.",
        repo_owner_name="foo/bar",
        page_url="https://foo.bar.example/demo/",
        page_title="Demo page",
        scene_source="scout_handoff",
    )
    assert after_handoff.demo_inspected is False, (
        "scout_handoff scaffolding should not mark demo_inspected"
    )

    # Primary LLM on demo page WITHOUT a critique — does NOT mark inspected
    after_primary_nocrit = update_show_state(
        base,
        spoken_text="Looking at this demo from a distance. Quiet moment on screen.",
        repo_owner_name="foo/bar",
        page_url="https://foo.bar.example/demo/",
        page_title="Demo page",
        scene_source=None,
    )
    assert after_primary_nocrit.demo_inspected is False, (
        "primary scene without a critique does not satisfy demo_inspected"
    )

    # Primary LLM on demo page WITH a critique — DOES mark inspected
    after_primary_inspect = update_show_state(
        base,
        spoken_text=(
            "The demo shows eight labeled layers and a fifteen-step guided tour. "
            "One concrete fix: add an expected output snippet."  # fires missing_expected_output
        ),
        repo_owner_name="foo/bar",
        page_url="https://foo.bar.example/demo/",
        page_title="Demo page",
        scene_source=None,
    )
    assert after_primary_inspect.demo_inspected is True


def test_demo_inspected_sticks_across_subsequent_scenes() -> None:
    """Once demo_inspected flips true, it stays true even on later
    fallback scenes — the host already saw the demo."""
    state = RepoRoastState(current_repo="foo/bar")
    state = update_show_state(
        state,
        spoken_text=(
            "Eight labeled layers, a fifteen-step guided tour. "
            "One concrete fix: add an expected output snippet."
        ),
        repo_owner_name="foo/bar",
        page_url="https://foo.bar.example/demo/",
        scene_source=None,
    )
    assert state.demo_inspected is True
    # Now a fallback fires elsewhere
    state = update_show_state(
        state,
        spoken_text="Holding for a beat on this page. Quick scroll for context.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
        scene_source="safe_fallback",
    )
    assert state.demo_inspected is True, "demo_inspected must be sticky"


# ─── Open-questions gate ─────────────────────────────────────────────


def test_open_questions_block_verdict_even_with_evidence() -> None:
    """If the host has unanswered open questions, verdict is blocked
    even if the evidence score is above the threshold."""
    state = RepoRoastState(
        covered_beats=("about_claim", "install", "docs", "demo"),
        demo_inspected=True,
        open_questions=("does the demo actually work?", "are the examples real?"),
    )
    v = verdict_eligible(state)
    assert v.allowed is False
    assert "open questions" in v.reason.lower()
    assert v.open_questions_blocking == (
        "does the demo actually work?",
        "are the examples real?",
    )


def test_no_open_questions_means_no_blocking_list() -> None:
    state = RepoRoastState(
        covered_beats=("about_claim", "install", "docs"),
    )
    v = verdict_eligible(state)
    assert v.open_questions_blocking == ()


# ─── Critique-based fallbacks for category satisfaction ──────────────


def test_overpositioned_critique_satisfies_claim_clarity() -> None:
    """Some categories can be satisfied indirectly by critique labels.
    Example: firing 'overpositioned_product' means the host inspected
    the claim, even if 'about_claim' beat wasn't tagged."""
    state = RepoRoastState(
        used_critiques=("overpositioned_product",),
    )
    v = verdict_eligible(state)
    assert v.per_category["claim_clarity"] is True


def test_stale_activity_critique_satisfies_maintenance() -> None:
    state = RepoRoastState(
        used_critiques=("stale_activity",),
    )
    v = verdict_eligible(state)
    assert v.per_category["maintenance"] is True


# ─── Payload shape ────────────────────────────────────────────────────


def test_to_payload_has_stable_shape() -> None:
    """The payload is sent to the LLM and to the debug surface. Pin
    its shape so prompt + UI consumers don't break silently."""
    v = verdict_eligible(RepoRoastState())
    payload = v.to_payload()
    assert set(payload.keys()) == {
        "allowed",
        "score",
        "threshold",
        "per_category",
        "reason",
        "open_questions_blocking",
    }
    assert isinstance(payload["allowed"], bool)
    assert isinstance(payload["score"], int)
    assert isinstance(payload["per_category"], dict)
    assert isinstance(payload["reason"], str)
    assert isinstance(payload["open_questions_blocking"], list)


def test_show_state_payload_includes_verdict_eligibility() -> None:
    """RepoRoastState.to_payload() must surface verdict_eligibility for
    the LLM. 3a is observability-only, but the LLM seeing the score
    should already steer it away from premature verdicts."""
    state = RepoRoastState(covered_beats=("about_claim",))
    payload = state.to_payload()
    assert "verdict_eligibility" in payload
    assert "demo_seen" in payload
    assert "demo_inspected" in payload
    elig = payload["verdict_eligibility"]
    assert elig["allowed"] is False
    assert elig["score"] == 1
