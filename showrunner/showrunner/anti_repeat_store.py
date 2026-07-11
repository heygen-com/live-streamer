"""Cross-session persistence for the in-memory anti-repeat buffers.

The autonomous loop keeps two short bounded deques in memory:
  * `_recently_visited`     — URLs the avatar has steered to, used by the
                              reactive planner so the next pick is fresh
  * `_recent_spoken_texts`  — the last few scenes' narrations, used by the
                              anti-repeat validator and chat-ack generator
                              to avoid back-to-back phrasing repeats

Both are bounded (~6-8 entries) — small enough that "lose on restart"
is a minor UX hit (slightly higher chance of re-visiting a repo we just
covered, or echoing a phrase used right before the restart), but big
enough that recovering the state is worth a tiny JSON file.

This module is the persistence layer for that state. It mirrors
`cost_cap.py`'s shape: atomic JSON writes, fail-safe loads, never
raises to the caller. The avatar must boot cleanly even if the file
is missing, corrupt, or schema-drifted from a future revision — fresh
empty state is always a valid fallback.

Design notes:
- **Append-and-overwrite, not append-only**: we always serialize the
  WHOLE bounded snapshot (~250 bytes). No diff/log/rotate logic.
- **Atomic via temp + fsync + rename**: same pattern as cost_cap, so
  a process crash mid-save can't produce a half-written file.
- **Save cadence is the caller's call** — typical use: save after every
  completed scene. ~1 write per ~22s of audio. Trivial I/O cost.
- **Per-show, not per-user**: state goes in the project's `state/`
  directory next to chat_queue.sqlite and verdicts.sqlite. A single
  show host on one machine has one state file.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class AntiRepeatState:
    """Serializable snapshot of the loop's anti-repeat buffers.

    Both fields are ordered newest-first by convention (matches the
    in-memory deque's appendleft/append usage at the consumer side).
    """

    recently_visited: tuple[str, ...] = ()
    recent_spoken_texts: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        return {
            "schema_version": _SCHEMA_VERSION,
            "recently_visited": list(self.recently_visited),
            "recent_spoken_texts": list(self.recent_spoken_texts),
        }


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON atomically — temp file, fsync, rename. Same pattern
    cost_cap.py uses; identical guarantees against half-written files
    on a process crash mid-save."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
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


def load_state(path: Path | str) -> AntiRepeatState:
    """Read the persisted state. Returns an empty state on ANY failure
    (file missing, JSON malformed, wrong schema_version, wrong shape,
    permission denied — all treated equally). Never raises.

    A future revision can bump `_SCHEMA_VERSION` and add a migration
    branch here. For now: unknown version → fresh state. Fresh state
    is always safe; the loop just starts with empty anti-repeat
    buffers (same as a brand-new install)."""
    p = Path(path)
    if not p.exists():
        return AntiRepeatState()
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(
            "anti_repeat_store.load_failed path=%s error=%s — starting fresh",
            p, str(e)[:120],
        )
        return AntiRepeatState()
    if not isinstance(data, dict):
        logger.warning(
            "anti_repeat_store.load_wrong_shape path=%s — starting fresh", p,
        )
        return AntiRepeatState()
    version = data.get("schema_version")
    if version != _SCHEMA_VERSION:
        logger.info(
            "anti_repeat_store.schema_version_mismatch path=%s found=%s expected=%s — starting fresh",
            p, version, _SCHEMA_VERSION,
        )
        return AntiRepeatState()
    rv_raw = data.get("recently_visited", [])
    rst_raw = data.get("recent_spoken_texts", [])
    if not isinstance(rv_raw, list) or not isinstance(rst_raw, list):
        logger.warning(
            "anti_repeat_store.load_wrong_field_types path=%s — starting fresh", p,
        )
        return AntiRepeatState()
    # Coerce defensively; a bad entry shouldn't kill the whole snapshot.
    recently_visited = tuple(str(x) for x in rv_raw if isinstance(x, str))
    recent_spoken_texts = tuple(str(x) for x in rst_raw if isinstance(x, str))
    return AntiRepeatState(
        recently_visited=recently_visited,
        recent_spoken_texts=recent_spoken_texts,
    )


def save_state(path: Path | str, state: AntiRepeatState) -> bool:
    """Atomically persist the snapshot. Returns True on success, False
    on any error (logged at WARNING). Never raises — persistence must
    not crash the show."""
    p = Path(path)
    try:
        _atomic_write_json(p, state.to_payload())
    except Exception as e:  # noqa: BLE001 — persistence is best-effort
        logger.warning(
            "anti_repeat_store.save_failed path=%s error=%s",
            p, str(e)[:160],
        )
        return False
    return True
