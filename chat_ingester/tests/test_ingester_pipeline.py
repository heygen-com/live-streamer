"""Ingester.handle_message: the full filter→dedup→ack→enqueue glue."""

from __future__ import annotations

import pytest

from chat_ingester.__main__ import Ingester
from chat_ingester.ack_writer import AckResult
from chat_ingester.dedup import DedupConfig, DedupState
from chat_ingester.queue_store import QueueStore
from chat_ingester.twitch_reader import ChatMessage


class _FakeAck:
    """Stand-in AckWriter that returns a canned ack without LLM/network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def make_ack(self, *, twitch_user, github_url, github_repo):
        self.calls.append((twitch_user, github_repo))
        return AckResult(
            text=f"{twitch_user} dropped {github_repo}. Let's see.",
            source="template",
        )


def _msg(text: str, *, user: str = "alice", msg_id: str = "m1") -> ChatMessage:
    return ChatMessage(user=user, msg_id=msg_id, text=text)


def _ingester(tmp_path, *, queue_cap: int = 20, blocklist=frozenset()) -> tuple[Ingester, QueueStore, _FakeAck]:
    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ack = _FakeAck()
    ing = Ingester(
        store=store,
        ack_writer=ack,  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=queue_cap,
        blocklist=blocklist,
    )
    return ing, store, ack


@pytest.mark.asyncio
async def test_valid_github_message_is_enqueued(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path)
    await ing.handle_message(_msg("check https://github.com/foo/bar"))
    assert store.pending_count() == 1
    assert ack.calls == [("alice", "foo/bar")]


@pytest.mark.asyncio
async def test_non_github_message_is_ignored(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path)
    await ing.handle_message(_msg("just chatting, no link"))
    assert store.pending_count() == 0
    assert ack.calls == []  # no ack call → no money spent


@pytest.mark.asyncio
async def test_bot_messages_are_dropped_entirely(tmp_path) -> None:
    """2026-06-02: chat/stream bots (nightbot etc.) are dropped at the access
    gate — their messages must NOT become chat_events (so the avatar never
    reacts to a bot) NOR chat_requests, URL or not."""
    ing, store, ack = _ingester(tmp_path)
    await ing.handle_message(_msg(
        "🔥 Drop a GitHub repo link in chat and the host will roast it live!",
        user="nightbot", msg_id="nb1",
    ))
    # A bot URL drop is also ignored.
    await ing.handle_message(_msg("https://github.com/foo/bar", user="streamlabs", msg_id="sl1"))
    assert store.pending_count() == 0
    assert ack.calls == []
    assert store._conn is not None
    evt_count = store._conn.execute("SELECT COUNT(*) FROM chat_events").fetchone()[0]
    assert evt_count == 0  # nothing from a bot reaches the reactor's feed
    # Case-insensitive on the login.
    await ing.handle_message(_msg("hi", user="NightBot", msg_id="nb2"))
    assert store._conn.execute("SELECT COUNT(*) FROM chat_events").fetchone()[0] == 0
    # A real human is unaffected.
    await ing.handle_message(_msg("real person here", user="alice", msg_id="a1"))
    assert store._conn.execute("SELECT COUNT(*) FROM chat_events").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_blocklisted_repo_is_dropped(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path, blocklist=frozenset({"nsfw", "badword"}))
    await ing.handle_message(_msg("https://github.com/someone/nsfw-thing"))
    assert store.pending_count() == 0
    assert ack.calls == []  # blocked BEFORE the ack call


@pytest.mark.asyncio
async def test_per_user_cooldown_drops_second_message(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path)
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    # Same user, different repo, immediately after — cooldown blocks it.
    await ing.handle_message(_msg("https://github.com/baz/qux", user="alice", msg_id="m2"))
    assert store.pending_count() == 1


@pytest.mark.asyncio
async def test_repo_dedupe_drops_second_submitter(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path)
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    # Different user, same repo, within window — repo dedupe blocks it.
    await ing.handle_message(_msg("https://github.com/foo/bar", user="bob", msg_id="m2"))
    assert store.pending_count() == 1


@pytest.mark.asyncio
async def test_queue_cap_drops_when_full(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path, queue_cap=2)
    # Three distinct users + repos; the third should be dropped at cap.
    await ing.handle_message(_msg("https://github.com/a/one", user="u1", msg_id="m1"))
    await ing.handle_message(_msg("https://github.com/b/two", user="u2", msg_id="m2"))
    await ing.handle_message(_msg("https://github.com/c/three", user="u3", msg_id="m3"))
    assert store.pending_count() == 2  # third dropped at cap


@pytest.mark.asyncio
async def test_duplicate_msg_id_not_double_enqueued(tmp_path) -> None:
    ing, store, ack = _ingester(tmp_path)
    # Same msg_id twice (e.g., reader redelivered). The dedup state
    # would block on user-cooldown, but even if it didn't, the SQLite
    # UNIQUE constraint stops a double row. Use different users to
    # bypass cooldown and isolate the msg_id guard.
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="dup"))
    # Force a fresh dedup window by using a different repo+user, but
    # reuse the msg_id — SQLite UNIQUE should reject.
    await ing.handle_message(_msg("https://github.com/x/y", user="bob", msg_id="dup"))
    assert store.pending_count() == 1


# ─── chat_events stream + IRC reply ────────────────────────────────────


@pytest.mark.asyncio
async def test_every_message_lands_in_chat_events_url_and_chatter(tmp_path) -> None:
    """URL drops AND plain chatter both land in chat_events; URL events
    additionally hit chat_requests. Verified via direct SQL since the
    reactor reads chat_events on the showrunner side."""
    ing, store, _ack = _ingester(tmp_path)
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    await ing.handle_message(_msg("just vibes", user="bob", msg_id="m2"))
    assert store._conn is not None
    rows = store._conn.execute(
        "SELECT twitch_user, text, github_repo FROM chat_events ORDER BY id"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0] == ("alice", "https://github.com/foo/bar", "foo/bar")
    assert rows[1] == ("bob", "just vibes", None)
    # chat_requests has only the URL row.
    req_count = store._conn.execute(
        "SELECT COUNT(*) FROM chat_requests"
    ).fetchone()[0]
    assert req_count == 1


@pytest.mark.asyncio
async def test_chat_sender_called_with_got_it_reply_on_accepted_url(tmp_path) -> None:
    """Accepted URL enqueue triggers an IRC `@user got it — repo queued.`
    reply via the injected chat_sender. Sub-second written ack independent
    of the spoken ack."""
    sent: list[str] = []

    async def fake_sender(text: str) -> bool:
        sent.append(text)
        return True

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_FakeAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=fake_sender,
    )
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    assert sent == ["@alice got it — foo/bar queued."]


@pytest.mark.asyncio
async def test_cooldown_drop_tells_chatter_to_wait(tmp_path) -> None:
    """Item 5 (2026-06-01): when the per-user cooldown drops a submission, the
    chatter is told to wait (so it doesn't vanish silently). The first drop is
    accepted; the second (same user, within cooldown) is NOT enqueued but DOES
    get a 'give it a sec' written reply."""
    sent: list[str] = []

    async def fake_sender(text: str) -> bool:
        sent.append(text)
        return True

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_FakeAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=fake_sender,
    )
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    await ing.handle_message(_msg("https://github.com/baz/qux", user="alice", msg_id="m2"))

    assert store.pending_count() == 1  # only the first enqueued
    assert sent[0] == "@alice got it — foo/bar queued."
    # The cooldown drop is acknowledged, not silent.
    assert any("give it a sec" in s and "@alice" in s for s in sent[1:]), sent


@pytest.mark.asyncio
async def test_repo_dedupe_drop_stays_silent(tmp_path) -> None:
    """Only the per-user COOLDOWN drop talks back. A repo-already-roasted drop
    (different user, same repo) must NOT invite a resend — stays quiet."""
    sent: list[str] = []

    async def fake_sender(text: str) -> bool:
        sent.append(text)
        return True

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_FakeAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=fake_sender,
    )
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    await ing.handle_message(_msg("https://github.com/foo/bar", user="bob", msg_id="m2"))

    assert store.pending_count() == 1
    assert not any("give it a sec" in s for s in sent), sent


@pytest.mark.asyncio
async def test_chat_sender_uses_bad_url_template_when_apology_path(tmp_path) -> None:
    """Bad URL → apology template instead of the queued template."""
    sent: list[str] = []

    class _BadUrlAck:
        async def make_ack(self, *, twitch_user, github_url, github_repo):
            return AckResult(text="apology", source="template_bad_url")

    async def fake_sender(text: str) -> bool:
        sent.append(text)
        return True

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_BadUrlAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=fake_sender,
    )
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    assert sent == ["@alice that link doesn't load — try a public repo."]


@pytest.mark.asyncio
async def test_chat_sender_not_called_for_non_url_messages(tmp_path) -> None:
    sent: list[str] = []

    async def fake_sender(text: str) -> bool:
        sent.append(text)
        return True

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_FakeAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=fake_sender,
    )
    await ing.handle_message(_msg("just vibes", user="bob", msg_id="m1"))
    assert sent == []


@pytest.mark.asyncio
async def test_chat_sender_failure_does_not_crash_ingest(tmp_path) -> None:
    """If the IRC send raises (transport blip), the ingest path still
    completes and the row stays enqueued."""
    async def raising_sender(text: str) -> bool:
        raise RuntimeError("simulated IRC failure")

    store = QueueStore(tmp_path / "q.sqlite")
    store.open()
    ing = Ingester(
        store=store, ack_writer=_FakeAck(),  # type: ignore[arg-type]
        dedup=DedupState(cfg=DedupConfig(per_user_cooldown_sec=60, repo_dedupe_window_sec=300)),
        queue_cap=20, blocklist=frozenset(),
        chat_sender=raising_sender,
    )
    await ing.handle_message(_msg("https://github.com/foo/bar", user="alice", msg_id="m1"))
    # Row still enqueued despite the send failure.
    assert store.pending_count() == 1
