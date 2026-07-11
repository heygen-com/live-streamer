"""Anti-repeat validator — runs on compiled spoken text.

The mentor's Phase 2 rule: before a scene is accepted, compare the
candidate narration against the last 3-5 spoken scenes. Reject on:
  1. Quoted-phrase overlap   — a phrase in quotes reused within window
  2. N-gram overlap          — too many shared 5-grams within window
  3. Beat repetition         — same beat covered without new evidence

Three properties matter:
- It runs on `CompiledSegment.word_tracking_text` (post-compile,
  pre-push), so it validates EXACTLY what the avatar will say. Voice
  control tags are already stripped at the alignment-text boundary,
  which keeps the n-gram surface honest.
- It is a single function called from TWO places — the planner's
  `_build_valid_scene` AND the safe_fallback variant picker — so the
  rule lives in one place, not three.
- Verdicts are repairable. A rejection raises a string that
  `_is_repairable_scene_error` already recognizes ("repeats earlier
  scene phrase"), triggering one repair attempt before falling through
  to safe_fallback. Safe_fallback then runs THE SAME validator
  internally on each variant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .show_state import extract_beats, extract_critiques, extract_phrases


# How many recent scenes we compare against. The mentor said 3-5; 4 is
# the middle: fresh enough to catch back-to-back repeats, long enough
# to catch a "we said this three scenes ago" callback.
DEFAULT_HISTORY_WINDOW = 4

# N-gram overlap threshold. >= this many shared 5-grams between the
# candidate and ANY recent scene triggers a reject. 2 means "two
# distinct five-word runs match" — that's high enough to ignore filler
# n-grams ("when you look at the") and low enough to catch real reuse.
DEFAULT_NGRAM_OVERLAP_THRESHOLD = 2

# Maximum length of a quoted-phrase considered for the overlap check.
# We extract anything in single or double quotes; a 1-word "quote" is
# usually noise (a brand name); 12+ word quotes are unusual on stream
# and probably copy-paste from a page.
QUOTED_PHRASE_MIN_TOKENS = 2
QUOTED_PHRASE_MAX_TOKENS = 14


@dataclass(frozen=True)
class AntiRepeatVerdict:
    """Result of an anti-repeat check on a candidate narration."""

    ok: bool
    reason: str = ""
    matched_against_segment_index: int | None = None

    @classmethod
    def allow(cls) -> "AntiRepeatVerdict":
        return cls(ok=True)


# Detect quoted phrases inside narration. We accept ASCII straight
# quotes and the typographic curly quotes Claude sometimes emits.
_QUOTE_PHRASE_RE = re.compile(
    r"""(?:"|“)([^"“”]{2,120})(?:"|”)"""
    r"""|"""
    r"""(?:'|‘)([^'‘’]{2,120})(?:'|’)""",
)


def check_narration(
    candidate_text: str,
    *,
    recent_spoken_texts: list[str],
    used_phrases: tuple[str, ...] = (),
    candidate_beats: tuple[str, ...] | None = None,
    history_window: int = DEFAULT_HISTORY_WINDOW,
    ngram_overlap_threshold: int = DEFAULT_NGRAM_OVERLAP_THRESHOLD,
) -> AntiRepeatVerdict:
    """Validate `candidate_text` against recent speech.

    Args:
      candidate_text: the narration the avatar would speak. Should be
        `CompiledSegment.word_tracking_text` (voice-control tags removed).
      recent_spoken_texts: most-recent-first list of prior spoken narrations.
        Caller is responsible for ordering and truncating; we look at the
        first `history_window` entries.
      used_phrases: the running n-gram set from `RepoRoastState`.
        Lighter check than the per-segment overlap — flags phrases that
        have been reused across the repo arc, not just the last few scenes.
      candidate_beats: optional. If supplied, allows beat-level rejection
        — currently advisory, primarily logged for diagnostics.
      history_window: how many recent scenes to scan.
      ngram_overlap_threshold: shared-5-gram count to trigger overlap reject.

    Returns:
      AntiRepeatVerdict with `ok=False` and a human-readable reason on
      reject; `ok=True` on accept.
    """
    candidate = (candidate_text or "").strip()
    if not candidate:
        return AntiRepeatVerdict.allow()

    window = [t for t in recent_spoken_texts[:history_window] if t and t.strip()]

    # Check 1: quoted-phrase overlap.
    candidate_quotes = _extract_quoted_phrases(candidate)
    for idx, prior in enumerate(window):
        prior_quotes = _extract_quoted_phrases(prior)
        for quote in candidate_quotes:
            for prior_quote in prior_quotes:
                if _quotes_match(quote, prior_quote):
                    return AntiRepeatVerdict(
                        ok=False,
                        reason=(
                            f"narration repeats earlier scene phrase "
                            f"'{quote[:60]}' (also said in scene -{idx + 1})"
                        ),
                        matched_against_segment_index=idx,
                    )

    # Check 2: n-gram overlap with each recent scene individually.
    candidate_grams = set(extract_phrases(candidate))
    for idx, prior in enumerate(window):
        prior_grams = set(extract_phrases(prior))
        shared = candidate_grams & prior_grams
        if len(shared) >= ngram_overlap_threshold:
            sample = sorted(shared)[:2]
            return AntiRepeatVerdict(
                ok=False,
                reason=(
                    f"narration repeats earlier scene phrase "
                    f"'{sample[0]}' (and {len(shared)} other phrases "
                    f"also from scene -{idx + 1})"
                ),
                matched_against_segment_index=idx,
            )

    # Check 2b: critique-label overlap. Two scenes can ride the SAME
    # critique with different surface phrasing — n-grams won't catch
    # "three-line install with copy button" vs "three Claude Code
    # commands and a copy button". But both fire the `good_quickstart`
    # critique, and both fire `missing_expected_output`. >=2 shared
    # critique labels within the window = the host is re-stating the
    # same beat, reject.
    candidate_critiques = set(extract_critiques(candidate))
    if candidate_critiques:
        for idx, prior in enumerate(window):
            prior_critiques = set(extract_critiques(prior))
            shared_critiques = candidate_critiques & prior_critiques
            if len(shared_critiques) >= 2:
                sample = sorted(shared_critiques)[0]
                return AntiRepeatVerdict(
                    ok=False,
                    reason=(
                        f"narration repeats earlier scene phrase "
                        f"(same critique beats as scene -{idx + 1}: "
                        f"{', '.join(sorted(shared_critiques))})"
                    ),
                    matched_against_segment_index=idx,
                )

    # Check 3: bulk against the show-state used_phrases set. This is the
    # cross-window check — even if no single prior scene is a close match,
    # heavy reuse against the rolling phrase set means we're orbiting the
    # same critique vocabulary across the repo arc. Threshold is slightly
    # higher than the per-segment one to avoid false positives on
    # repeated structural fragments ("let me see if the install").
    if used_phrases:
        used_set = set(used_phrases)
        shared = candidate_grams & used_set
        if len(shared) >= max(3, ngram_overlap_threshold + 1):
            sample = sorted(shared)[:2]
            return AntiRepeatVerdict(
                ok=False,
                reason=(
                    f"narration repeats earlier scene phrase "
                    f"'{sample[0]}' (and {len(shared)} other phrases "
                    f"already used in this repo arc; pick a new beat)"
                ),
            )

    return AntiRepeatVerdict.allow()


def _extract_quoted_phrases(text: str) -> list[str]:
    """Return quoted phrases in `text` worth checking for repeats.

    Both groups in `_QUOTE_PHRASE_RE` are alternatives so we coalesce.
    A 1-word quote is generally a brand name and gets dropped.
    """
    phrases: list[str] = []
    for match in _QUOTE_PHRASE_RE.finditer(text):
        phrase = (match.group(1) or match.group(2) or "").strip()
        if not phrase:
            continue
        tokens = phrase.split()
        if len(tokens) < QUOTED_PHRASE_MIN_TOKENS:
            continue
        if len(tokens) > QUOTED_PHRASE_MAX_TOKENS:
            continue
        phrases.append(phrase.lower())
    return phrases


def _quotes_match(a: str, b: str) -> bool:
    """Loose match — exact, substring-either-way, or 4+ tokens in common."""
    if a == b:
        return True
    if a in b or b in a:
        return True
    a_tokens = set(re.findall(r"[a-z]+", a.lower()))
    b_tokens = set(re.findall(r"[a-z]+", b.lower()))
    return len(a_tokens & b_tokens) >= 4


def is_repair_message(error_text: str) -> bool:
    """True if `error_text` looks like an anti-repeat verdict.

    Hooked into `_is_repairable_scene_error` so the planner's
    one-repair-only flow runs against repetition rejects.
    """
    lowered = (error_text or "").lower()
    return "repeats earlier scene phrase" in lowered or "already used in this repo arc" in lowered
