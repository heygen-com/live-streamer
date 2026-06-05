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
  CHAT_USER_COOLDOWN_SEC  Per-user min gap between submissions (default 3; 0 disables)
  CHAT_BLOCKLIST_FILE  Optional path to newline-delimited blocked substrings

Anti-abuse (v1): per-user ~3s cooldown (env CHAT_USER_COOLDOWN_SEC), per-repo 5-min dedupe, queue cap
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
from .dedup import DedupConfig, DedupState
from .queue_store import EnqueueEvent, EnqueueRequest, EnqueueVibe, QueueStore
from .twitch_reader import ChatMessage, TwitchIRCReader
from .url_filter import extract_github_repo


logger = logging.getLogger("chat_ingester")


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _default_db_path() -> Path:
    # state/chat_queue.sqlite, sibling to logs/ — resolved relative to
    # the repo root (two levels up from this file's package).
    return _repo_root() / "state" / "chat_queue.sqlite"


def _load_env_from_neighbors() -> None:
    """Load ANTHROPIC_API_KEY (and friends) from sibling .env files when the
    ingester's own shell didn't export them — so the Haiku ack writer actually
    has a key and the IRC reply is LLM, not a template. Existing env wins."""
    root = _repo_root()
    for env_path in (
        root / ".env",  # canonical single root .env (preferred); per-package below are legacy fallbacks
        root / "chat_ingester" / ".env",
        root / "showrunner" / ".env",
        root / "script_producer" / ".env",
        root / "stream_orchestrator" / ".env",
    ):
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export "):]
            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def _make_verdict_lookup(db_path: str, ttl_hours: float):
    """Build a slug -> (score, verdict_line) | None reader over the showrunner's
    verdicts.sqlite (READ-ONLY), within the dedup TTL window. Returns None when
    the repo hasn't been roasted recently / the DB is absent. Best-effort — any
    error returns None so the ack path degrades to the fresh-look reply."""
    import sqlite3
    from datetime import datetime, timedelta, timezone

    def _lookup(slug: str):
        slug = (slug or "").strip()
        if not slug or not os.path.exists(db_path):
            return None
        cutoff = None
        if ttl_hours and ttl_hours > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=ttl_hours)).isoformat()
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except sqlite3.Error:
            return None
        try:
            # Prefer the spoken leaderboard (repo_scores); fall back to the
            # durable dedup ledger (roasted_repos). Newest row wins.
            for table, ts_col in (("repo_scores", "ruled_at"), ("roasted_repos", "recorded_at")):
                q = (
                    f"SELECT COALESCE(score, 0), COALESCE(verdict_line, '') FROM {table} "
                    f"WHERE LOWER(repo) = LOWER(?)"
                )
                args: list = [slug]
                if cutoff is not None:
                    q += f" AND {ts_col} >= ?"
                    args.append(cutoff)
                q += " ORDER BY id DESC LIMIT 1"
                try:
                    row = conn.execute(q, args).fetchone()
                except sqlite3.Error:
                    row = None
                if row is not None:
                    try:
                        return (int(row[0]), str(row[1] or ""))
                    except (TypeError, ValueError):
                        return None
            return None
        finally:
            conn.close()

    return _lookup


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


# Bot / non-human accounts whose messages must never become chat_events or
# reactions. nightbot posted "Drop a GitHub repo link…" and the avatar reacted
# to it on stream ("Nightbot out here doing my job for me") — a bot talking to a
# bot. The set is lowercased login names; `CHAT_IGNORED_USERS` (comma-separated)
# extends it, and the channel's own bot nick (`TWITCH_BOT_NICK`) is added at
# startup so the avatar never reacts to its own posted acks.
_DEFAULT_IGNORED_USERS: frozenset[str] = frozenset({
    "nightbot", "streamlabs", "streamelements", "moobot", "wizebot",
    "fossabot", "soundalerts", "pretzelrocks", "commanderroot",
})


def _ignored_users() -> frozenset[str]:
    users = set(_DEFAULT_IGNORED_USERS)
    extra = os.environ.get("CHAT_IGNORED_USERS", "")
    users |= {u.strip().lower() for u in extra.split(",") if u.strip()}
    own = os.environ.get("TWITCH_BOT_NICK", "").strip().lower()
    if own:
        users.add(own)
    return frozenset(users)


_IGNORED_USERS: frozenset[str] = _ignored_users()


def _is_allowed_user(msg: ChatMessage) -> bool:
    """Access gate. v1 = open to all HUMANS; chat/stream BOTS are dropped here
    (2026-06-02) so their messages never enter chat_events and the avatar never
    reacts to a bot — verified live: it replied to nightbot's canned promo.

    Swap point for v2: subscriber-only / mod-only (check IRC badges, which would
    need to be plumbed through ChatMessage) or an allowlist file. Keeping it as a
    single function means that change is local."""
    return (msg.user or "").strip().lower() not in _IGNORED_USERS


class Ingester:
    def __init__(
        self,
        *,
        store: QueueStore,
        ack_writer: AckWriter,
        dedup: DedupState,
        queue_cap: int,
        blocklist: frozenset[str],
        chat_sender=None,  # optional async callable: (text: str) -> bool
    ):
        self._store = store
        self._ack = ack_writer
        self._dedup = dedup
        self._queue_cap = queue_cap
        self._blocklist = blocklist
        # 2026-05-29: optional async callable for posting a written
        # acknowledgement back to Twitch chat (`@user got it, repo queued`).
        # When wired (typically `reader.send_message`), an accepted URL
        # enqueue triggers an immediate sub-second IRC reply — independent
        # of the avatar's spoken ack which happens later when the episode
        # for that URL fires. None disables the IRC reply path entirely.
        self._chat_sender = chat_sender

    async def handle_message(self, msg: ChatMessage) -> None:
        """The single callback wired to the Twitch reader. Runs the
        full filter → dedup → ack → enqueue pipeline. Best-effort:
        any drop logs a reason and returns; never raises.

        Every message — URL or chatter — is written to the unified
        chat_events stream so the showrunner's reactor sees one ordered
        feed. URLs ADDITIONALLY land in chat_requests (the episode picker
        reads that table to pick the next repo to roast).
        """
        # 1. Access gate.
        if not _is_allowed_user(msg):
            return
        text_clean = (msg.text or "").strip()
        if not text_clean:
            return

        # 2. Extract a GitHub repo URL (may be None for plain chatter).
        link = extract_github_repo(msg.text)

        # 3. Unified event write — EVERY message lands here, ordered, so
        # the reactor can choose to react across both URL drops and
        # chatter with the same context. Cap text at 280 chars: the
        # reactor reads only the message body, so a 4kb copy-paste would
        # blow the prompt budget for no useful signal.
        try:
            self._store.enqueue_event(EnqueueEvent(
                twitch_user=msg.user,
                twitch_msg_id=msg.msg_id,
                text=text_clean[:280],
                github_url=link.url if link is not None else None,
                github_repo=link.repo_slug if link is not None else None,
            ))
        except Exception as e:  # noqa: BLE001 — event writes must never raise
            logger.debug(
                "chat_ingester.event_insert_failed user=%s error=%s",
                msg.user, str(e)[:120],
            )

        # 4. Non-URL messages stop here — reactor consumes chat_events.
        if link is None:
            return

        # 5. URL path: blocklist + dedup + cap + chat_requests enqueue.
        repo_lower = link.repo_slug.lower()
        if any(bad in repo_lower for bad in self._blocklist):
            logger.info(
                "chat_ingester.blocked user=%s repo=%s", msg.user, link.repo_slug,
            )
            return
        reason = self._dedup.check_and_record(
            twitch_user=msg.user, repo_slug=link.repo_slug,
        )
        if reason is not None:
            logger.info(
                "chat_ingester.deduped user=%s repo=%s reason=%s",
                msg.user, link.repo_slug, reason,
            )
            # Item 5 (2026-06-01): a per-user COOLDOWN drop means "you're going
            # too fast", not "your link is bad" — tell the chatter so the
            # submission doesn't vanish silently (they'd otherwise think the
            # bot ignored them and never resend). Other dedup reasons stay
            # quiet: a repo we already roasted recently shouldn't invite a
            # resend. Best-effort written reply; never crashes ingest.
            if reason.startswith("user_cooldown_") and self._chat_sender is not None:
                cooldown_reply = (
                    f"@{msg.user} easy — give it a sec before your next drop, "
                    "then resend it."
                )
                try:
                    await self._chat_sender(cooldown_reply)
                    logger.info(
                        "chat_ingester.cooldown_reply_sent user=%s repo=%s",
                        msg.user, link.repo_slug,
                    )
                except Exception as e:  # noqa: BLE001 — IRC reply must never crash ingest
                    logger.warning(
                        "chat_ingester.cooldown_reply_failed user=%s error=%s",
                        msg.user, str(e)[:160],
                    )
            return
        self._dedup.prune()
        pending = self._store.pending_count()
        if pending >= self._queue_cap:
            logger.warning(
                "chat_ingester.queue_full pending=%d cap=%d dropping user=%s repo=%s",
                pending, self._queue_cap, msg.user, link.repo_slug,
            )
            return
        # 6. Pre-bake the ack (LLM with template fallback + bad-URL path).
        # The showrunner no longer speaks ack_text directly — the episode
        # author handles the named acknowledgement — but ack_writer still
        # runs the HEAD URL check that catches dead/private repos before
        # the show wastes a compile on them. ack_text persists for
        # backward-compat with already-enqueued rows and as a fallback if
        # the episode author misbehaves.
        ack = await self._ack.make_ack(
            twitch_user=msg.user,
            github_url=link.url,
            github_repo=link.repo_slug,
        )
        # 7. Enqueue into the episode picker's queue.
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
            # 2026-05-29: written IRC reply. Posts a sub-second written
            # acknowledgement so the viewer sees "got it" in chat
            # immediately — independent of the spoken ack which lands
            # when the episode for this URL eventually airs. Best-effort:
            # any failure logs and the show continues.
            if self._chat_sender is not None:
                template = (
                    "@{user} got it — {repo} queued."
                    if ack.source != "template_bad_url"
                    else "@{user} that link doesn't load — try a public repo."
                )
                reply = template.format(user=msg.user, repo=link.repo_slug)
                try:
                    sent = await self._chat_sender(reply)
                    logger.info(
                        "chat_ingester.irc_reply_sent user=%s repo=%s sent=%s",
                        msg.user, link.repo_slug, sent,
                    )
                except Exception as e:  # noqa: BLE001 — IRC reply must never crash ingest
                    logger.warning(
                        "chat_ingester.irc_reply_failed user=%s error=%s",
                        msg.user, str(e)[:160],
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
    # Pull ANTHROPIC_API_KEY (etc.) from sibling .env files if the shell didn't
    # export them — so the LLM ack actually has a key.
    _load_env_from_neighbors()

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
    # 2026-06-01: per-user cooldown dropped from 60s to ~3s (env-configurable
    # via CHAT_USER_COOLDOWN_SEC; 0 disables it). The 60s gate was too coarse —
    # a viewer who fixed a typo or dropped a second repo got silently held for a
    # full minute. The real abuse guards are the per-repo 5-min dedupe and the
    # queue cap, both unchanged; 3s only stops a single fast-typer from
    # machine-gunning the queue. The cooldown talkback still fires when it trips.
    try:
        cooldown_sec = float(os.environ.get("CHAT_USER_COOLDOWN_SEC", "3"))
    except ValueError:
        logger.warning("chat_ingester.bad_cooldown_env using default 3s")
        cooldown_sec = 3.0
    dedup = DedupState(cfg=DedupConfig(per_user_cooldown_sec=cooldown_sec))

    # 2026-06-02: the IRC text reply is now LLM-authored (template_only OFF) and
    # roasted-aware. Previously the ingester forced template_only=True on the
    # theory that "the showrunner does the real ack at fire time" — but that's
    # the SPOKEN ack; the TEXT a viewer sees in Twitch chat is THIS process's
    # ack, and it was always a template. So: enable Haiku here, and feed it a
    # read-only verdict lookup so a re-drop gets "already roasted that — it got
    # X" instead of "here we go". Falls back to a (roasted-aware) template on
    # LLM failure/timeout, so the viewer always sees something.
    from .ack_writer import AckWriterConfig

    verdicts_db = os.environ.get("VERDICTS_DB", "").strip() or str(
        _repo_root() / "state" / "verdicts.sqlite"
    )
    try:
        _ttl_hours = float(os.environ.get("SHOWRUNNER_ROAST_DEDUP_TTL_HOURS", "30"))
    except ValueError:
        _ttl_hours = 30.0
    verdict_lookup = _make_verdict_lookup(verdicts_db, _ttl_hours)
    logger.info(
        "chat_ingester.ack_writer_config llm=on verdicts_db=%s ttl_hours=%s anthropic_key=%s",
        verdicts_db, _ttl_hours, bool(os.environ.get("ANTHROPIC_API_KEY")),
    )
    # CostCap is not wired here (chat_ingester's venv lacks the showrunner
    # package); the Haiku ack spend is tiny (~$0.0005/ack). Deferred.
    async with AckWriter(
        config=AckWriterConfig(),  # template_only defaults False → LLM on
        verdict_lookup=verdict_lookup,
    ) as ack_writer:
        # Reader + ingester form a cycle (ingester needs reader.send_message;
        # reader needs ingester.handle_message). Resolve via a small forwarder
        # holder so both can be constructed independently.
        _ingester_box: dict = {"ingester": None}

        async def _forward(msg: ChatMessage) -> None:
            inst = _ingester_box["ingester"]
            if inst is not None:
                await inst.handle_message(msg)

        reader = TwitchIRCReader(
            token=token,
            nick=nick,
            channel=channel,
            on_message=_forward,
        )
        ingester = Ingester(
            store=store,
            ack_writer=ack_writer,
            dedup=dedup,
            queue_cap=queue_cap,
            blocklist=blocklist,
            chat_sender=reader.send_message,
        )
        _ingester_box["ingester"] = ingester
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
