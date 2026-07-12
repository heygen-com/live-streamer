"""Tests for the anti-repeat validator.

Each test case mirrors a real repetition pattern from the
2026-05-26 02:57 live run. If the validator does not catch those
exact pairs, the validator is not doing its job.
"""

from __future__ import annotations

import pytest

from showrunner.anti_repeat import AntiRepeatVerdict, check_narration, is_repair_message


# ─── The verbatim repetition pairs from the latest run ────────────────


_SCENE_2 = (
    "The pitch is 'graphs that teach, not graphs that impress' — which is a genuinely good "
    "line. Let me see if the Quick Start earns it. If the install is clean and the first "
    "command actually runs, this repo ships. If it's a five-step prerequisites wall, that's "
    "the receipt."
)

_SCENE_3 = (
    "The About says 'graphs that teach' — good line. Let's see if the Quick Start delivers a "
    "first command or just a prerequisites wall. One concrete fix: add an expected output "
    "snippet so you know the graph built before you go hunting for the dashboard."
)

_SCENE_5_AND_6 = (
    "I am going to slow down on this page and keep the camera honest. No fake receipts, no "
    "magic confidence, just visible evidence. I will scroll once for context, then judge what "
    "is actually on screen. Polish note: evidence first, victory lap later."
)

_SCENE_10 = (
    "Still in pitch territory after three scrolls. Four pages left and no install command yet "
    "— that's a long runway before the product shows up. Page text confirms three-line Claude "
    "Code install with a copy button. Clean. Add an expected output so first-timers know it "
    "worked."
)

_SCENE_11 = (
    "We've been in pitch territory long enough. The page text confirms three Claude Code "
    "commands and a copy button. That's the install. Three lines, no prerequisites wall. "
    "Verdict: Ship It on the install UX. The one repair: add a single line showing what "
    "success looks like after running slash-understand."
)

_UNRELATED = (
    "Different repo, different page. The README opens with a screenshot of the dashboard and "
    "a single command. Let me see if that command actually runs end-to-end without surprise."
)


# ─── Quoted-phrase overlap ───────────────────────────────────────────


def test_rejects_scene_3_after_scene_2_due_to_quoted_phrase() -> None:
    """Both scenes quote 'graphs that teach' — must reject."""
    verdict = check_narration(_SCENE_3, recent_spoken_texts=[_SCENE_2])
    assert verdict.ok is False
    assert "graphs that teach" in verdict.reason.lower()


def test_accepts_unrelated_scene_after_scene_2() -> None:
    verdict = check_narration(_UNRELATED, recent_spoken_texts=[_SCENE_2])
    assert verdict.ok, verdict.reason


# ─── Identical-narration repeat (safe_fallback) ──────────────────────


def test_rejects_identical_repeat() -> None:
    """If the avatar would say the same paragraph twice, reject."""
    verdict = check_narration(_SCENE_5_AND_6, recent_spoken_texts=[_SCENE_5_AND_6])
    assert verdict.ok is False


def test_rejects_identical_repeat_against_older_scene() -> None:
    """Even with intervening unrelated content, an identical repeat must
    still reject within the history window."""
    verdict = check_narration(
        _SCENE_5_AND_6,
        recent_spoken_texts=[_UNRELATED, _SCENE_5_AND_6],
    )
    assert verdict.ok is False


# ─── N-gram overlap (scene 10 vs scene 11) ───────────────────────────


def test_rejects_scene_11_after_scene_10_due_to_ngram_overlap() -> None:
    """Both scenes ride the same install/three-line/expected-output beat
    with overlapping multi-word fragments — must reject."""
    verdict = check_narration(_SCENE_11, recent_spoken_texts=[_SCENE_10])
    assert verdict.ok is False
    assert "phrase" in verdict.reason.lower()


# ─── used_phrases (cross-window check) ───────────────────────────────


def test_rejects_via_used_phrases_when_per_scene_check_misses() -> None:
    """A candidate that doesn't overlap any single recent scene but
    re-uses many phrases tracked in the show-state's used_phrases is
    rejected by the cross-window check."""
    candidate = "Three lines no prerequisites wall ship it on the install UX."
    used = (
        "three lines no prerequisites wall",
        "ship it on the install",
        "lines no prerequisites wall ship",
        "no prerequisites wall ship it",
    )
    verdict = check_narration(
        candidate,
        recent_spoken_texts=[],  # no per-scene history
        used_phrases=used,
    )
    assert verdict.ok is False


def test_empty_inputs_always_allow() -> None:
    verdict = check_narration("", recent_spoken_texts=[])
    assert verdict.ok

    verdict = check_narration("Any narration text here, brand new.", recent_spoken_texts=[])
    assert verdict.ok


def test_is_repair_message_recognizes_validator_output() -> None:
    rej = check_narration(_SCENE_3, recent_spoken_texts=[_SCENE_2])
    assert is_repair_message(rej.reason)

    # And ignores unrelated errors.
    assert not is_repair_message("director rejected authored scene")


# ─── Verdict structure ───────────────────────────────────────────────


def test_verdict_allow_helper() -> None:
    allow = AntiRepeatVerdict.allow()
    assert allow.ok
    assert allow.reason == ""


def test_history_window_bounds_the_check() -> None:
    """A repeat from FAR in the past (beyond the window) should not
    trigger a reject."""
    # Build a fake history of length 6 where the matching scene is at
    # position 5 (0-indexed = scene -6, beyond default window of 4).
    fake_history = [_UNRELATED] * 5 + [_SCENE_2]
    verdict = check_narration(_SCENE_3, recent_spoken_texts=fake_history, history_window=4)
    # Position 5 is outside the 4-window, so this passes the
    # per-scene check; the used_phrases path isn't exercised here.
    assert verdict.ok, verdict.reason
