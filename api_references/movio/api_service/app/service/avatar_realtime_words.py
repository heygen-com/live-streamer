"""SSE streaming of word timestamps for avatar realtime sessions.

The emitter activity publishes per-word entries to a Redis stream
(`avatar_stream:{stream_id}:words`) and, at finalize, snapshots the full
list to `words.json` in the S3 chunk prefix. This module reads from
whichever is available and produces SSE-formatted event strings for the
controller to hand back via a streaming Flask response.

Live sessions tail Redis. Completed sessions past Redis TTL fall back
to the S3 snapshot so the endpoint still works for replay.
"""

import json
import logging
import time
from http import HTTPStatus
from typing import Generator, List, Optional, Tuple

from core.common.common import APIStatusCode
from heygen.temporal.model.avatar_realtime import TTS_STREAM_S3_BUCKET, word_stream_key
from movio.api_service.app.api_types.avatar_realtime_v3_dto import WordBatch, WordEvent, WordsEndEvent
from movio.common.exceptions import MovioException

logger = logging.getLogger(__name__)

# Batching budget. Words accumulate until they span this much audio time,
# then we flush an SSE event. Keeps the wire chatter to roughly one event
# per second of speech for a 30s session: ~30 events.
_BATCH_WINDOW_SEC = 1.0

# Hard cap on words per batch so a fast speaker doesn't produce one giant
# event. ElevenLabs at ~5 words/sec means a 1s window naturally caps
# around 5; this is the safety net.
_BATCH_MAX_WORDS = 10

# How long to block on XREAD between reads. Short enough that the
# keep-alive loop fires roughly on time.
_XREAD_BLOCK_MS = 500

# Keep-alive interval. Comment frames (`:\n\n`) every ~15s keep proxies
# from killing the SSE connection during quiet stretches.
_KEEPALIVE_INTERVAL_SEC = 15.0

# Hard cap on the SSE stream's lifetime. Defends against clients that
# connect and never disconnect — without this they'd hold a worker forever.
# Workflows are themselves capped by `max_session_time` (1h default), so
# 65min is a comfortable upper bound.
_MAX_STREAM_DURATION_SEC = 65 * 60


def iter_word_events(stream_id: str, space_id: str) -> Generator[str, None, None]:
    """Yield SSE frames for the word stream of `stream_id`, scoped to `space_id`.

    Yields strings that the caller writes directly to the response body —
    each ends with the SSE event terminator. Verifies space ownership up
    front before tailing Redis or reading S3.
    """
    from heygen.core.common.clients.workflow_service import WorkflowService
    from heygen.services.workflow_service.schemas.common import ExecutionStatus

    workflow_service = WorkflowService()
    workflow = workflow_service.get_workflow(stream_id)
    if workflow is None or workflow.space_id != space_id:
        # 404, not 403 — don't leak existence to non-owners. We raise here
        # rather than yield because Flask will render the exception via the
        # standard error handler before any bytes have been sent.
        raise MovioException(
            api_status=APIStatusCode.RESOURCE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg=f"Streaming session not found: {stream_id}",
        )

    if workflow.execution_status == ExecutionStatus.COMPLETED:
        # Terminal workflow — prefer the durable S3 snapshot since the Redis
        # stream may already be empty/expired. Fall back to Redis if S3 has
        # no snapshot yet (e.g. finalize hasn't written it).
        end_reason = _read_end_reason_from_output(workflow.output) or "completed"
        snapshot = _read_s3_words(_tts_stream_prefix_for(stream_id))
        if snapshot is not None:
            yield from _emit_batched(_iter_snapshot(snapshot))
            yield _format_end(end_reason)
            return
        # Fall through to Redis-tailing path; we'll terminate on workflow
        # status check inside the loop.

    if workflow.execution_status in (ExecutionStatus.FAILED, ExecutionStatus.CANCELLED):
        yield _format_end("error")
        return

    yield from _tail_redis_stream(stream_id, workflow_service)


def _tail_redis_stream(stream_id: str, workflow_service) -> Generator[str, None, None]:  # type: ignore[no-untyped-def]
    """XREAD-loop the live word stream until the workflow finishes.

    Cursor starts at "0" so late subscribers get the full session history.
    Buffers words until the per-batch window/size threshold is hit, then
    emits one SSE batch frame. Sends keep-alive comments during quiet
    stretches so proxies don't drop the connection.
    """
    from core.cache.base import get_redis_cache
    from heygen.services.workflow_service.schemas.common import ExecutionStatus

    redis_client = get_redis_cache()
    key = word_stream_key(stream_id)

    last_id: bytes | str = "0"
    buffer: List[WordEvent] = []
    last_keepalive = time.monotonic()
    started_at = time.monotonic()
    end_reason = "completed"

    while True:
        if time.monotonic() - started_at > _MAX_STREAM_DURATION_SEC:
            logger.info("avatar_words SSE: max duration exceeded for %s; closing", stream_id)
            end_reason = "completed"
            break

        try:
            entries = redis_client.xread({key: last_id}, block=_XREAD_BLOCK_MS)
        except Exception:
            logger.exception("XREAD failed for word stream %s", stream_id)
            end_reason = "error"
            break

        got_new = False
        for entry_id, fields in _iter_xread_entries(entries):
            last_id = entry_id
            got_new = True
            try:
                event = WordEvent(
                    word=_decode(fields.get(b"word", b"")),
                    start=float(_decode(fields.get(b"start", b"0"))),
                    end=float(_decode(fields.get(b"end", b"0"))),
                )
            except (ValueError, TypeError):
                # A malformed entry shouldn't kill the whole stream. Skip
                # and keep going.
                logger.warning("Skipping malformed word entry %s on %s", entry_id, key)
                continue
            buffer.append(event)
            if _should_flush(buffer):
                yield _format_batch(buffer)
                buffer = []
                last_keepalive = time.monotonic()

        if not got_new:
            # No new entries this tick — check whether the workflow has
            # ended. If yes, we drain any buffered words, then emit end.
            workflow = workflow_service.get_workflow(stream_id)
            if workflow is None:
                end_reason = "error"
                break
            if workflow.execution_status in (ExecutionStatus.FAILED, ExecutionStatus.CANCELLED):
                end_reason = "error"
                break
            if workflow.execution_status == ExecutionStatus.COMPLETED:
                end_reason = _read_end_reason_from_output(workflow.output) or "completed"
                break

            # Keep-alive if it's been a while since the last byte.
            if time.monotonic() - last_keepalive >= _KEEPALIVE_INTERVAL_SEC:
                yield ": keepalive\n\n"
                last_keepalive = time.monotonic()

    if buffer:
        yield _format_batch(buffer)
    yield _format_end(end_reason)


def _iter_snapshot(snapshot: List[dict]) -> Generator[WordEvent, None, None]:
    for w in snapshot:
        try:
            yield WordEvent(word=str(w["word"]), start=float(w["start"]), end=float(w["end"]))
        except (KeyError, ValueError, TypeError):
            continue


def _emit_batched(events: Generator[WordEvent, None, None]) -> Generator[str, None, None]:
    """Batch a finite stream of WordEvents (e.g. from S3 snapshot) into SSE frames."""
    buffer: List[WordEvent] = []
    for event in events:
        buffer.append(event)
        if _should_flush(buffer):
            yield _format_batch(buffer)
            buffer = []
    if buffer:
        yield _format_batch(buffer)


def _should_flush(buffer: List[WordEvent]) -> bool:
    if len(buffer) >= _BATCH_MAX_WORDS:
        return True
    if not buffer:
        return False
    span_sec = buffer[-1].end - buffer[0].start
    return span_sec >= _BATCH_WINDOW_SEC


def _format_batch(buffer: List[WordEvent]) -> str:
    payload = WordBatch(words=buffer).model_dump()
    return f"data: {json.dumps(payload)}\n\n"


def _format_end(reason: str) -> str:
    # Validate via the DTO so callers can't sneak in an unknown reason.
    payload = WordsEndEvent(reason=reason).model_dump()  # type: ignore[arg-type]  # ty:ignore[invalid-argument-type]
    return f"event: end\ndata: {json.dumps(payload)}\n\n"


def _iter_xread_entries(entries: object) -> Generator[Tuple[bytes, dict], None, None]:
    """Normalize redis-py's XREAD shape — `[(stream, [(id, fields), ...])]`."""
    if not entries:
        return
    try:
        for _stream_name, stream_entries in entries:  # type: ignore[union-attr]  # ty:ignore[not-iterable]
            for entry_id, fields in stream_entries:
                yield entry_id, fields
    except (TypeError, ValueError):
        return


def _decode(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value) if value is not None else ""


def _read_s3_words(s3_prefix: str) -> Optional[List[dict]]:
    """Fetch the `words.json` snapshot for a completed session, or None if
    it isn't there yet (e.g. finalize crashed before writing it)."""
    import boto3

    # tts_stream_location format from the workflow: `s3://bucket/prefix`.
    # By the time we hit S3 here we already have just the `prefix` —
    # S3ChunkWriter strips `s3://`. But emitter output stores prefix as
    # "bucket/prefix" too. Be lenient and accept either form.
    if not s3_prefix:
        return None
    raw = s3_prefix
    if raw.startswith("s3://"):
        raw = raw[len("s3://") :]
    if "/" not in raw:
        return None
    bucket, prefix = raw.split("/", 1)
    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket=bucket, Key=f"{prefix}/words.json")
        body = obj["Body"].read()
        data = json.loads(body)
    except Exception:
        return None
    words = data.get("words")
    if not isinstance(words, list):
        return None
    return words


def _read_end_reason_from_output(output: object) -> Optional[str]:
    if output is None:
        return None
    dump = getattr(output, "model_dump", None)
    if not callable(dump):
        return None
    try:
        data = dump()
    except Exception:
        return None
    reason = data.get("end_reason") if isinstance(data, dict) else None
    return reason if isinstance(reason, str) else None


def _tts_stream_prefix_for(stream_id: str) -> str:
    """Reconstruct the S3 prefix where the emitter wrote chunks for this
    session. Mirrors `tts_stream_location` in
    `heygen/temporal/workflow/product/avatar_realtime_workflow.py:193`."""
    return f"s3://{TTS_STREAM_S3_BUCKET}/tts_stream/{stream_id}"
