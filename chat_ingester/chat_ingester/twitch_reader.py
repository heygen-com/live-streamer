"""Twitch chat reader — secure IRC over TLS.

Why raw IRC and not twitchio:
twitchio went through a major rewrite to 3.x (current April 2026). The
3.x API is EventSub-based and, for *reading* chat, requires registering
a Twitch application (client_id + client_secret), a bot user token, the
broadcaster granting `channel:bot`, a persistent token database, and an
EventSub websocket subscription manager. That's a lot of moving parts
for "harvest GitHub URLs from chat."

Twitch IRC is still fully supported in 2026 (only the NON-secure
websocket endpoint was decommissioned, Aug 2025). Secure IRC at
`irc.chat.twitch.tv:6697` (TLS) needs only:
  - a User Access Token with the `chat:read` scope (format: `oauth:...`)
  - the bot's Twitch username (nick)
  - the channel to join

So v1 uses raw IRC over a TLS TCP socket via asyncio — zero extra
dependencies. The transport is isolated behind `TwitchIRCReader`; the
message-parsing is a pure function (`parse_irc_message`) that's fully
unit-testable without a network. If we ever need EventSub (e.g., for
features IRC can't do, or if Twitch finally sunsets IRC), only this
file changes — the ingester core (url_filter, dedup, ack_writer,
queue_store) is transport-agnostic.

Twitch IRC reference: https://dev.twitch.tv/docs/chat/irc/
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass
from typing import Awaitable, Callable


logger = logging.getLogger(__name__)


TWITCH_IRC_HOST = "irc.chat.twitch.tv"
TWITCH_IRC_TLS_PORT = 6697


@dataclass(frozen=True)
class ChatMessage:
    """A parsed chat message. `msg_id` is the IRCv3 `id` tag — globally
    unique per message, used for cross-restart dedupe at the SQLite
    layer."""
    user: str       # login name (lowercase), e.g. "alice"
    msg_id: str     # IRCv3 id tag, e.g. "abc-123-def"
    text: str       # the message body
    display_name: str = ""  # the user's display name if present


@dataclass(frozen=True)
class ReconnectConfig:
    # Exponential backoff: base * 2^attempt, capped. Twitch IRC drops
    # idle/over-quota connections; the reader must always come back.
    base_delay_sec: float = 1.0
    max_delay_sec: float = 60.0
    # Twitch sends PING ~every 5 min; if we miss 2 we assume a dead
    # socket and force a reconnect. Read timeout slightly above that.
    read_timeout_sec: float = 360.0


def parse_irc_message(line: str) -> ChatMessage | None:
    """Parse a single raw IRC line into a ChatMessage, or None.

    Returns None for anything that isn't a user PRIVMSG (PINGs, JOINs,
    NOTICEs, server numerics, capability acks, etc.). The caller handles
    PING separately before calling this.

    Handles IRCv3 tags (we request `twitch.tv/tags` so each PRIVMSG is
    prefixed with `@id=...;display-name=...;...`). Without tags we'd
    have no stable message id for dedupe.

    Example PRIVMSG line (tags truncated):
      @badges=;color=;display-name=Alice;id=abc-123;user-id=42;... \
        :alice!alice@alice.tmi.twitch.tv PRIVMSG #chan :check github.com/foo/bar
    """
    if not line:
        return None
    line = line.rstrip("\r\n")

    tags: dict[str, str] = {}
    rest = line
    # 1. Parse IRCv3 tags if present (line starts with '@').
    if rest.startswith("@"):
        tag_blob, _, rest = rest.partition(" ")
        for pair in tag_blob[1:].split(";"):
            if "=" in pair:
                key, _, value = pair.partition("=")
                tags[key] = value

    # 2. The prefix (source) starts with ':'. For PRIVMSG it's
    #    ":nick!user@host". Extract nick.
    nick = ""
    if rest.startswith(":"):
        prefix, _, rest = rest.partition(" ")
        # prefix == ":alice!alice@alice.tmi.twitch.tv"
        source = prefix[1:]
        nick = source.split("!", 1)[0]

    # 3. The command must be PRIVMSG. Split off command + params.
    #    rest == "PRIVMSG #chan :the message text"
    if not rest.startswith("PRIVMSG"):
        return None
    # After "PRIVMSG", params are "#chan :message text".
    try:
        _command, params = rest.split(" ", 1)
    except ValueError:
        return None
    # The trailing param (the message) is after " :".
    _channel, _, text = params.partition(" :")
    text = text.strip()
    if not text:
        return None

    msg_id = tags.get("id", "").strip()
    display_name = tags.get("display-name", "").strip()
    # `nick` from the source prefix is the login (lowercase). Prefer it
    # for the user key; fall back to display-name if the prefix was
    # missing (shouldn't happen for PRIVMSG, but be defensive).
    user = nick or display_name.lower()
    if not user:
        return None
    # If Twitch didn't send an id tag (capability not granted), we
    # can't dedupe across restarts — but we can still process the
    # message. Synthesize a best-effort id so downstream code always
    # has a non-empty msg_id. The SQLite UNIQUE constraint then dedupes
    # within a session at least.
    if not msg_id:
        msg_id = f"noid-{user}-{hash(text) & 0xFFFFFFFF:x}"
    return ChatMessage(
        user=user,
        msg_id=msg_id,
        text=text,
        display_name=display_name,
    )


class TwitchIRCReader:
    """Long-lived Twitch IRC reader with auto-reconnect.

    Usage:
        async def on_msg(msg: ChatMessage) -> None:
            ...
        reader = TwitchIRCReader(
            token="oauth:xxxx", nick="mybot", channel="streamername",
            on_message=on_msg,
        )
        await reader.run()   # runs forever; cancel the task to stop

    The reader NEVER exits on transient failures — it reconnects with
    exponential backoff. Only an explicit cancel (or a fatal auth
    rejection) stops it.
    """

    def __init__(
        self,
        *,
        token: str,
        nick: str,
        channel: str,
        on_message: Callable[[ChatMessage], Awaitable[None]],
        config: ReconnectConfig | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ):
        # Token must be in "oauth:xxxx" form for the IRC PASS command.
        self._token = token if token.startswith("oauth:") else f"oauth:{token}"
        self._nick = nick.lower().strip()
        self._channel = channel.lower().lstrip("#").strip()
        self._on_message = on_message
        self._cfg = config or ReconnectConfig()
        self._ssl = ssl_context or ssl.create_default_context()
        self._stop = asyncio.Event()
        # 2026-05-29: writer handle stashed during the active IRC session so
        # `send_message` can post PRIVMSGs from outside `_connect_and_read`.
        # Cleared when the connection drops; reconnect re-populates. A
        # `send_message` call between connections logs and drops — never
        # crashes the caller. Requires the OAuth token to carry chat:edit
        # scope (chat:read alone won't permit PRIVMSG).
        self._writer: asyncio.StreamWriter | None = None
        self._writer_lock = asyncio.Lock()

    def stop(self) -> None:
        self._stop.set()

    async def send_message(self, text: str) -> bool:
        """Send a PRIVMSG to the joined channel. Returns True on success.

        Best-effort: returns False when not currently connected (caller can
        choose to log + skip). Never raises — a transport-layer failure is
        caught and logged.
        """
        if self._writer is None or self._writer.is_closing():
            logger.debug("twitch_reader.send_no_writer")
            return False
        # Twitch IRC accepts ~500 chars per PRIVMSG line; truncate aggressively
        # so a runaway template can't blow the wire frame.
        body = (text or "").replace("\r", " ").replace("\n", " ").strip()
        if not body:
            return False
        if len(body) > 400:
            body = body[:400]
        line = f"PRIVMSG #{self._channel} :{body}\r\n".encode("utf-8")
        async with self._writer_lock:
            try:
                self._writer.write(line)
                await self._writer.drain()
                logger.info("twitch_reader.sent channel=#%s chars=%d", self._channel, len(body))
                return True
            except Exception as e:  # noqa: BLE001 — write failures must not crash callers
                logger.warning(
                    "twitch_reader.send_failed error=%s", str(e)[:160],
                )
                return False

    async def run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._connect_and_read()
                # Clean disconnect (server closed). Reset backoff.
                attempt = 0
            except _AuthError as e:
                # Bad token / banned — retrying won't help. Log loudly
                # and stop; the operator must fix credentials.
                logger.error("twitch_reader.auth_failed error=%s", str(e)[:200])
                return
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001 - reader must always recover
                logger.warning(
                    "twitch_reader.connection_error attempt=%d error=%s",
                    attempt, str(e)[:200],
                )
            if self._stop.is_set():
                return
            delay = min(
                self._cfg.base_delay_sec * (2 ** attempt),
                self._cfg.max_delay_sec,
            )
            attempt += 1
            logger.info("twitch_reader.reconnect_in_sec delay=%.1f", delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return  # stop was set during backoff
            except asyncio.TimeoutError:
                continue

    async def _connect_and_read(self) -> None:
        logger.info(
            "twitch_reader.connecting host=%s port=%d channel=#%s nick=%s",
            TWITCH_IRC_HOST, TWITCH_IRC_TLS_PORT, self._channel, self._nick,
        )
        reader, writer = await asyncio.open_connection(
            TWITCH_IRC_HOST, TWITCH_IRC_TLS_PORT, ssl=self._ssl,
        )
        # Make the writer available to `send_message` for the duration of
        # this connection. Cleared in the finally so a post-disconnect
        # send returns False instead of writing to a closed socket.
        self._writer = writer
        try:
            # IRCv3 capabilities: tags gives us the message id +
            # display-name; commands gives us RECONNECT/NOTICE handling.
            writer.write(b"CAP REQ :twitch.tv/tags twitch.tv/commands\r\n")
            writer.write(f"PASS {self._token}\r\n".encode("utf-8"))
            writer.write(f"NICK {self._nick}\r\n".encode("utf-8"))
            writer.write(f"JOIN #{self._channel}\r\n".encode("utf-8"))
            await writer.drain()
            logger.info("twitch_reader.joined channel=#%s", self._channel)

            while not self._stop.is_set():
                try:
                    raw = await asyncio.wait_for(
                        reader.readline(), timeout=self._cfg.read_timeout_sec,
                    )
                except asyncio.TimeoutError:
                    # No data for read_timeout_sec — Twitch should have
                    # PINGed. Treat as a dead socket; reconnect.
                    logger.warning("twitch_reader.read_timeout — reconnecting")
                    return
                if not raw:
                    # EOF — server closed the connection.
                    logger.info("twitch_reader.server_closed")
                    return
                line = raw.decode("utf-8", errors="replace")
                await self._handle_line(line, writer)
        finally:
            self._writer = None
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001 - close errors are not actionable
                pass

    async def _handle_line(self, line: str, writer: asyncio.StreamWriter) -> None:
        stripped = line.rstrip("\r\n")
        # 1. Keepalive: Twitch PINGs; we must PONG with the same token
        #    or the connection drops.
        if stripped.startswith("PING"):
            payload = stripped[len("PING"):].strip()
            writer.write(f"PONG {payload}\r\n".encode("utf-8"))
            await writer.drain()
            return
        # 2. Auth rejection: "Login authentication failed" arrives as a
        #    NOTICE. Detect it so run() can stop instead of looping.
        if "Login authentication failed" in stripped or "Improperly formatted auth" in stripped:
            raise _AuthError(stripped)
        # 3. Twitch RECONNECT command: server asks us to reconnect.
        if stripped.startswith("RECONNECT") or " RECONNECT" in stripped:
            logger.info("twitch_reader.server_requested_reconnect")
            raise _ReconnectRequested()
        # 4. A real chat message?
        msg = parse_irc_message(stripped)
        if msg is None:
            return
        try:
            await self._on_message(msg)
        except Exception as e:  # noqa: BLE001 - one bad message must not kill the reader
            logger.warning(
                "twitch_reader.on_message_failed user=%s error=%s",
                msg.user, str(e)[:160],
            )


class _AuthError(Exception):
    """Raised on a fatal authentication failure — do not retry."""


class _ReconnectRequested(Exception):
    """Twitch asked us to reconnect (server maintenance). Retry."""
