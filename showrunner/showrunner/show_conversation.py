"""Append-only conversation log for the show — Claude Code-style.

Every spoken narration, every verdict, every reactor interjection, every
chat event lands here in arrival order: a durable, replayable record of
"what the avatar said and what chat said". One JSON record per line,
append-only, UUID-linked.

Ported (trimmed) from the deadair-fixes branch: the rollup/compaction and
analysis-only replay were intentionally left out to keep this small. Disk
growth is one short line per scene/verdict/event — bounded for a 6-day run,
and the disk watchdog covers the worst case.

Write API (all best-effort, never raise):
  - append_scene_spoken(...)  — on scene completed
  - append_verdict(...)       — on verdict persisted
  - append_reactor(...)       — on chat-reaction inserted
  - append_chat_event(...)    — on a chat event consumed
  - close()                   — session_end

Read API (tail reads, skip malformed lines):
  - recent_narrations(n)
  - last_verdict()
  - recent_chat_events(n)

Failure mode: any IO/serialization error is logged at WARNING and swallowed.
A truncated/corrupt line is skipped on read. Losing this log must never
crash the show.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TYPE_SESSION_START = "session_start"
TYPE_SCENE_SPOKEN = "scene_spoken"
TYPE_VERDICT = "verdict"
TYPE_REACTOR = "reactor"
TYPE_CHAT_EVENT = "chat_event"
TYPE_SESSION_END = "session_end"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_uuid() -> str:
    return str(uuid.uuid4())


@dataclass(frozen=True)
class ConversationRecord:
    """One line in show_conversation.jsonl. Fields are optional per type."""

    uuid: str
    parent_uuid: str | None
    session_id: str
    timestamp: str  # ISO 8601 UTC
    type: str
    repo_url: str | None = None
    repo_slug: str | None = None
    scene_title: str | None = None
    source: str | None = None  # episode | transition | chat_react
    narration: str | None = None
    score: int | None = None
    verdict_line: str | None = None
    submitter: str | None = None
    twitch_user: str | None = None
    text: str | None = None
    duration_sec: float | None = None
    session_meta: dict | None = None

    _KNOWN = (
        "uuid", "parent_uuid", "session_id", "timestamp", "type",
        "repo_url", "repo_slug", "scene_title", "source", "narration",
        "score", "verdict_line", "submitter", "twitch_user", "text",
        "duration_sec", "session_meta",
    )

    @classmethod
    def from_json(cls, raw: str) -> "ConversationRecord | None":
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(d, dict) or "uuid" not in d or "type" not in d:
            return None
        kwargs = {k: d.get(k) for k in cls._KNOWN}
        try:
            return cls(**kwargs)
        except TypeError:
            return None

    def to_dict(self) -> dict:
        d = asdict(self)
        return {k: v for k, v in d.items() if v is not None}


class ShowConversation:
    """Append-only JSONL conversation log. Constructed once per process."""

    def __init__(
        self,
        path: str | Path,
        *,
        session_id: str | None = None,
        session_meta: dict | None = None,
    ) -> None:
        self._path = Path(path)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("show_conversation.mkdir_failed error=%s", str(e)[:160])
        self._session_id = session_id or _new_uuid()
        self._last_uuid: str | None = None
        self._closed = False
        self._write_session_start(session_meta or {})
        logger.info("show_conversation.open path=%s session_id=%s", self._path, self._session_id)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def path(self) -> Path:
        return self._path

    def close(self, *, session_meta: dict | None = None) -> None:
        """Write a session_end record. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._safe_append(type=TYPE_SESSION_END, _force=True, session_meta=session_meta or {})

    # ─── write API ────────────────────────────────────────────────────

    def append_scene_spoken(
        self,
        *,
        repo_url: str | None,
        repo_slug: str | None,
        scene_title: str,
        source: str,
        narration: str,
        submitter: str | None = None,
        duration_sec: float | None = None,
    ) -> None:
        self._safe_append(
            type=TYPE_SCENE_SPOKEN,
            repo_url=repo_url,
            repo_slug=repo_slug,
            scene_title=scene_title,
            source=source,
            narration=narration,
            submitter=submitter,
            duration_sec=duration_sec,
        )

    def append_verdict(
        self,
        *,
        repo_url: str,
        repo_slug: str,
        score: int,
        verdict_line: str,
        submitter: str | None = None,
    ) -> None:
        self._safe_append(
            type=TYPE_VERDICT,
            repo_url=repo_url,
            repo_slug=repo_slug,
            score=score,
            verdict_line=verdict_line,
            submitter=submitter,
        )

    def append_reactor(self, *, narration: str) -> None:
        self._safe_append(type=TYPE_REACTOR, narration=narration, source="chat_react")

    def append_chat_event(self, *, twitch_user: str, text: str, repo_slug: str | None = None) -> None:
        self._safe_append(type=TYPE_CHAT_EVENT, twitch_user=twitch_user, text=text, repo_slug=repo_slug)

    # ─── read API ─────────────────────────────────────────────────────

    def recent_narrations(self, n: int = 3) -> list[ConversationRecord]:
        return self._recent_of_type(TYPE_SCENE_SPOKEN, n)

    def recent_chat_events(self, n: int = 15) -> list[ConversationRecord]:
        return self._recent_of_type(TYPE_CHAT_EVENT, n)

    def last_verdict(self) -> ConversationRecord | None:
        for rec in self._iter_records_reversed():
            if rec.type == TYPE_VERDICT:
                return rec
        return None

    # ─── internals ────────────────────────────────────────────────────

    def _recent_of_type(self, type_: str, n: int) -> list[ConversationRecord]:
        n = max(0, int(n))
        if n == 0:
            return []
        kept: list[ConversationRecord] = []
        for rec in self._iter_records_reversed():
            if rec.type == type_:
                kept.append(rec)
                if len(kept) >= n:
                    break
        return kept

    def _write_session_start(self, session_meta: dict) -> None:
        self._safe_append(type=TYPE_SESSION_START, _force=True, session_meta=session_meta)

    def _safe_append(self, *, type: str, _force: bool = False, **fields: Any) -> None:
        if self._closed and not _force:
            return
        try:
            rec = ConversationRecord(
                uuid=_new_uuid(),
                parent_uuid=self._last_uuid,
                session_id=self._session_id,
                timestamp=_now_iso(),
                type=type,
                **fields,
            )
            self._append(rec)
        except Exception as e:  # noqa: BLE001 — writes must never raise
            logger.warning("show_conversation.append_failed type=%s error=%s", type, str(e)[:160])

    def _append(self, record: ConversationRecord) -> None:
        line = json.dumps(record.to_dict(), ensure_ascii=False) + "\n"
        # POSIX: a single append-mode write of <PIPE_BUF bytes is atomic, so
        # concurrent appends don't interleave within a line. Lines are <2KB.
        with self._path.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        self._last_uuid = record.uuid

    def _iter_records_reversed(self) -> Iterator[ConversationRecord]:
        if not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError as e:
            logger.warning("show_conversation.read_failed error=%s", str(e)[:160])
            return
        for line in reversed(lines):
            rec = ConversationRecord.from_json(line)
            if rec is not None:
                yield rec
