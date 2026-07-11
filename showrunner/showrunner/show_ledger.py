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

    def hydrate_at_boot(self, summaries) -> int:
        """Plan 8: pre-populate the ledger from a durable store on boot.

        Name encodes the intended call site — this is BOOT-ONLY. The
        method clears the in-memory deque before re-loading, so calling
        it mid-session would silently drop any entries `record()` had
        added since the previous boot. The name protects that contract
        without an explicit assertion (a guard would have broken the
        re-call-with-same-input idempotency test).

        Idempotent — clears the existing deque first so a re-call on the
        same instance doesn't double-stack. Newest-first input order is
        preserved (the deque keeps newest at the LEFT, same as record()).

        Returns the number of summaries actually loaded (capped at
        `max_history`). Out-of-budget summaries silently drop.

        No-op when the input is empty — the ledger stays in its default
        (empty) state, which matches the pre-Plan-8 behavior exactly.
        """
        items = list(summaries or [])
        self._history.clear()
        loaded = 0
        # Iterate forward — appendleft preserves the input's newest-first
        # ordering only when we process newest-first and appendleft, which
        # would REVERSE it. So we extend from the right instead: the FIRST
        # item in the input ends up at the LEFT (newest) of the deque.
        for s in items[: self.max_history]:
            self._history.append(s)
            loaded += 1
        return loaded

    def recent(self, n: int = 4) -> list[EpisodeSummary]:
        """The `n` most-recent summaries, newest first."""
        n = max(0, int(n))
        return list(self._history)[:n]

    def recent_verdict_lines(self, n: int | None = None) -> tuple[str, ...]:
        """The verdict `line` of the `n` most-recent episodes, newest first.

        The host's signature moment is the verdict line, so these are the
        phrasings most prone to recurring across repos. Fed into the
        cross-episode "do NOT reuse" avoid list (host_phrases) so the verdict
        sentence — and any tic embedded in it — varies every episode. `n=None`
        returns the full bounded window (persists cross-session via hydrate)."""
        cap = self.max_history if n is None else max(0, int(n))
        return tuple(
            s.verdict_line.strip()
            for s in list(self._history)[:cap]
            if (s.verdict_line or "").strip()
        )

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
