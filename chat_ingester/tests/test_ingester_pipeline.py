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
