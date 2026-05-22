"""Redis-backed text-delta buffer for streaming avatar sessions.

Clients of `type=text_stream` sessions POST deltas to
`/v3/avatar-realtime/{stream_id}/text`. Each delta is appended to a per-session
Redis stream that the Temporal emitter activity tails via `XREAD BLOCK`.
A separate flag marks the input as closed so late POSTs after `final: true`
can be rejected, and an INCRBY counter exposes total buffered bytes for the
ingest response.

Keys all share a `{stream_id}` hash tag so they route to the same Redis
cluster slot — this keeps multi-key reasoning simple and makes future
pipelining safe if we ever need it.
"""

import logging
from typing import Optional

from core.cache.base import get_redis_cache

logger = logging.getLogger(__name__)

# Cap the stream so a runaway producer can't OOM Redis. Trimmed approximately
# (`~`) to let Redis pick efficient trim points; the bound is generous enough
# that the emitter consumer will outpace producers under normal use.
_STREAM_MAXLEN = 10_000

# Idle TTL: refreshed on every append. Abandoned sessions self-clean.
_STREAM_TTL_SEC = 30 * 60

# XADD field names. Kept short to minimize per-entry bytes.
_DELTA_FIELD = b"delta"
_FINAL_FIELD = b"final"


def stream_key(stream_id: str) -> str:
    """Redis key for the text-delta stream. Public — the emitter consumes from this."""
    return f"avatar_stream:{{{stream_id}}}:text"


def _key_closed(stream_id: str) -> str:
    return f"avatar_stream:{{{stream_id}}}:closed"


def _key_bytes(stream_id: str) -> str:
    return f"avatar_stream:{{{stream_id}}}:bytes"


def _key_owner_space(stream_id: str) -> str:
    return f"avatar_stream:{{{stream_id}}}:owner_space"


def register_session(stream_id: str, space_id: str) -> None:
    """Record ownership at session-create time so the ingest endpoint can verify
    caller identity without hitting workflow-service / DB on every delta."""
    client = get_redis_cache()
    client.set(_key_owner_space(stream_id), space_id.encode(), ex=_STREAM_TTL_SEC)


def get_owner_space(stream_id: str) -> Optional[str]:
    """Return the space_id that created this stream, or None if unknown/expired."""
    raw = get_redis_cache().get(_key_owner_space(stream_id))
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)


def is_closed(stream_id: str) -> bool:
    """True if a final delta has been received — further appends should be rejected."""
    return bool(get_redis_cache().exists(_key_closed(stream_id)))


def append_delta(stream_id: str, delta: str, final: bool) -> int:
    """Append one delta to the stream. Returns cumulative buffered bytes.

    Caller is responsible for checking `is_closed` first; this function does
    not enforce it (so a race between two concurrent appends can't deadlock
    on a check-then-act in this layer).
    """
    client = get_redis_cache()
    text_key = stream_key(stream_id)
    bytes_key = _key_bytes(stream_id)
    delta_bytes = delta.encode("utf-8")

    client.xadd(
        text_key,
        {
            _DELTA_FIELD: delta_bytes,
            _FINAL_FIELD: b"1" if final else b"0",
        },
        maxlen=_STREAM_MAXLEN,
        approximate=True,
    )
    cumulative = client.incrby(bytes_key, len(delta_bytes))
    client.expire(text_key, _STREAM_TTL_SEC)
    client.expire(bytes_key, _STREAM_TTL_SEC)
    if final:
        client.set(_key_closed(stream_id), b"1", ex=_STREAM_TTL_SEC)
    return int(cumulative)  # ty:ignore[invalid-argument-type]
