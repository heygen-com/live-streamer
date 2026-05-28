"""chat_ingester entrypoint: `python -m chat_ingester`.

Wires the full pipeline:

    Twitch IRC  →  url_filter  →  dedup  →  ack_writer  →  queue_store
                                                              │
                                                              ▼
                                              state/chat_queue.sqlite
                                                  (showrunner reads)

Config via environment variables (set in scripts/05-run-chat-ingester.sh):
  TWITCH_BOT_TOKEN     OAuth token with chat:read scope ("oauth:..." or bare)
  TWITCH_BOT_NICK      The bot account's Twitch username
  TWITCH_CHANNEL       The channel to join (without leading '#')
  CHAT_QUEUE_DB        Path to the SQLite queue (default: state/chat_queue.sqlite)
  ANTHROPIC_API_KEY    For the Haiku ack writer (same key the showrunner uses)
  ACK_LLM_MODEL        Optional Haiku model override
  CHAT_QUEUE_CAP       Max pending requests before dropping (default 20)
  CHAT_BLOCKLIST_FILE  Optional path to newline-delimited blocked substrings

Anti-abuse (v1): per-user 60s cooldown, per-repo 5-min dedupe, queue cap
(default 20, silent drop past it), optional repo-substring blocklist.
Access is open to all chatters (operator's explicit choice) — the gate
function `_is_allowed_user` is a one-line swap point for sub-only or an
allowlist later.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from .ack_writer import AckWriter
from .dedup import DedupState
from .queue_store import EnqueueRequest, QueueStore
from .twitch_reader import ChatMessage, TwitchIRCReader
from .url_filter import extract_github_repo


logger = logging.getLogger("chat_ingester")


def _default_db_path() -> Path:
    # state/chat_queue.sqlite, sibling to logs/ — resolved relative to
    # the repo root (two levels up from this file's package).
    repo_root = Path(__file__).resolve().parent.parent.parent
    return repo_root / "state" / "chat_queue.sqlite"


def _load_blocklist(path_str: str | None) -> frozenset[str]:
    """Load newline-delimited blocked substrings (case-insensitive).

    A repo whose owner/name contains any of these is dropped before the
    ack is written. Cheap NSFW/troll guard for an open-to-all channel.
    Missing file → empty set (no blocking)."""
    if not path_str:
        return frozenset()
    path = Path(path_str)
    if not path.exists():
        logger.info("chat_ingester.blocklist_absent path=%s", path)
        return frozenset()
    lines = [
        ln.strip().lower()
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    logger.info("chat_ingester.blocklist_loaded count=%d", len(lines))
    return frozenset(lines)


def _is_allowed_user(msg: ChatMessage) -> bool:
    """Access gate. v1 = open to all (operator's explicit choice).

    Swap point for v2: subscriber-only / mod-only (check IRC badges,
    which would need to be plumbed through ChatMessage) or an allowlist
    file. Keeping it as a single function means that change is local."""
    return True


class Ingester:
    def __init__(
        self,
        *,
        store: QueueStore,
        ack_writer: AckWriter,
        dedup: DedupState,
        queue_cap: int,
        blocklist: frozenset[str],
    ):
        self._store = store
        self._ack = ack_writer
        self._dedup = dedup
        self._queue_cap = queue_cap
        self._blocklist = blocklist

    async def handle_message(self, msg: ChatMessage) -> None:
        """The single callback wired to the Twitch reader. Runs the
        full filter → dedup → ack → enqueue pipeline. Best-effort:
        any drop logs a reason and returns; never raises."""
        # 1. Access gate.
        if not _is_allowed_user(msg):
            return
        # 2. Extract a GitHub repo URL.
        link = extract_github_repo(msg.text)
        if link is None:
            return  # not a github link; ignore silently
        # 3. Blocklist check (substring match on owner/repo).
        repo_lower = link.repo_slug.lower()
        if any(bad in repo_lower for bad in self._blocklist):
            logger.info(
                "chat_ingester.blocked user=%s repo=%s", msg.user, link.repo_slug,
            )
            return
        # 4. Dedup (per-user cooldown + per-repo window).
        reason = self._dedup.check_and_record(
            twitch_user=msg.user, repo_slug=link.repo_slug,
        )
        if reason is not None:
            logger.info(
                "chat_ingester.deduped user=%s repo=%s reason=%s",
                msg.user, link.repo_slug, reason,
            )
            return
        self._dedup.prune()
        # 5. Queue cap.
        pending = self._store.pending_count()
        if pending >= self._queue_cap:
            logger.warning(
                "chat_ingester.queue_full pending=%d cap=%d dropping user=%s repo=%s",
                pending, self._queue_cap, msg.user, link.repo_slug,
            )
            return
        # 6. Pre-bake the ack (LLM with template fallback + bad-URL path).
        ack = await self._ack.make_ack(
            twitch_user=msg.user,
            github_url=link.url,
            github_repo=link.repo_slug,
        )
        # 7. Enqueue.
        result = self._store.enqueue(EnqueueRequest(
            twitch_user=msg.user,
            twitch_msg_id=msg.msg_id,
            github_url=link.url,
            github_repo=link.repo_slug,
            ack_text=ack.text,
            ack_source=ack.source,
        ))
        if result.accepted:
            logger.info(
                "chat_ingester.enqueued id=%s user=%s repo=%s ack_source=%s",
                result.row_id, msg.user, link.repo_slug, ack.source,
            )
        else:
            logger.info(
                "chat_ingester.enqueue_skipped user=%s repo=%s reason=%s",
                msg.user, link.repo_slug, result.reason,
            )


async def _amain() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    token = os.environ.get("TWITCH_BOT_TOKEN", "").strip()
    nick = os.environ.get("TWITCH_BOT_NICK", "").strip()
    channel = os.environ.get("TWITCH_CHANNEL", "").strip()
    if not token or not nick or not channel:
        logger.error(
            "chat_ingester.missing_config — set TWITCH_BOT_TOKEN, "
            "TWITCH_BOT_NICK, TWITCH_CHANNEL"
        )
        return 2

    db_path = os.environ.get("CHAT_QUEUE_DB") or str(_default_db_path())
    queue_cap = int(os.environ.get("CHAT_QUEUE_CAP", "20"))
    blocklist = _load_blocklist(os.environ.get("CHAT_BLOCKLIST_FILE"))

    store = QueueStore(db_path)
    store.open()
    dedup = DedupState()

    # template_only: the showrunner regenerates a context-aware ack at
    # fire time (it has the recent-spoken context this process lacks).
    # So the ingester's ack is just a cheap fallback — skip the Haiku
    # call here. The bad-URL precheck + apology still runs.
    from .ack_writer import AckWriterConfig
    # NOTE on CostCap: AckWriter accepts a `cost_cap=` kwarg (see
    # ack_writer.py), but chat_ingester runs in its OWN venv that does
    # NOT have the `showrunner` package installed (verified by reading
    # chat_ingester/pyproject.toml — deps are anthropic + httpx only).
    # So we CANNOT import showrunner.cost_cap.CostCap here. In practice
    # the default config above (template_only=True) means _call_llm is
    # never invoked by chat_ingester anyway — the Haiku ack writer is
    # bypassed. CostCap enforcement for chat_ingester would require
    # either (a) reading the cost_cap.json state file directly without
    # importing the class, or (b) adding showrunner as a dependency
    # (which pulls in playwright, etc. — heavy). Deferred.
    async with AckWriter(
        config=AckWriterConfig(template_only=True),
    ) as ack_writer:
        ingester = Ingester(
            store=store,
            ack_writer=ack_writer,
            dedup=dedup,
            queue_cap=queue_cap,
            blocklist=blocklist,
        )
        reader = TwitchIRCReader(
            token=token,
            nick=nick,
            channel=channel,
            on_message=ingester.handle_message,
        )
        logger.info(
            "chat_ingester.started channel=#%s db=%s queue_cap=%d",
            channel, db_path, queue_cap,
        )
        try:
            await reader.run()
        except KeyboardInterrupt:
            logger.info("chat_ingester.interrupted")
        finally:
            store.close()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain()))


if __name__ == "__main__":
    main()
