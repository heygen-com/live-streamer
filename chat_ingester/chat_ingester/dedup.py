"""Per-user cooldown + per-repo dedupe for chat submissions.

In-memory only — restarts reset the state, which is intentional: a
restart usually means the show is starting fresh and cooldowns from
hours ago aren't meaningful. Hard dedupe of identical Twitch message
IDs across restarts is handled at the SQLite layer via the
twitch_msg_id UNIQUE constraint.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(frozen=True)
class DedupConfig:
    # One submission per user per minute. Cheap server-side spam
    # control; a real raid would still saturate the 20-cap queue,
    # but per-user cooldown stops a single fast typer from filling
    # the queue alone.
    per_user_cooldown_sec: float = 60.0
    # If two viewers submit the same repo within this window, drop
    # the second silently. Default 5 min — the show takes ~2-3 min
    # to roast one repo, so 5 min covers "the avatar already did it,
    # just came up".
    repo_dedupe_window_sec: float = 300.0


@dataclass
class DedupState:
    cfg: DedupConfig = field(default_factory=DedupConfig)
    # twitch_user (lowercase) → wall_clock_ms of last accepted submit
    _last_submit_per_user: dict[str, float] = field(default_factory=dict)
    # "owner/repo" (lowercase) → wall_clock_ms of last accepted submit
    _last_submit_per_repo: dict[str, float] = field(default_factory=dict)

    def check_and_record(
        self,
        *,
        twitch_user: str,
        repo_slug: str,
        now: float | None = None,
    ) -> str | None:
        """Decide whether to accept this submission.

        Returns None if accepted. Returns a short reason string if
        rejected — callers should log it (and v2 might post it back
        to Twitch chat as a reply).
        """
        if now is None:
            now = time.monotonic()
        user_key = twitch_user.lower().strip()
        repo_key = repo_slug.lower().strip()
        if not user_key or not repo_key:
            return "missing_user_or_repo"

        last_user = self._last_submit_per_user.get(user_key)
        if last_user is not None and (now - last_user) < self.cfg.per_user_cooldown_sec:
            remaining = self.cfg.per_user_cooldown_sec - (now - last_user)
            return f"user_cooldown_{remaining:.0f}s_left"

        last_repo = self._last_submit_per_repo.get(repo_key)
        if last_repo is not None and (now - last_repo) < self.cfg.repo_dedupe_window_sec:
            return "repo_recently_submitted"

        # Accept — record both timestamps.
        self._last_submit_per_user[user_key] = now
        self._last_submit_per_repo[repo_key] = now
        return None

    def prune(self, *, now: float | None = None) -> None:
        """Drop entries past their cooldown so the dict doesn't grow
        unboundedly on a long-running stream. Call periodically (e.g.,
        every queue write)."""
        if now is None:
            now = time.monotonic()
        user_cutoff = now - self.cfg.per_user_cooldown_sec
        repo_cutoff = now - self.cfg.repo_dedupe_window_sec
        self._last_submit_per_user = {
            k: v for k, v in self._last_submit_per_user.items() if v >= user_cutoff
        }
        self._last_submit_per_repo = {
            k: v for k, v in self._last_submit_per_repo.items() if v >= repo_cutoff
        }
