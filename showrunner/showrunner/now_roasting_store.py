"""Cross-process publish/read of the "currently being roasted" repo.

The showrunner's `_episode_repo_url` lives in memory; the orchestrator
(separate process) needs to see it to render an accurate "now roasting"
chip in the OBS queue overlay.

Before this module, the overlay computed `now_roasting` from
`chat_requests` rows whose status='fired' — i.e., the most-recently
chat-driven episode. When the show is on a seed/trending episode (no
chat submitter), the overlay showed STALE info (the LAST chat URL the
avatar acked, possibly hours ago). Verified live 2026-05-29: overlay
said "heyular dropped hyperframes" while the avatar was actually on
the ruff seed.

This module is the small cross-process bridge:
  * Loop writes `state/now_roasting.json` whenever `_episode_repo_url`
    changes (episode boundary).
  * Orchestrator reads it with a TTL — if the file is fresh (≤
    `default_max_age_sec`, default 600s = 10 min), it's authoritative.
    Stale or missing → fall back to chat_requests fired-row logic
    (which is still better than nothing for chat-driven episodes).

Same atomic-JSON pattern as `anti_repeat_store.py` and `cost_cap.py`:
temp file + fsync + rename. Fail-safe loads — a corrupt file looks
identical to a missing file from the reader's POV.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


_SCHEMA_VERSION = 1
# Default freshness window: 10 minutes. An episode rarely runs longer
# than this; if we haven't heard a new `publish_now_roasting` call in
# 10 min, the show either stopped or stalled and the overlay should
# treat the value as stale (fall back to chat_requests logic).
DEFAULT_MAX_AGE_SEC = 600.0


@dataclass(frozen=True)
class NowRoasting:
    """Snapshot of what episode the show is currently working on.

    `submitter` is the twitch_user when the episode is chat-driven,
    None for seed/trending episodes. The overlay only shows the
    submitter line when non-None (so seed episodes display the repo
    slug alone, not "@None's pick")."""

    repo_url: str
    repo_slug: str = ""
    submitter: str | None = None
    started_at: str = ""  # ISO UTC

    def to_payload(self) -> dict:
        return {
            "schema_version": _SCHEMA_VERSION,
            "repo_url": self.repo_url,
            "repo_slug": self.repo_slug,
            "submitter": self.submitter,
            "started_at": self.started_at,
        }


def _atomic_write_json(path: Path, data: dict) -> None:
    """Atomic temp-file + fsync + rename. Same pattern the other
    state stores use; safe against half-written files on crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def publish_now_roasting(
    path: Path | str,
    *,
    repo_url: str,
    submitter: str | None = None,
    repo_slug: str = "",
) -> bool:
    """Best-effort: write the current episode snapshot. Returns False
    on any error (logged at WARNING). Never raises — overlay state is
    a side-effect, not load-bearing.

    Caller stamps the wall clock here (UTC ISO). `repo_slug` is
    optional; the orchestrator can derive it from `repo_url` if
    omitted."""
    p = Path(path)
    snapshot = NowRoasting(
        repo_url=repo_url or "",
        repo_slug=repo_slug or "",
        submitter=submitter,
        started_at=_now_iso(),
    )
    try:
        _atomic_write_json(p, snapshot.to_payload())
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "now_roasting_store.publish_failed path=%s error=%s",
            p, str(e)[:160],
        )
        return False
    return True


def publish_score_reveal(
    path: Path | str,
    *,
    reveal_id: str,
    repo: str,
    score: int,
) -> bool:
    """Best-effort: write the current verdict-score reveal for the score-stamp
    OBS overlay (2026-06-01). Called at SPEAK time (verdict audio-complete), so
    the overlay slams the card in as the avatar says the number — NOT at author
    time (~30s ahead). The overlay fires once per new `reveal_id`; M1 reads this
    file with a short freshness window so a stale verdict can't re-fire on
    reload (the idle reset). Same atomic-write + fail-soft contract as
    `publish_now_roasting`. Never raises."""
    p = Path(path)
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "reveal_id": str(reveal_id or ""),
        "repo": str(repo or ""),
        "score": int(score),
        "set_at": _now_iso(),
    }
    try:
        _atomic_write_json(p, payload)
    except Exception as e:  # noqa: BLE001
        logger.warning("now_roasting_store.score_reveal_publish_failed path=%s error=%s", p, str(e)[:160])
        return False
    return True


def read_now_roasting(
    path: Path | str,
    *,
    max_age_sec: float = DEFAULT_MAX_AGE_SEC,
) -> NowRoasting | None:
    """Read the current snapshot if it's fresh. Returns None when:
      - File doesn't exist (show never wrote one)
      - File is malformed JSON / wrong shape / wrong schema_version
      - File's mtime is older than `max_age_sec` (show stopped or stalled)

    The reader uses FILE MTIME for staleness, not the `started_at`
    field — mtime is updated on every atomic rename, so a long
    episode that keeps re-publishing the same data still looks fresh.
    `started_at` is informational only."""
    p = Path(path)
    if not p.exists():
        return None
    try:
        mtime = p.stat().st_mtime
        age = max(0.0, datetime.now(timezone.utc).timestamp() - mtime)
    except OSError:
        return None
    if age > max_age_sec:
        return None
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != _SCHEMA_VERSION:
        return None
    repo_url = str(data.get("repo_url") or "")
    if not repo_url:
        return None
    submitter_raw = data.get("submitter")
    submitter = str(submitter_raw) if isinstance(submitter_raw, str) and submitter_raw else None
    return NowRoasting(
        repo_url=repo_url,
        repo_slug=str(data.get("repo_slug") or ""),
        submitter=submitter,
        started_at=str(data.get("started_at") or ""),
    )
