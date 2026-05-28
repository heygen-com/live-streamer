"""Lean cross-episode memory for the Episode v2 show.

An in-memory bounded history of finished episodes. `render()` produces the
compact memory block fed into the author's single call so the host doesn't
repeat critiques/phrasing across repos. No disk persistence (the show is a
continuous process); durable per-repo scoring lives in the verdict store
(Plan 7), which is a different concern.

This module is intentionally separate from:
- `RepoRoastState` (per-repo scoreboard inside one roast — beats, used phrases)
- `PromptMemory` / `compact_memory` (event-log-derived rolling summary)
- `anti_repeat.check_narration` (intra-episode phrase repeat validator)

The `ShowLedger` answers a different question: *across the show's whole
session, what other repos has the host already roasted, with what score,
and in what voice?* That answer is fed into the next episode's author
call so the LLM picks fresh angles instead of repeating itself.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class EpisodeSummary:
    """Compact record of one finished episode, fed to the next author call.

    `repo` is the human-readable identifier (e.g. ``owner/name``).
    `score` is the 0-100 verdict; `verdict_line` is the spoken verdict
    prose; `beats` lists SegmentPlan titles in the order the avatar aired
    them (claim, install, ...); `submitter` is the twitch_user when the
    episode came from chat (None for seed/scout episodes).
    """

    repo: str
    score: int
    verdict_line: str
    beats: tuple[str, ...] = ()
    submitter: str | None = None


@dataclass
class ShowLedger:
    """Bounded deque of recent episode summaries + render-as-memory.

    Default `max_history=6` keeps the rendered memory short enough to fit
    cleanly in the author's user payload (each summary line is ~80-120
    chars; 6 entries is ~720 chars max). Tunable for longer-context runs.
    """

    max_history: int = 6
    _history: deque[EpisodeSummary] = field(default_factory=deque)

    def __post_init__(self) -> None:
        # Re-bound the deque to max_history (a frozen default_factory
        # can't carry the instance's max_history).
        self._history = deque(self._history, maxlen=max(1, self.max_history))

    def record(self, summary: EpisodeSummary) -> None:
        """Append a finished-episode summary (newest first, bounded)."""
        self._history.appendleft(summary)

    def recent(self, n: int = 4) -> list[EpisodeSummary]:
        """The `n` most-recent summaries, newest first."""
        n = max(0, int(n))
        return list(self._history)[:n]

    def recent_slugs(self, n: int | None = None) -> frozenset[str]:
        """The `repo` field of the `n` most-recent summaries as a frozenset.

        Convenience for trending-map filtering — callers want a set, not a
        list. `n=None` returns the full bounded window (max_history).
        """
        cap = self.max_history if n is None else max(0, int(n))
        return frozenset(s.repo for s in list(self._history)[:cap])

    def render(self, n: int = 4) -> str:
        """The author memory block. Empty string when there's no history.

        Phrased as an ANTI-REPEAT directive so the LLM treats prior
        episode patterns as things to AVOID, not as examples to imitate.
        """
        items = self.recent(n)
        if not items:
            return ""
        lines = [
            "Repos already roasted this session — do NOT reuse these critiques "
            "or phrasings; find fresh angles and don't re-rate them the same "
            "way by reflex:"
        ]
        for s in items:
            who = f" (submitted by @{s.submitter})" if s.submitter else " (house pick)"
            beats = f" [{'/'.join(s.beats)}]" if s.beats else ""
            lines.append(
                f"- {s.repo} -> {s.score}/100: {s.verdict_line}{who}{beats}"
            )
        return "\n".join(lines)
