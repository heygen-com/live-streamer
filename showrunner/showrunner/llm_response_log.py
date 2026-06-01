"""Durable, append-only JSONL log of raw LLM responses.

Why: the episode author's full raw response previously lived only in memory
(`EpisodePlan.raw_response`) and was mirrored to `/debug` only while M1 was
up. For a 6-day unattended run we want every author/scout/transition
response on disk so voice quality and bad episodes can be reviewed after the
fact — and so a parse failure leaves a forensic trail.

Design (matches the codebase's fail-safe state-file discipline):
- **Append-only JSONL**: one record per line. Append is the only write;
  no rewrite, no lock contention with readers.
- **Best-effort**: any IO/serialization error logs at WARNING and is
  swallowed. Logging an LLM response must NEVER crash the show.
- **Survives bad lines on read**: `read_all` skips malformed/truncated
  lines instead of raising, so a crash mid-write can't poison analysis.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


class LLMResponseLog:
    """Append raw LLM responses to a JSONL file. Cheap to construct."""

    def __init__(self, path: str | Path):
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def append(self, *, kind: str, raw: str, meta: dict | None = None) -> bool:
        """Append one record: {ts, kind, response_chars, raw, meta?}.

        `kind` identifies the call (e.g. "scene", "scout", "episode_author").
        Returns True on success, False on any error (logged, never raised).
        """
        try:
            record: dict = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "kind": kind,
                "response_chars": len(raw or ""),
                "raw": raw or "",
            }
            if meta:
                record["meta"] = meta
            line = json.dumps(record, ensure_ascii=False)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Append mode: a single write of a <PIPE_BUF line is atomic on
            # POSIX, so concurrent appends don't interleave within a line.
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            return True
        except Exception as e:  # noqa: BLE001 - logging must not crash the show
            logger.warning("llm_response_log.append_failed path=%s error=%s", self._path, str(e)[:160])
            return False

    @staticmethod
    def read_all(path: str | Path) -> Iterator[dict]:
        """Yield each well-formed record, skipping malformed/truncated lines.

        A missing file yields nothing. A half-written final line (process
        died mid-append) is skipped rather than raising."""
        p = Path(path)
        try:
            handle = open(p, "r", encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as e:
            logger.warning("llm_response_log.open_failed path=%s error=%s", p, str(e)[:160])
            return
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError):
                    continue  # skip a corrupt/truncated line
                if isinstance(obj, dict):
                    yield obj
