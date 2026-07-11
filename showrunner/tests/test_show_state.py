"""Tests for the deterministic RepoRoastState.

The hard requirement: stupid keyword extraction must catch the obvious
beats and critiques on the spoken text the live run actually produces.
Examples below are drawn from logs/live-run-archived-20260526-025718.
"""

from __future__ import annotations

import pytest

from showrunner.show_state import (
    BEAT_LABELS,
    CRITIQUE_COOLDOWN_SCENES,
    MAX_USED_PHRASES,
    RepoRoastState,
    _running_verdict,
    classify_page_kind,
    derive_beat_menu,
    extract_beats,
    extract_critiques,
    extract_phrases,
    update_show_state,
)


# ─── Stupid extractors ────────────────────────────────────────────────


def test_extract_beats_matches_install_keywords() -> None:
    text = "The pitch is graphs that teach. Let me see if the Quick Start delivers a first command or just a prerequisites wall."
    beats = extract_beats(text)
    assert "install" in beats


def test_extract_beats_picks_about_claim_when_no_install_word() -> None:
    text = "The About blurb says 'actively maintained.'"
    beats = extract_beats(text)
    assert "about_claim" in beats


def test_extract_beats_prefers_verdict_when_both_present() -> None:
    text = "Verdict: Ship It on the install. The one repair: add an expected output."
    beats = extract_beats(text)
    # Both should appear; verdict at minimum.
    assert "verdict" in beats
    assert "install" in beats


def test_extract_critiques_catches_buried_install() -> None:
    text = "If you're going to make people scroll for the basics, at least put the install above the philosophy essay."
    critiques = extract_critiques(text)
    assert "buried_install" in critiques


def test_extract_critiques_catches_missing_expected_output() -> None:
    text = "One concrete fix: add an expected output snippet so you know the graph built before you go hunting for the dashboard."
    critiques = extract_critiques(text)
    assert "missing_expected_output" in critiques


def test_extract_critiques_catches_good_quickstart() -> None:
    text = "Page text confirms three-line Claude Code install with a copy button. Clean."
    critiques = extract_critiques(text)
    assert "good_quickstart" in critiques


def test_extract_phrases_returns_5grams() -> None:
    text = "graphs that teach, not graphs that impress"
    grams = extract_phrases(text)
    assert all(len(g.split()) == 5 for g in grams)
    assert "graphs that teach not graphs" in grams


def test_extract_phrases_dedupes_and_is_lowercased() -> None:
    text = "alpha beta gamma delta epsilon Alpha Beta Gamma Delta Epsilon"
    grams = extract_phrases(text)
    assert "alpha beta gamma delta epsilon" in grams
    # Phrase appears twice but appears in the result exactly once.
    assert sum(1 for g in grams if g == "alpha beta gamma delta epsilon") == 1


# ─── Page-kind classification ────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/foo/bar", "repo_root"),
        ("https://github.com/foo/bar/", "repo_root"),
        ("https://github.com/foo/bar/blob/main/README.md", "readme"),
        ("https://github.com/foo/bar/issues", "activity"),
        ("https://github.com/foo/bar/wiki", "docs"),
        ("https://github.com/trending", "search"),
        ("https://docs.github.com", "docs"),
        ("https://understand-anything.com/", "homepage"),
        ("https://anything.readthedocs.io/", "docs"),
        ("", "other"),
    ],
)
def test_classify_page_kind(url: str, expected: str) -> None:
    assert classify_page_kind(url) == expected


# ─── Beat-menu derivation ────────────────────────────────────────────


def test_derive_beat_menu_marks_covered_as_forbidden() -> None:
    candidates, forbidden = derive_beat_menu(
        current_page_kind="repo_root",
        covered_beats=("about_claim", "install"),
    )
    assert "about_claim" in forbidden
    assert "install" in forbidden
    assert "examples" in candidates
    assert "demo" in candidates


def test_derive_beat_menu_falls_through_on_unknown_page_kind() -> None:
    candidates, _ = derive_beat_menu(current_page_kind="something_weird", covered_beats=())
    # The "other" menu should be returned, never empty.
    assert candidates


# ─── update_show_state — the live-run regression cases ────────────────


def _scene_2_text() -> str:
    return (
        "The pitch is 'graphs that teach, not graphs that impress' — which is a genuinely good "
        "line. Let me see if the Quick Start earns it. If the install is clean and the first "
        "command actually runs, this repo ships. If it's a five-step prerequisites wall, that's "
        "the receipt."
    )


def _scene_3_text() -> str:
    return (
        "The About says 'graphs that teach' — good line. Let's see if the Quick Start delivers a "
        "first command or just a prerequisites wall. One concrete fix: add an expected output "
        "snippet so you know the graph built before you go hunting for the dashboard."
    )


def test_update_show_state_records_repo_identity_and_phase() -> None:
    state = update_show_state(
        RepoRoastState(),
        spoken_text=_scene_2_text(),
        repo_owner_name="rcorco/understand-anything",
        page_url="https://github.com/rcorco/understand-anything",
    )
    assert state.current_repo == "rcorco/understand-anything"
    assert state.current_page_kind == "repo_root"
    assert "install" in state.covered_beats
    assert state.phase in {"install", "about_claim", "claim"}
    assert state.scenes_on_current_repo == 1


def test_update_show_state_accumulates_used_phrases_across_scenes() -> None:
    state = RepoRoastState()
    state = update_show_state(
        state,
        spoken_text=_scene_2_text(),
        repo_owner_name="rcorco/understand-anything",
        page_url="https://github.com/rcorco/understand-anything",
    )
    after_scene2_phrases = set(state.used_phrases)
    state = update_show_state(
        state,
        spoken_text=_scene_3_text(),
        repo_owner_name="rcorco/understand-anything",
        page_url="https://github.com/rcorco/understand-anything",
    )
    # Phrases from scene 2 are still present (used_phrases is bounded but
    # not aggressively pruned mid-arc).
    overlap = after_scene2_phrases & set(state.used_phrases)
    assert overlap, "after scene 3, prior scene-2 phrases should still be tracked"
    assert state.scenes_on_current_repo == 2


def test_update_show_state_resets_on_new_repo() -> None:
    state = update_show_state(
        RepoRoastState(),
        spoken_text=_scene_2_text(),
        repo_owner_name="rcorco/understand-anything",
        page_url="https://github.com/rcorco/understand-anything",
    )
    assert state.covered_beats

    new_state = update_show_state(
        state,
        spoken_text="Different page. Let me look at the demo first.",
        repo_owner_name="other/repo",
        page_url="https://github.com/other/repo",
    )
    assert new_state.current_repo == "other/repo"
    assert new_state.scenes_on_current_repo == 1
    # The new repo arc gets a fresh scoreboard.
    assert new_state.covered_beats != state.covered_beats


def test_readme_overview_done_false_until_two_beats_covered() -> None:
    """README-first gate signal: stays False after a single README beat,
    flips True once >= 2 distinct README-substance beats are covered."""
    # Scene 1 covers only the about/pitch beat → one beat → not done yet.
    state = update_show_state(
        RepoRoastState(),
        spoken_text="The pitch is a clean tagline about what this project does.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    assert "about_claim" in state.covered_beats
    assert state.readme_overview_done is False

    # Scene 2 covers the install beat → two distinct README beats → done.
    state = update_show_state(
        state,
        spoken_text="The Quick Start install is one pip install command, clean.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    assert {"about_claim", "install"} <= set(state.covered_beats)
    assert state.readme_overview_done is True


def test_readme_overview_done_is_sticky_and_resets_on_new_repo() -> None:
    """Once True it stays True for the repo (even on a later thin scene),
    and a new repo arc starts over with readme_overview_done False."""
    state = update_show_state(
        RepoRoastState(),
        spoken_text="The pitch is good and the Quick Start install runs in one command.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    assert state.readme_overview_done is True

    # A later scene covering nothing new keeps it True (sticky).
    state = update_show_state(
        state,
        spoken_text="Anyway.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar/tree/main/src",
    )
    assert state.readme_overview_done is True

    # Switching to a new repo resets the per-repo overview flag.
    new_repo = update_show_state(
        state,
        spoken_text="New repo. The pitch claims a lot.",
        repo_owner_name="other/repo",
        page_url="https://github.com/other/repo",
    )
    assert new_repo.current_repo == "other/repo"
    assert new_repo.readme_overview_done is False


def test_update_show_state_puts_critique_on_cooldown() -> None:
    state = update_show_state(
        RepoRoastState(),
        spoken_text="One concrete fix: add an expected output snippet so you know it worked.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    assert "missing_expected_output" in state.callback_cooldowns
    assert state.callback_cooldowns["missing_expected_output"] == CRITIQUE_COOLDOWN_SCENES["missing_expected_output"]


def test_update_show_state_decrements_cooldowns_each_scene() -> None:
    state = update_show_state(
        RepoRoastState(),
        spoken_text="One concrete fix: add an expected output snippet.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    initial_cooldown = state.callback_cooldowns["missing_expected_output"]
    # A scene that uses NO critique should still decrement existing
    # cooldowns by 1.
    state2 = update_show_state(
        state,
        spoken_text="Let me look at the README structure.",
        repo_owner_name="foo/bar",
        page_url="https://github.com/foo/bar",
    )
    assert state2.callback_cooldowns.get("missing_expected_output", 0) == initial_cooldown - 1


def test_payload_is_compact_and_includes_scoreboard() -> None:
    state = update_show_state(
        RepoRoastState(),
        spoken_text=_scene_2_text(),
        repo_owner_name="rcorco/understand-anything",
        page_url="https://github.com/rcorco/understand-anything",
    )
    payload = state.to_payload()
    assert payload["current_repo"] == "rcorco/understand-anything"
    assert isinstance(payload["covered_beats"], list)
    assert isinstance(payload["used_phrases_recent"], list)
    assert len(payload["used_phrases_recent"]) <= 12
    assert "usage" in payload  # Claude-facing instruction string
    assert payload["scenes_on_current_repo"] == 1


def test_used_phrases_cap_bounded() -> None:
    state = RepoRoastState()
    # Concatenate enough unique 5-gram material to exceed cap.
    for i in range(50):
        chunk = " ".join(f"unique{i}word{j}" for j in range(8))
        state = update_show_state(
            state,
            spoken_text=chunk,
            repo_owner_name="x/y",
            page_url="https://github.com/x/y",
        )
    assert len(state.used_phrases) <= MAX_USED_PHRASES


# ─── Stabilization pass — regression cases from the 2026-05-26 04:18 run ──


def test_negated_verdict_phrase_does_not_mark_verdict() -> None:
    """The scout_handoff template contains the literal phrase
    "No verdict yet, no fake confidence". Before word-boundary +
    negation, this marked the `verdict` beat as covered on scene 1,
    contaminating the scoreboard for the rest of the repo arc.
    """
    text = (
        "Alright, I found the next exhibit. I am opening the next exhibit now: some-tool. "
        "No verdict yet, no fake confidence. We are just moving the camera to the evidence."
    )
    beats = extract_beats(text)
    assert "verdict" not in beats, (
        f"'No verdict yet' should not register as a verdict beat; got {beats}"
    )


def test_guided_tours_does_not_mark_docs() -> None:
    """Before the regex switch, `guide` matched the substring inside
    `guided tours`, which marked a feature-list scene as a docs beat.
    Word boundaries fix this without removing `guide` from the keyword
    set (which we still want to catch standalone uses)."""
    text = (
        "Eight feature headings in the README — guided tours, diff impact analysis, "
        "persona-adaptive UI."
    )
    beats = extract_beats(text)
    assert "docs" not in beats, (
        f"'guided tours' should not register as a docs beat; got {beats}"
    )


def test_expected_output_screenshot_does_not_mark_demo() -> None:
    """Before trimming `screenshot` from the demo keyword set, a host
    line about adding an expected-output screenshot fired the demo
    beat. The remaining demo keywords (`demo`, `landing page`,
    `homepage`, `demo video`) still cover real demo signals."""
    text = (
        "An expected output screenshot here would seal the deal — "
        "first-timers need to see what success looks like."
    )
    beats = extract_beats(text)
    assert "demo" not in beats, (
        f"'expected output screenshot' should not register as a demo beat; got {beats}"
    )


def test_standalone_guide_still_marks_docs() -> None:
    """The fix removes the `guide` ⊂ `guided` substring false positive
    but must NOT remove the legitimate standalone `guide` signal."""
    text = "The setup guide walks you through three install commands."
    beats = extract_beats(text)
    assert "docs" in beats, (
        f"Standalone 'guide' should still register as a docs beat; got {beats}"
    )


def test_legitimate_verdict_phrase_still_marks_verdict() -> None:
    """Negation guard should NOT block a real verdict statement."""
    text = "Verdict: Ship It on the install UX. The one repair: add an expected output."
    beats = extract_beats(text)
    assert "verdict" in beats, (
        f"'Verdict: Ship It' should still register as a verdict beat; got {beats}"
    )


def test_real_demo_scene_still_marks_demo() -> None:
    """Trimming noisy keywords must not kill real demo signal."""
    text = "Opening the live demo at understand-anything.com. The landing page loads."
    beats = extract_beats(text)
    assert "demo" in beats, (
        f"Live demo / landing page scene should mark demo; got {beats}"
    )


def test_running_verdict_ignores_negated_investor_theater() -> None:
    """Scene 9 of the live run: 'That is not investor theater — that
    is a working product on screen. Verdict: Ship It.' Before the
    negation guard, the negative keyword 'investor theater' tallied a
    point even though 'not' exonerated it. Result: 1 positive vs 1
    negative → tie → `running_verdict` returned `None`. With the guard,
    the negative hit is filtered → 1 positive → `leaning_ship_it`.
    """
    text = (
        "Eight labeled layers, plain-English node summaries, a fifteen-step guided tour. "
        "That is not investor theater — that is a working product on screen. Verdict: Ship It."
    )
    verdict = _running_verdict(text, fallback=None)
    assert verdict == "leaning_ship_it", (
        f"Negated 'investor theater' should not cancel out 'Ship It'; got {verdict}"
    )


def test_beat_labels_canonical_list_matches_extractor() -> None:
    # Sanity: every label the extractor can return must be in BEAT_LABELS.
    text = (
        "install quickstart docs examples demo issues sponsor verdict ship it about claim "
        "homepage hero documentation"
    )
    beats = extract_beats(text)
    for beat in beats:
        assert beat in BEAT_LABELS
