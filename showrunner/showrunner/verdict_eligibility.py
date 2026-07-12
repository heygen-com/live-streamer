"""Verdict-eligibility scorer for the repo roast arc.

Phase 3a — observability only. This module produces a structured
score that gets surfaced in the user-turn JSON (under
`show_state.verdict_eligibility`) and in the new `beat_decision`
debug event. It does NOT block scene authoring in 3a; the planner
sees the score and Claude can decide for itself. 3b's enforcement
layer will reject premature `verdict` scenes by reading the same
function.

Six evidence categories, mirroring the mentor's Phase 3 item 8:

    1. claim_clarity     — is the product claim observable?
    2. install_quality   — has the install/quickstart path been read?
    3. examples          — has an example/sample been inspected?
    4. demo_reality      — has the demo actually been seen on screen
                           AND a non-scaffolding scene narrated
                           something specific about it?
    5. docs              — has the docs surface been visited?
    6. maintenance       — has activity/maintenance been observed?

Each category resolves to a deterministic boolean from the
`RepoRoastState` scoreboard. A verdict scene is allowed once enough
categories have evidence (`MIN_CATEGORIES_FOR_VERDICT`) AND no
unresolved `open_questions` are blocking.

The scorer is **pure**. It reads state, returns a structured result.
Same shape as `anti_repeat.AntiRepeatVerdict` so callers can switch on
`allowed: bool` and surface `reason: str`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Imported only for type checking — avoids a runtime circular import
    # with show_state.py (which imports this module at to_payload time).
    from .show_state import RepoRoastState


# How many of the six categories must have evidence before a verdict
# scene is allowed. Three is a deliberate floor: the host should at
# minimum have observed the claim, an install/example/demo signal, and
# one more category before rating. Tunable; can be raised to 4 once
# we see the prompt actually filling out more arcs in live runs.
MIN_CATEGORIES_FOR_VERDICT = 3

# The six categories, in canonical order. Used as dict keys in the
# payload and as the source of truth for what the scorer reports.
CATEGORY_LABELS: tuple[str, ...] = (
    "claim_clarity",
    "install_quality",
    "examples",
    "demo_reality",
    "docs",
    "maintenance",
)


@dataclass(frozen=True)
class VerdictEligibility:
    """Structured score on whether a verdict scene is grounded in evidence.

    `allowed` is the bool the 3b enforcer will read. `reason` is a
    human-readable string for debug surface + repair messages.
    `per_category` exposes which categories the scorer thinks are
    satisfied vs missing so the LLM (and the debug UI) can see WHY.
    """

    allowed: bool
    score: int
    threshold: int = MIN_CATEGORIES_FOR_VERDICT
    per_category: dict[str, bool] = field(default_factory=dict)
    reason: str = ""
    open_questions_blocking: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "score": self.score,
            "threshold": self.threshold,
            "per_category": dict(self.per_category),
            "reason": self.reason,
            "open_questions_blocking": list(self.open_questions_blocking),
        }


def verdict_eligible(state: "RepoRoastState") -> VerdictEligibility:
    """Score `state` against the six evidence categories.

    Pure function. No side effects, no I/O.
    """
    covered = set(state.covered_beats)
    critiques = set(state.used_critiques)

    per_category: dict[str, bool] = {
        # Claim clarity — the host has covered the about_claim beat
        # OR fired any critique about claim shape ("overpositioned_product",
        # "marketing_before_evidence", "empty_readme" — all imply we read
        # the claim).
        "claim_clarity": (
            "about_claim" in covered
            or any(
                c in critiques
                for c in ("overpositioned_product", "marketing_before_evidence", "empty_readme")
            )
        ),
        # Install quality — install beat covered. Bonus: any
        # install-shaped critique strengthens the signal but doesn't
        # change the bool.
        "install_quality": "install" in covered,
        # Examples — examples beat covered.
        "examples": "examples" in covered,
        # Demo reality — the avatar has been on a demo page AND
        # actually narrated something specific (demo_inspected). The
        # mentor's rule: "verdict blocked until evidence is seen".
        # demo_seen alone is not enough; demo_inspected is the gate.
        "demo_reality": state.demo_inspected,
        # Docs — docs beat covered.
        "docs": "docs" in covered,
        # Maintenance / activity — activity beat covered OR a
        # maintenance-flavored critique fired.
        "maintenance": (
            "activity" in covered
            or "stale_activity" in critiques
            or "claim_vs_receipt_mismatch" in critiques
        ),
    }
    score = sum(1 for v in per_category.values() if v)

    # Open-question gate: if the host has any unanswered open
    # questions, the verdict is blocked regardless of score. The
    # producer side will add open_questions when the LLM authors a
    # scene that mentions things like "does the demo actually work?"
    # without resolving them. For 3a we honor whatever the state
    # already carries.
    open_questions_blocking = tuple(state.open_questions[:5])

    missing = [label for label, ok in per_category.items() if not ok]
    if open_questions_blocking:
        allowed = False
        reason = (
            f"open questions unresolved: "
            f"{', '.join(open_questions_blocking[:2])}"
            f"{' (and others)' if len(open_questions_blocking) > 2 else ''}"
        )
    elif score >= MIN_CATEGORIES_FOR_VERDICT:
        allowed = True
        covered_labels = [label for label, ok in per_category.items() if ok]
        reason = (
            f"evidence covers {score}/{len(CATEGORY_LABELS)} categories "
            f"({', '.join(covered_labels)})"
        )
    else:
        allowed = False
        reason = (
            f"only {score}/{len(CATEGORY_LABELS)} categories have evidence "
            f"(need {MIN_CATEGORIES_FOR_VERDICT}); missing: {', '.join(missing)}"
        )

    return VerdictEligibility(
        allowed=allowed,
        score=score,
        threshold=MIN_CATEGORIES_FOR_VERDICT,
        per_category=per_category,
        reason=reason,
        open_questions_blocking=open_questions_blocking,
    )
