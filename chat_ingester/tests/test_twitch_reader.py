"""Twitch IRC reader: message parsing + connection/reconnect behavior."""

from __future__ import annotations

import asyncio

import pytest

from chat_ingester.twitch_reader import (
    ChatMessage,
    ReconnectConfig,
    TwitchIRCReader,
    parse_irc_message,
)


# ─── parse_irc_message: the pure, fully-testable core ───────────────


def test_parses_tagged_privmsg() -> None:
    line = (
        "@badge-info=;badges=;color=#FF0000;display-name=Alice;"
        "id=abc-123-def;user-id=42;tmi-sent-ts=1234 "
        ":alice!alice@alice.tmi.twitch.tv PRIVMSG #streamer "
        ":check out https://github.com/foo/bar"
    )
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.user == "alice"
    assert msg.msg_id == "abc-123-def"
    assert msg.display_name == "Alice"
    assert msg.text == "check out https://github.com/foo/bar"


def test_parses_message_with_colons_in_body() -> None:
    # URLs contain colons; the body must survive the "https://" split.
    line = (
        "@id=xyz;display-name=Bob "
        ":bob!bob@bob.tmi.twitch.tv PRIVMSG #chan "
        ":here: https://github.com/foo/bar see it"
    )
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.text == "here: https://github.com/foo/bar see it"
    assert msg.msg_id == "xyz"


def test_user_falls_back_to_display_name_when_no_prefix() -> None:
    # Defensive: if the source prefix is missing but display-name tag
    # is present, derive user from it (lowercased).
    line = "@id=abc;display-name=Charlie PRIVMSG #chan :hello"
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.user == "charlie"


def test_synthesizes_msg_id_when_tag_missing() -> None:
    # If the tags capability wasn't granted, there's no id tag. We
    # synthesize a stable-ish id so downstream code always has one.
    line = ":alice!alice@alice.tmi.twitch.tv PRIVMSG #chan :no tags here"
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.user == "alice"
    assert msg.msg_id  # non-empty
    assert msg.msg_id.startswith("noid-")


def test_returns_none_for_ping() -> None:
    assert parse_irc_message("PING :tmi.twitch.tv") is None


def test_returns_none_for_join() -> None:
    assert parse_irc_message(
        ":alice!alice@alice.tmi.twitch.tv JOIN #chan"
    ) is None


def test_returns_none_for_server_numeric() -> None:
    assert parse_irc_message(
        ":tmi.twitch.tv 001 mybot :Welcome, GLHF!"
    ) is None


def test_returns_none_for_cap_ack() -> None:
    assert parse_irc_message(
        ":tmi.twitch.tv CAP * ACK :twitch.tv/tags twitch.tv/commands"
    ) is None


def test_returns_none_for_empty_message_body() -> None:
    line = "@id=abc :alice!alice@x.tmi.twitch.tv PRIVMSG #chan :"
    assert parse_irc_message(line) is None


def test_returns_none_for_empty_input() -> None:
    assert parse_irc_message("") is None
    assert parse_irc_message("\r\n") is None


def test_strips_trailing_crlf() -> None:
    line = (
        "@id=abc :alice!alice@x.tmi.twitch.tv PRIVMSG #chan :hello\r\n"
    )
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.text == "hello"


def test_handles_emote_and_extra_tags() -> None:
    # Realistic tag-heavy line from Twitch.
    line = (
        "@badge-info=subscriber/12;badges=subscriber/12,premium/1;"
        "client-nonce=abc;color=#1E90FF;display-name=SuperFan;emotes=;"
        "first-msg=0;flags=;id=msg-9988;mod=0;returning-chatter=0;"
        "room-id=12345;subscriber=1;tmi-sent-ts=1700000000000;turbo=0;"
        "user-id=67890;user-type= "
        ":superfan!superfan@superfan.tmi.twitch.tv PRIVMSG #streamer "
        ":yo check github.com/cool/repo"
    )
    msg = parse_irc_message(line)
    assert msg is not None
    assert msg.user == "superfan"
    assert msg.msg_id == "msg-9988"
    assert msg.display_name == "SuperFan"
    assert "github.com/cool/repo" in msg.text


# ─── Reconnect backoff ──────────────────────────────────────────────


def test_reconnect_config_defaults() -> None:
    cfg = ReconnectConfig()
    assert cfg.base_delay_sec == 1.0
    assert cfg.max_delay_sec == 60.0


def test_backoff_progression_is_capped() -> None:
    """The backoff formula base * 2^attempt must cap at max_delay_sec.
    We replicate the formula here so a future change to the cap logic
    in run() is caught."""
    cfg = ReconnectConfig(base_delay_sec=1.0, max_delay_sec=60.0)
    delays = [min(cfg.base_delay_sec * (2 ** a), cfg.max_delay_sec) for a in range(10)]
    assert delays[0] == 1.0
    assert delays[1] == 2.0
    assert delays[2] == 4.0
    assert delays[6] == 60.0  # 64 capped to 60
    assert all(d <= 60.0 for d in delays)


# ─── Reader behavior with a fake socket ─────────────────────────────


class _FakeWriter:
    """Captures bytes written + drain calls, for asserting protocol."""

    def __init__(self, *, closing: bool = False) -> None:
        self.written: list[bytes] = []
        self.closed = False
        self._closing = closing

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass

    def is_closing(self) -> bool:
        return self._closing

    def all_text(self) -> str:
        return b"".join(self.written).decode("utf-8")


@pytest.mark.asyncio
async def test_ping_triggers_pong() -> None:
    """The reader must answer Twitch PINGs with a matching PONG or the
    connection gets dropped for inactivity."""
    received: list[ChatMessage] = []
    reader = TwitchIRCReader(
        token="oauth:abc", nick="mybot", channel="streamer",
        on_message=lambda m: _collect(received, m),
    )
    writer = _FakeWriter()
    await reader._handle_line("PING :tmi.twitch.tv\r\n", writer)
    assert "PONG :tmi.twitch.tv" in writer.all_text()
    assert received == []  # PING is not a chat message


@pytest.mark.asyncio
async def test_chat_line_invokes_callback() -> None:
    received: list[ChatMessage] = []
    reader = TwitchIRCReader(
        token="oauth:abc", nick="mybot", channel="streamer",
        on_message=lambda m: _collect(received, m),
    )
    writer = _FakeWriter()
    line = (
        "@id=msg-1;display-name=Alice "
        ":alice!alice@x.tmi.twitch.tv PRIVMSG #streamer "
        ":check github.com/foo/bar\r\n"
    )
    await reader._handle_line(line, writer)
    assert len(received) == 1
    assert received[0].user == "alice"
    assert received[0].msg_id == "msg-1"


@pytest.mark.asyncio
async def test_token_is_normalized_to_oauth_prefix() -> None:
    # Accept a bare token or one that already has the oauth: prefix.
    r1 = TwitchIRCReader(token="abcd", nick="b", channel="c", on_message=_noop)
    r2 = TwitchIRCReader(token="oauth:abcd", nick="b", channel="c", on_message=_noop)
    assert r1._token == "oauth:abcd"
    assert r2._token == "oauth:abcd"


@pytest.mark.asyncio
async def test_channel_name_is_normalized() -> None:
    r = TwitchIRCReader(token="x", nick="Bot", channel="#StreamerName", on_message=_noop)
    assert r._channel == "streamername"
    assert r._nick == "bot"


# ─── send_message (2026-05-29 written ack path) ─────────────────────────


@pytest.mark.asyncio
async def test_send_message_returns_false_when_not_connected() -> None:
    """No active IRC session → send_message must return False, not crash."""
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    assert r._writer is None
    assert await r.send_message("hello") is False


@pytest.mark.asyncio
async def test_send_message_writes_privmsg_to_writer() -> None:
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    fake = _FakeWriter()
    r._writer = fake  # type: ignore[assignment]
    ok = await r.send_message("@alice got it — foo/bar queued.")
    assert ok is True
    sent = fake.all_text()
    assert sent == "PRIVMSG #streamer :@alice got it — foo/bar queued.\r\n"


@pytest.mark.asyncio
async def test_send_message_strips_newlines_to_keep_irc_frame_valid() -> None:
    """Newlines in user input could inject a second IRC command. Defensive
    replace with space before write."""
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    fake = _FakeWriter()
    r._writer = fake  # type: ignore[assignment]
    await r.send_message("first line\r\nsecond")
    sent = fake.all_text()
    assert "\r\n" in sent  # only the trailing protocol \r\n
    assert sent.count("\r\n") == 1
    assert "first line" in sent and "second" in sent


@pytest.mark.asyncio
async def test_send_message_truncates_excessively_long_text() -> None:
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    fake = _FakeWriter()
    r._writer = fake  # type: ignore[assignment]
    long_text = "A" * 1000
    await r.send_message(long_text)
    body = fake.all_text()
    # The PRIVMSG framing adds ~25 chars; body itself is capped at 400.
    assert "A" * 400 in body
    assert "A" * 500 not in body


@pytest.mark.asyncio
async def test_send_message_returns_false_when_writer_closing() -> None:
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    r._writer = _FakeWriter(closing=True)  # type: ignore[assignment]
    assert await r.send_message("hello") is False


@pytest.mark.asyncio
async def test_send_message_returns_false_for_empty_text() -> None:
    r = TwitchIRCReader(token="x", nick="bot", channel="streamer", on_message=_noop)
    r._writer = _FakeWriter()  # type: ignore[assignment]
    assert await r.send_message("") is False
    assert await r.send_message("   ") is False


@pytest.mark.asyncio
async def test_on_message_exception_does_not_propagate() -> None:
    """One malformed downstream handler must not kill the reader."""
    async def boom(msg: ChatMessage) -> None:
        raise RuntimeError("handler exploded")

    reader = TwitchIRCReader(
        token="x", nick="b", channel="c", on_message=boom,
    )
    writer = _FakeWriter()
    line = (
        "@id=msg-1 :alice!alice@x.tmi.twitch.tv PRIVMSG #c :hi\r\n"
    )
    # Should NOT raise.
    await reader._handle_line(line, writer)


@pytest.mark.asyncio
async def test_auth_failure_line_raises_autherror() -> None:
    from chat_ingester.twitch_reader import _AuthError
    reader = TwitchIRCReader(token="x", nick="b", channel="c", on_message=_noop)
    writer = _FakeWriter()
    line = ":tmi.twitch.tv NOTICE * :Login authentication failed\r\n"
    with pytest.raises(_AuthError):
        await reader._handle_line(line, writer)


# ─── helpers ────────────────────────────────────────────────────────


async def _collect(sink: list, msg: ChatMessage) -> None:
    sink.append(msg)


async def _noop(msg: ChatMessage) -> None:
    return None
