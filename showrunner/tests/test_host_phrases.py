"""Tests for the 2026-06-05 freshness controls: the 'damn' tic monitor and the
'back to the board' handoff ban."""
from __future__ import annotations

from showrunner.host_phrases import (
    BANNED_HOST_PHRASES,
    DAMN_CAP,
    contains_banned_phrase,
    count_damn,
    curse_count,
    curse_feedforward_directive,
    find_banned_phrases,
)


# ─── count_damn (the #1 curse-crutch monitor) ────────────────────────────────

def test_count_damn_counts_variants_word_boundary() -> None:
    assert count_damn("a damn flyer") == 1
    assert count_damn("Damn. That's damned lazy.") == 2
    assert count_damn("goddamn gradle command") == 1
    # word-boundary: must NOT fire inside larger words
    assert count_damn("damnation is not a curse here") == 0
    assert count_damn("") == 0
    assert count_damn(None) == 0  # type: ignore[arg-type]


def test_count_damn_independent_of_other_curses() -> None:
    text = "this damn thing is bullshit and the install is shit"
    assert count_damn(text) == 1
    # curse_count still counts "damn" toward the raw total (the discount lives
    # in the author monitor, not here) — pins the math the discount relies on.
    assert curse_count(text) == 3  # damn, bullshit, shit


def test_damn_cap_is_a_small_positive_int() -> None:
    assert isinstance(DAMN_CAP, int)
    assert 1 <= DAMN_CAP <= 4


def test_damn_discount_formula_flags_damn_padded_episode() -> None:
    # An episode "cursing" only via repeated damn should read as too-clean:
    # effective = total - max(0, damn - cap). Six damns, no other curse.
    curses_total, damn_total = 6, 6
    effective = curses_total - max(0, damn_total - DAMN_CAP)
    assert effective == DAMN_CAP  # i.e. 2, which is < the 4-curse floor
    assert effective < 4


# ─── back-to-the-board handoff ban ───────────────────────────────────────────

def test_back_to_the_board_is_banned() -> None:
    assert "back to the board" in BANNED_HOST_PHRASES
    assert "back on the board" in BANNED_HOST_PHRASES


def test_find_banned_phrases_detects_handoff_tic() -> None:
    line = "Screenpipe gets its 49 — gorgeous engine — and we're back to the board."
    found = find_banned_phrases(line)
    assert "back to the board" in found
    assert contains_banned_phrase(line)


def test_clean_handoff_is_not_flagged() -> None:
    # A fresh bridge with no stock phrase must pass.
    line = "Screenpipe closed out at 49. Now, rank two wants my attention."
    assert not contains_banned_phrase(line)


# ─── came-to-dunk code-finale tic (enforced ban) ─────────────────────────────

def test_came_to_dunk_tic_is_banned() -> None:
    for p in ("came to dunk", "came to roast", "nothing to grab", "irritatingly competent"):
        assert p in BANNED_HOST_PHRASES
    line = "[surprised] Honest engineering. I came to dunk and there's nothing to grab."
    assert contains_banned_phrase(line)


# ─── curse feed-forward directive (the real per-episode lever) ───────────────

def test_directive_empty_when_well_cursed() -> None:
    # 6 curses, only 1 'damn' → effective 6, damn under cap → nothing to fix.
    assert curse_feedforward_directive(curses=6, damn=1, scenes=7) == ""


def test_directive_fires_when_undercursed() -> None:
    d = curse_feedforward_directive(curses=2, damn=1, scenes=7)
    assert d and "4-8" in d and "cursed only 2x" in d


def test_directive_fires_when_damn_heavy() -> None:
    # 6 curses but 5 are 'damn' → effective 3 (< 4) AND damn over cap.
    d = curse_feedforward_directive(curses=6, damn=5, scenes=7)
    assert d
    assert "damn" in d.lower()
    assert str(DAMN_CAP) in d


def test_directive_empty_for_zero_scene_episode() -> None:
    # No episode authored (e.g. cancelled) → no corrective.
    assert curse_feedforward_directive(curses=0, damn=0, scenes=0) == ""
