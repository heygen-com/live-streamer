"""Avatar streaming emitter activity.

Emits audio chunks to S3 for streaming avatar inference — either generates
TTS via streaming or stream-downloads from a URL, writing chunks progressively
for the inference pipeline to consume.
"""

from __future__ import annotations

import io
import json
import logging
import queue
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import librosa
import numpy as np
from pydub import AudioSegment
from temporalio import activity

from heygen.core.constants.tts_constants import TTS_LENGTH_LIMIT
from heygen.temporal.activity.core.registry import TemporalCoreActivity
from heygen.temporal.client.common import convert_to_movio_exception
from heygen.temporal.model.avatar_realtime import (
    WORD_STREAM_MAXLEN,
    WORD_STREAM_TTL_SEC,
    AvatarRealtimeEmitterInput,
    AvatarRealtimeEmitterOutput,
    word_stream_key,
)
from movio.clients.tts_client import get_tts_client
from movio.clients.tts_client_utils.tts_common_types import OnlineTextToSpeechGenerateRequest, TextType, TTSContext, TTSSettings
from movio.clients.tts_client_utils.tts_upload_utils import upload_audio_bytes_to_s3_and_get_url
from movio.logic.tts_text import prepare_tts_text
from movio.model.word_with_timestamp import WordWithTimestamp

logger = logging.getLogger(__name__)

# The inference worker needs at least ~3.24s of audio for one video step.
# We target a slightly larger audio chunk to give codec/duration estimates room
# to drift without producing a too-short non-final chunk.
MIN_INFERENCE_CHUNK_DURATION_SEC = 3.24
TARGET_CHUNK_DURATION_SEC = 3.5
SAMPLE_RATE_16K = 16000
SAMPLE_RATE_48K = 48000

_ABANDON_RUNWAY_SAFETY_SEC = 1.0
_XREAD_BLOCK_MS = 200


# Sentence-boundary regex (matches `_split_text_at_sentences` punctuation set
# but consumes only one boundary per match, leaving the rest in the buffer).
_SENTENCE_END_PATTERN = r"[.!?。！？；;]+\s*|\n+"
_SENTENCE_END_RE = re.compile(_SENTENCE_END_PATTERN)

# Speech-rate heuristic for estimating TTS audio duration from text length
# without actually running TTS. 150 units/minute → 2.5 units/second, where a
# "unit" is a whitespace-separated word for Latin scripts and a non-space
# character for CJK-dominant text. Mirrors `_estimate_tts_duration` in
# movio/api_service/app/service/avatar_realtime_v3.py — kept local to avoid
# a service → activity import.
_SPEECH_UNITS_PER_SEC = 2.5


def _is_no_space_char(ch: str) -> bool:
    """Return true for scripts where character count is a better speech unit than whitespace words."""
    cp = ord(ch)
    return (
        (0x4E00 <= cp <= 0x9FFF)
        or (0x3400 <= cp <= 0x4DBF)
        or (0x3040 <= cp <= 0x309F)
        or (0x30A0 <= cp <= 0x30FF)
        or (0xAC00 <= cp <= 0xD7AF)
        or (0x0E00 <= cp <= 0x0E7F)
        or (0x0E80 <= cp <= 0x0EFF)
        or (0x1780 <= cp <= 0x17FF)
    )


def _estimate_audio_seconds(text: str) -> float:
    """Rough audio-duration estimate for a piece of text, used to decide
    whether enough text has accumulated to bother running TTS yet."""
    stripped = text.strip()
    if not stripped:
        return 0.0
    nonspace = sum(1 for ch in stripped if not ch.isspace())
    if nonspace == 0:
        return 0.0
    no_space_chars = sum(1 for ch in stripped if _is_no_space_char(ch))
    if no_space_chars / nonspace > 0.5:
        units = nonspace
    else:
        units = len(stripped.split())
    return units / _SPEECH_UNITS_PER_SEC


def _find_flush_point(buf: str, target_sec: float = TARGET_CHUNK_DURATION_SEC) -> Optional[int]:
    """Decide where to cut `buf` for the next TTS call, or return None to wait.

    Prefers the earliest sentence boundary whose prefix has at least
    `target_sec` of estimated audio — this gives natural TTS cadence.
    If no sentence boundary qualifies but `buf` is already over target
    (long unpunctuated stream), falls back to the last whitespace so the
    avatar doesn't stall waiting for a period that never comes.
    """
    if _estimate_audio_seconds(buf) < target_sec:
        return None
    for m in _SENTENCE_END_RE.finditer(buf):
        if _estimate_audio_seconds(buf[: m.end()]) >= target_sec:
            return m.end()
    last_ws = buf.rfind(" ")
    if last_ws > 0 and _estimate_audio_seconds(buf[:last_ws]) >= target_sec:
        return last_ws + 1
    # Pathological case: buf >= target but no usable boundary anywhere
    # (one giant token). Hand the whole thing to TTS rather than stalling.
    return len(buf)


@dataclass
class _TextStreamEvent:
    entry_id: bytes | str
    delta: str
    final: bool


class _StreamingTextBatcher:
    """Accumulates external text deltas into TTS-sized text requests.

    The batcher is deliberately unaware of TTS, S3, and inference. It only
    decides which text should be sent as the next TTS request.
    """

    def __init__(self, target_sec: float = TARGET_CHUNK_DURATION_SEC) -> None:
        self._target_sec = target_sec
        self._buf = ""
        self.full_text = ""
        self.final_seen = False
        self.last_data_ts = time.monotonic()

    def push(self, delta: str, final: bool, now: float) -> None:
        if delta:
            self._buf += delta
            self.full_text += delta
            self.last_data_ts = now
        if final:
            self.final_seen = True

    def pop_ready_batch(self) -> Optional[str]:
        if self.final_seen:
            return None

        flush_idx = _find_flush_point(self._buf, target_sec=self._target_sec)
        if flush_idx is None:
            return None

        batch = self._buf[:flush_idx]
        self._buf = self._buf[flush_idx:]
        return batch

    def drain_final(self) -> Optional[str]:
        batch = self._buf
        self._buf = ""
        return batch if batch.strip() else None


def _decode_text_stream_events(entries: object) -> list[_TextStreamEvent]:
    """Normalize redis-py's XREAD response into typed text stream events."""
    events: list[_TextStreamEvent] = []
    if not entries:
        return events

    for _stream_name, stream_entries in entries:  # type: ignore[misc]  # ty:ignore[not-iterable]
        for entry_id, fields in stream_entries:
            raw_delta = fields.get(b"delta") or fields.get("delta") or b""
            if isinstance(raw_delta, (bytes, bytearray)):
                delta = raw_delta.decode("utf-8", errors="replace")
            else:
                delta = str(raw_delta)

            raw_final = fields.get(b"final") or fields.get("final") or b"0"
            events.append(_TextStreamEvent(entry_id=entry_id, delta=delta, final=raw_final in (b"1", "1", 1, True)))

    return events


@dataclass
class _ChunkState:
    """Mutable bookkeeping shared across all text chunks within one session.

    Lifted out of the inner TTS loop so the same per-sentence routine can be
    driven from either a finite list (one-shot mode) or a Redis stream
    (streaming-input mode) without duplicating chunk-index management.
    """

    chunk_idx: int = 0
    cumulative_duration: float = 0.0
    all_mp3_bytes: io.BytesIO = field(default_factory=io.BytesIO)
    # Wall-clock at first chunk write — used as the playback baseline so
    # runway math doesn't penalize emitter warm-up before any audio exists.
    first_chunk_emit_ts: Optional[float] = None


def _split_text_at_sentences(text: str, max_length: int = TTS_LENGTH_LIMIT) -> list[str]:
    """Split text at sentence boundaries, keeping chunks under max_length."""
    if len(text) <= max_length:
        return [text]

    sentences = re.split(f"({_SENTENCE_END_PATTERN})", text)

    combined_sentences = []
    for i in range(0, len(sentences) - 1, 2):
        sentence = sentences[i]
        ending = sentences[i + 1] if i + 1 < len(sentences) else ""
        combined_sentences.append(sentence + ending)
    if len(sentences) % 2 == 1:
        combined_sentences.append(sentences[-1])

    def _hard_split(s: str) -> list[str]:
        """Split a string that exceeds max_length at word boundaries."""
        words = s.split()
        parts = []
        part = ""
        for word in words:
            candidate = f"{part} {word}".strip() if part else word
            if len(candidate) > max_length:
                if part:
                    parts.append(part)
                # Single word exceeds limit — force it as its own chunk
                part = word
            else:
                part = candidate
        if part:
            parts.append(part)
        return parts

    chunks = []
    current_chunk = ""
    for sentence in combined_sentences:
        if current_chunk and len(current_chunk) + len(sentence) > max_length:
            chunks.append(current_chunk.strip())
            current_chunk = ""
        # Hard-split any single sentence that exceeds max_length
        if len(sentence) > max_length:
            if current_chunk.strip():
                chunks.append(current_chunk.strip())
                current_chunk = ""
            chunks.extend(_hard_split(sentence))
        else:
            current_chunk += sentence
    if current_chunk.strip():
        chunks.append(current_chunk.strip())

    return chunks


def _decode_audio_to_samples(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode audio bytes (MP3, WAV, M4A, etc.) to float32 mono samples at original sample rate.

    For MP3 data, explicitly hints the format so ffmpeg uses the MP3 demuxer
    which scans for sync words — this handles partial chunks that lack
    container headers (e.g. after carry-forward of a partial MP3 frame).
    """
    # Hint MP3 format for chunks that may start mid-frame without ID3/header
    fmt = "mp3" if _is_mp3(audio_bytes) else None
    audio = AudioSegment.from_file(io.BytesIO(audio_bytes), format=fmt)
    # Convert to mono float32 normalized to [-1, 1]
    samples = np.array(audio.get_array_of_samples(), dtype=np.float32)
    if audio.channels == 2:
        samples = samples.reshape(-1, 2).mean(axis=1)
    samples = samples / (2**15)
    return samples, audio.frame_rate


def _is_mp3(raw_bytes: bytes) -> bool:
    """Detect if raw_bytes is likely MP3 by checking for ID3 tag or MP3 sync word.

    Scans the first 512 bytes so we still detect MP3 after carry-forward of
    partial frames that may have a few leading bytes before the first sync word.
    """
    if len(raw_bytes) < 3:
        return False
    # ID3v2 tag header
    if raw_bytes[:3] == b"ID3":
        return True
    # Scan first 512 bytes for an MP3 frame sync word
    scan_limit = min(len(raw_bytes) - 1, 512)
    for i in range(scan_limit):
        if raw_bytes[i] == 0xFF and (raw_bytes[i + 1] & 0xE0) == 0xE0:
            return True
    return False


def _find_codec_remainder(raw_bytes: bytes) -> bytes:
    """Return trailing bytes after the last complete MP3 frame.

    Only applies to MP3 audio. For non-MP3 formats (WAV, M4A, OGG, etc.),
    returns empty bytes to avoid false sync-word matches in PCM data.

    Scans backwards from the end of the buffer to find the last MP3 frame sync
    word (0xFF followed by 0xE0+). Everything from that point onward is a
    partial frame that pydub/ffmpeg silently dropped during decoding.

    MP3 frames are typically ~417 bytes at 128kbps, so we only scan the last 2KB.
    """
    if len(raw_bytes) < 4 or not _is_mp3(raw_bytes):
        return b""

    # Search the last 2KB for the final MP3 sync word
    search_start = max(0, len(raw_bytes) - 2048)
    last_sync = -1
    for i in range(len(raw_bytes) - 2, search_start - 1, -1):
        if raw_bytes[i] == 0xFF and (raw_bytes[i + 1] & 0xE0) == 0xE0:
            last_sync = i
            break

    if last_sync >= 0 and last_sync >= search_start:
        return raw_bytes[last_sync:]

    return b""


def _resample(samples: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    """Resample audio to target sample rate."""
    if orig_sr == target_sr:
        return samples
    return librosa.resample(samples, orig_sr=orig_sr, target_sr=target_sr)


def _to_stereo_int16(samples_mono: np.ndarray) -> np.ndarray:
    """Convert mono float32 to stereo int16."""
    clipped = np.clip(samples_mono, -1.0, 1.0)
    int16_mono = (clipped * 32767).astype(np.int16)
    return np.stack([int16_mono, int16_mono], axis=-1)


class S3ChunkWriter:
    """Writes TTS audio chunks to S3 in the streaming protocol format."""

    def __init__(self, tts_stream_location: str) -> None:
        # Parse s3://bucket/prefix
        if not tts_stream_location.startswith("s3://"):
            raise ValueError(f"Invalid S3 URI: {tts_stream_location}")
        path = tts_stream_location[len("s3://") :]
        self.bucket, self.prefix = path.split("/", 1)
        self._s3 = None

    @property
    def s3(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        return self._s3

    def _put_json(self, key: str, data: dict) -> None:
        self.s3.put_object(
            Bucket=self.bucket,
            Key=f"{self.prefix}/{key}",
            Body=json.dumps(data).encode(),
            ContentType="application/json",
        )

    def write_metadata(self, estimated_duration_sec: float, estimated_chunks: int, sample_rate: int = SAMPLE_RATE_16K) -> None:
        self._put_json(
            "metadata.json",
            {
                "estimated_duration_sec": estimated_duration_sec,
                "estimated_chunks": estimated_chunks,
                "sample_rate": sample_rate,
            },
        )

    def write_chunk(self, chunk_idx: int, audio_16k: np.ndarray, audio_48k: np.ndarray, duration_sec: float) -> None:
        buf = io.BytesIO()
        np.savez_compressed(buf, audio_16k=audio_16k, audio_48k=audio_48k, duration_sec=np.array(duration_sec))
        buf.seek(0)
        self.s3.put_object(
            Bucket=self.bucket,
            Key=f"{self.prefix}/chunk_{chunk_idx:07d}.npz",
            Body=buf.read(),
            ContentType="application/octet-stream",
        )

    def write_complete(self, total_duration_sec: float, total_chunks: int) -> None:
        self._put_json(
            "complete.json",
            {
                "total_duration_sec": total_duration_sec,
                "total_chunks": total_chunks,
            },
        )

    def write_words(self, words: list[dict]) -> None:
        """Persist the full list of stream-relative word timestamps so the SSE
        endpoint can replay completed sessions after the Redis stream's TTL
        expires."""
        self._put_json("words.json", {"words": words})

    def write_error(self, error: str) -> None:
        """Write an error marker so the inference pipeline can detect emitter failure and stop early."""
        self._put_json("error.json", {"error": error})


def _decode_audio_for_inference(audio_bytes: bytes) -> tuple[np.ndarray, np.ndarray, float]:
    samples, orig_sr = _decode_audio_to_samples(audio_bytes)
    audio_16k = _resample(samples, orig_sr, SAMPLE_RATE_16K)
    audio_48k_mono = _resample(samples, orig_sr, SAMPLE_RATE_48K)
    audio_48k = _to_stereo_int16(audio_48k_mono)
    duration_sec = len(audio_16k) / SAMPLE_RATE_16K
    return audio_16k, audio_48k, duration_sec


# ElevenLabs leaks SSML boundary markers — `<start>` and `<end>` — into its
# character-alignment payload, one of each per TTS request. We keep only the
# very first `<start>` (session start) and the very last `<end>` (session end);
# all intermediate ones are TTS-request-boundary noise that clients shouldn't
# see. Pattern matches any `<...>` token so future SSML additions don't leak
# through either.
_SSML_BOUNDARY_TOKEN_RE = re.compile(r"^<.*>$")
_SSML_START_TOKEN = "<start>"
_SSML_END_TOKEN = "<end>"


class _WordTimestampPublisher:
    """Captures per-word timing from TTS, rebases it to stream-relative time,
    and publishes to a Redis output stream for the SSE endpoint to tail.

    TTS providers (ElevenLabs) emit word timings relative to the start of
    *their* request's audio. A text_stream session can run many TTS requests
    back-to-back, so we add the cumulative audio duration emitted by prior
    requests onto each word's start/end before publishing. This way the SSE
    client gets a single monotonic timeline.

    Also accumulates every word in memory so `_finalize_audio` can write a
    `words.json` snapshot to S3 — that's the replay source for clients that
    GET `/words` after Redis has TTL'd the live stream away.

    Filters ElevenLabs' SSML boundary tokens: the session emits at most one
    leading `<start>` and one trailing `<end>` — internal per-request boundary
    markers are dropped (`flush_final()` releases the trailing `<end>`).
    """

    def __init__(self, stream_id: Optional[str], logger: logging.Logger) -> None:
        self.stream_id = stream_id
        self.logger = logger
        # Stream-relative seconds. Incremented by `end_request` after each TTS
        # request finishes, so the next request's word offsets pick up where
        # the previous one ended.
        self._tts_audio_offset_sec: float = 0.0
        # Snapshot of `_tts_audio_offset_sec` at the start of the in-flight
        # request — every word in the request is offset by this value.
        self._current_request_offset_sec: float = 0.0
        self._words: list[dict] = []
        self._redis_failed: bool = False
        # SSML boundary filtering state — see class docstring.
        self._seen_first_start: bool = False
        self._pending_end: Optional[dict] = None

    def start_request(self) -> None:
        self._current_request_offset_sec = self._tts_audio_offset_sec

    def end_request(self, request_audio_duration_sec: float) -> None:
        self._tts_audio_offset_sec += max(request_audio_duration_sec, 0.0)

    def add_words(self, words: Optional[list[WordWithTimestamp]]) -> None:
        if not words:
            return
        for word in words:
            entry = {
                "word": word.word,
                "start": word.start + self._current_request_offset_sec,
                "end": word.end + self._current_request_offset_sec,
            }
            self._handle_entry(entry)

    def flush_final(self) -> None:
        """Release the buffered trailing `<end>` (if any). Call exactly once,
        after the last TTS request finishes — the buffered `<end>` is now the
        session's terminal SSML marker and should reach clients."""
        if self._pending_end is not None:
            self._emit(self._pending_end)
            self._pending_end = None

    def all_words(self) -> list[dict]:
        return list(self._words)

    def _handle_entry(self, entry: dict) -> None:
        word = entry["word"]
        if word == _SSML_START_TOKEN:
            # Keep only the first `<start>` of the whole session — every
            # subsequent TTS request would otherwise emit another one.
            if self._seen_first_start:
                return
            self._seen_first_start = True
            # A pending `<end>` from a prior request was clearly not the last
            # `<end>` since another `<start>` followed — drop it.
            self._pending_end = None
            self._emit(entry)
            return
        if word == _SSML_END_TOKEN:
            # Hold the latest `<end>` — we only know it's the trailing one
            # when no more words follow. `flush_final()` releases it.
            self._pending_end = entry
            return
        if _SSML_BOUNDARY_TOKEN_RE.match(word):
            # Future SSML markers we don't have explicit handling for —
            # never surface to clients.
            return
        # Real word: any buffered `<end>` was internal, drop it.
        self._pending_end = None
        self._emit(entry)

    def _emit(self, entry: dict) -> None:
        self._words.append(entry)
        self._publish_one(entry)

    def _publish_one(self, entry: dict) -> None:
        if not self.stream_id or self._redis_failed:
            return
        try:
            from core.cache.base import get_redis_cache

            cache = get_redis_cache()
            key = word_stream_key(self.stream_id)
            cache.xadd(
                key,
                {
                    b"word": entry["word"].encode("utf-8"),
                    b"start": repr(entry["start"]).encode(),
                    b"end": repr(entry["end"]).encode(),
                },
                maxlen=WORD_STREAM_MAXLEN,
                approximate=True,
            )
            cache.expire(key, WORD_STREAM_TTL_SEC)
        except Exception:
            # One Redis outage shouldn't break the avatar-streaming workflow —
            # word timestamps are an auxiliary output. Log once and stop trying
            # so we don't spam the logs.
            self.logger.exception("Failed to publish avatar realtime word timestamp; suppressing further attempts")
            self._redis_failed = True


class _TTSAudioChunkEmitter:
    """Streams one or more TTS requests into inference-sized S3 audio chunks.

    TTS request boundaries are not audio chunk boundaries. Leftover audio stays
    in this object until enough audio exists for a non-final inference chunk,
    and only `finish()` may emit a short tail.
    """

    def __init__(
        self,
        input: AvatarRealtimeEmitterInput,
        state: _ChunkState,
        s3_writer: S3ChunkWriter,
        ctx: TTSContext,
        logger: logging.Logger,
        word_publisher: Optional[_WordTimestampPublisher] = None,
    ) -> None:
        self.input = input
        self.state = state
        self.s3_writer = s3_writer
        self.ctx = ctx
        self.logger = logger
        self.word_publisher = word_publisher or _WordTimestampPublisher(input.video_id, logger)
        self._mp3_accumulator = io.BytesIO()
        self._accumulated_duration_estimate = 0.0

    @property
    def pending_audio_sec(self) -> float:
        """Audio TTS has produced but not yet committed to an inference chunk.

        Lives in `_mp3_accumulator` waiting to reach MIN_INFERENCE_CHUNK_DURATION_SEC.
        Counts toward runway because it's already generated — only the S3 write
        is pending.
        """
        return self._accumulated_duration_estimate

    async def feed_text(self, text: str) -> None:
        """Run one TTS request and append its streamed audio to the session accumulator."""
        import asyncio

        if not text.strip():
            return
        if not self.input.voice or not self.input.voice.voice_id:
            raise ValueError("voice with voice_id is required for streaming TTS")

        loop = asyncio.get_running_loop()
        tts_client = get_tts_client()

        req = OnlineTextToSpeechGenerateRequest(
            text=text,
            text_type=TextType.TEXT,
            voice_id=self.input.voice.voice_id,
            settings=TTSSettings(),
        )

        tts_voice = req.voice  # cached_property -> get_voice_with_mappings(voice_id)
        text_input = prepare_tts_text(
            username=self.input.username or "",
            space_id=self.input.space_id or "",
            text_type=TextType.TEXT,
            text=text,
            voice=tts_voice,
            settings=TTSSettings(),
        )

        tts_queue: queue.Queue[object] = queue.Queue()

        def _stream_tts(ctx=self.ctx, text_input=text_input, tts_voice=tts_voice, req=req) -> None:
            try:
                for chunk in tts_client.tts_stream(ctx, text_input, tts_voice, req):
                    tts_queue.put(chunk)
            finally:
                tts_queue.put(None)

        stream_future = loop.run_in_executor(None, _stream_tts)
        prev_tts_duration = 0.0
        self.word_publisher.start_request()

        while True:
            tts_chunk = await loop.run_in_executor(None, tts_queue.get)
            if tts_chunk is None:
                break
            activity.heartbeat()

            if getattr(tts_chunk, "sequence_number", None) == -1:
                break

            audio_bytes = getattr(tts_chunk, "audio_bytes", None)
            if audio_bytes:
                self._mp3_accumulator.write(audio_bytes)
                self.state.all_mp3_bytes.write(audio_bytes)

                tts_duration = getattr(tts_chunk, "duration", None)
                if tts_duration and tts_duration > prev_tts_duration:
                    self._accumulated_duration_estimate += tts_duration - prev_tts_duration
                    prev_tts_duration = tts_duration

            self.word_publisher.add_words(getattr(tts_chunk, "word_timestamps", None))

            if self._mp3_accumulator.tell() > 0 and self._accumulated_duration_estimate >= TARGET_CHUNK_DURATION_SEC:
                await self._write_buffer(final=False)

        await stream_future
        self.word_publisher.end_request(prev_tts_duration)

    async def finish(self) -> None:
        """Flush the actual final tail. This is the only place a short chunk is allowed."""
        if self._mp3_accumulator.tell() > 0:
            await self._write_buffer(final=True)

    async def _write_buffer(self, final: bool) -> None:
        import asyncio

        mp3_bytes = self._mp3_accumulator.getvalue()
        if not mp3_bytes:
            return

        loop = asyncio.get_running_loop()
        audio_16k, audio_48k, duration_sec = await loop.run_in_executor(None, _decode_audio_for_inference, mp3_bytes)

        if not final and duration_sec < MIN_INFERENCE_CHUNK_DURATION_SEC:
            self._accumulated_duration_estimate = duration_sec
            return

        chunk_idx = self.state.chunk_idx

        def _write_chunk() -> None:
            self.s3_writer.write_chunk(chunk_idx, audio_16k, audio_48k, duration_sec)

        await loop.run_in_executor(None, _write_chunk)

        suffix = " (final)" if final else ""
        self.logger.info(f"Wrote chunk {chunk_idx}{suffix}: {duration_sec:.2f}s")
        self.state.chunk_idx += 1
        self.state.cumulative_duration += duration_sec
        if self.state.first_chunk_emit_ts is None:
            self.state.first_chunk_emit_ts = time.monotonic()

        self._mp3_accumulator = io.BytesIO()
        if not final:
            self._mp3_accumulator.write(_find_codec_remainder(mp3_bytes))
        self._accumulated_duration_estimate = 0.0


class AvatarRealtimeEmitterActivity:
    def __init__(self, logger_override: Optional[logging.Logger] = None) -> None:
        self.logger = logger_override or logger

    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_EMITTER)
    async def avatar_realtime_emitter_activity(self, input: AvatarRealtimeEmitterInput) -> AvatarRealtimeEmitterOutput:
        """Preprocess audio for streaming inference — either generate TTS or download from URL, then write chunks to S3."""
        if input.audio_url:
            return await self._preprocess_from_url(input)
        if input.text_stream_key:
            if not input.voice:
                raise ValueError("voice is required when text_stream_key is provided")
            return await self._preprocess_from_text_stream(input)
        if not input.text or not input.voice:
            raise ValueError("One of audio_url, text+voice, or text_stream_key+voice must be provided")
        return await self._preprocess_from_tts(input)

    def _stream_from_s3(self, s3_url: str):
        """Yield chunks from an S3 URL (s3://bucket/key)."""
        import boto3

        path = s3_url[len("s3://") :]
        bucket, key = path.split("/", 1)
        s3 = boto3.client("s3")
        resp = s3.get_object(Bucket=bucket, Key=key)
        body = resp["Body"]
        while True:
            data = body.read(8192)
            if not data:
                break
            yield data

    def _stream_from_http(self, url: str):
        """Yield chunks from an HTTP(S) URL."""
        import requests as http_requests

        resp = http_requests.get(url, stream=True, timeout=120)
        resp.raise_for_status()
        yield from resp.iter_content(chunk_size=8192)

    async def _preprocess_from_url(self, input: AvatarRealtimeEmitterInput) -> AvatarRealtimeEmitterOutput:
        """Stream-download audio from URL (HTTP or S3), decode and upload chunks to S3 progressively."""
        import asyncio

        assert input.audio_url is not None
        audio_url = input.audio_url
        loop = asyncio.get_running_loop()

        def _run_sync() -> AvatarRealtimeEmitterOutput:
            s3_writer = S3ChunkWriter(input.tts_stream_location)
            s3_writer.write_metadata(estimated_duration_sec=0.0, estimated_chunks=0)

            chunk_idx = 0
            cumulative_duration = 0.0
            mp3_accumulator = io.BytesIO()
            all_mp3_bytes = io.BytesIO()
            target_chunk_bytes = int(TARGET_CHUNK_DURATION_SEC * 128_000 / 8)

            try:
                if audio_url.startswith("s3://"):
                    stream_gen = self._stream_from_s3(audio_url)
                else:
                    stream_gen = self._stream_from_http(audio_url)

                for data in stream_gen:
                    loop.call_soon_threadsafe(activity.heartbeat)
                    mp3_accumulator.write(data)
                    all_mp3_bytes.write(data)

                    if mp3_accumulator.tell() >= target_chunk_bytes:
                        mp3_bytes = mp3_accumulator.getvalue()
                        samples, orig_sr = _decode_audio_to_samples(mp3_bytes)

                        audio_16k = _resample(samples, orig_sr, SAMPLE_RATE_16K)
                        audio_48k_mono = _resample(samples, orig_sr, SAMPLE_RATE_48K)
                        audio_48k = _to_stereo_int16(audio_48k_mono)

                        chunk_duration = len(audio_16k) / SAMPLE_RATE_16K
                        s3_writer.write_chunk(chunk_idx, audio_16k, audio_48k, chunk_duration)

                        self.logger.info(f"Wrote chunk {chunk_idx}: {chunk_duration:.2f}s")
                        chunk_idx += 1
                        cumulative_duration += chunk_duration

                        # Carry forward partial codec frame bytes that pydub dropped.
                        # Use pydub to get the actual decoded length, then compute
                        # consumed bytes from the source's frame size.
                        mp3_accumulator = io.BytesIO()
                        remainder = _find_codec_remainder(mp3_bytes)
                        mp3_accumulator.write(remainder)

                # Flush remaining audio
                if mp3_accumulator.tell() > 0:
                    mp3_bytes = mp3_accumulator.getvalue()
                    samples, orig_sr = _decode_audio_to_samples(mp3_bytes)

                    audio_16k = _resample(samples, orig_sr, SAMPLE_RATE_16K)
                    audio_48k_mono = _resample(samples, orig_sr, SAMPLE_RATE_48K)
                    audio_48k = _to_stereo_int16(audio_48k_mono)

                    chunk_duration = len(audio_16k) / SAMPLE_RATE_16K
                    s3_writer.write_chunk(chunk_idx, audio_16k, audio_48k, chunk_duration)

                    self.logger.info(f"Wrote chunk {chunk_idx} (final): {chunk_duration:.2f}s")
                    chunk_idx += 1
                    cumulative_duration += chunk_duration

            except Exception as e:
                self.logger.exception(f"Audio URL streaming failed: {e}")
                s3_writer.write_error(str(e))
                raise convert_to_movio_exception(e)

            s3_writer.write_complete(total_duration_sec=cumulative_duration, total_chunks=chunk_idx)
            self.logger.info(f"Audio URL preprocessing complete: {chunk_idx} chunks, {cumulative_duration:.2f}s total")

            # Infer extension from source URL, fall back to generic
            ext = audio_url.rsplit(".", 1)[-1].lower() if "." in audio_url.split("/")[-1] else "bin"
            result_audio_url = upload_audio_bytes_to_s3_and_get_url(
                all_mp3_bytes.getvalue(),
                f"{s3_writer.prefix}/full_audio.{ext}",
                "application/octet-stream",
            )

            return AvatarRealtimeEmitterOutput(
                s3_prefix=s3_writer.prefix,
                total_duration_sec=cumulative_duration,
                total_chunks=chunk_idx,
                audio_url=result_audio_url,
            )

        return await asyncio.to_thread(_run_sync)

    async def _tts_chunk_respecting_length_limit(
        self,
        text: str,
        input: AvatarRealtimeEmitterInput,
        state: _ChunkState,
        s3_writer: S3ChunkWriter,
        ctx: TTSContext,
        audio_emitter: Optional[_TTSAudioChunkEmitter] = None,
    ) -> None:
        """Split `text` by the TTS provider's per-request length limit and
        send each piece to TTS. Streaming-input batches can grow past
        TTS_LENGTH_LIMIT when the producer dumps a long run before pausing;
        we'd otherwise get a 4xx from the provider."""
        local_emitter = audio_emitter or _TTSAudioChunkEmitter(input, state, s3_writer, ctx, self.logger)
        for piece in _split_text_at_sentences(text):
            if piece.strip():
                await local_emitter.feed_text(piece)
        if audio_emitter is None:
            await local_emitter.finish()

    async def _finalize_audio(
        self,
        state: _ChunkState,
        s3_writer: S3ChunkWriter,
        word_publisher: Optional[_WordTimestampPublisher] = None,
    ) -> str:
        """Write the complete marker and upload the full audio. Returns the audio URL.

        Also flushes the accumulated word timestamps (if any) to `words.json`
        so the SSE endpoint can replay completed sessions after the Redis
        stream has TTL'd away.
        """
        import asyncio

        loop = asyncio.get_event_loop()

        def _finalize() -> str:
            s3_writer.write_complete(total_duration_sec=state.cumulative_duration, total_chunks=state.chunk_idx)
            if word_publisher is not None:
                # Release the buffered trailing `<end>` SSML marker so it
                # reaches both the live SSE stream and the S3 snapshot.
                word_publisher.flush_final()
                words = word_publisher.all_words()
                if words:
                    s3_writer.write_words(words)
            return upload_audio_bytes_to_s3_and_get_url(
                state.all_mp3_bytes.getvalue(),
                f"{s3_writer.prefix}/full_audio",
                "application/octet-stream",
            )

        return await loop.run_in_executor(None, _finalize)

    async def _preprocess_from_tts(self, input: AvatarRealtimeEmitterInput) -> AvatarRealtimeEmitterOutput:
        """Generate TTS audio via streaming, write chunks to S3."""
        import asyncio

        assert input.text is not None
        if not input.voice or not input.voice.voice_id:
            raise ValueError("voice with voice_id is required for streaming TTS")

        s3_writer = S3ChunkWriter(input.tts_stream_location)

        # Estimate duration from text length (~150 words per minute)
        word_count = len(input.text.split())
        estimated_duration_sec = max(1.0, word_count / 2.5)  # ~150 wpm -> 2.5 words/sec
        estimated_chunks = max(1, int(estimated_duration_sec / TARGET_CHUNK_DURATION_SEC) + 1)

        ctx = TTSContext(
            username=input.username or "",
            space_id=input.space_id or "",
        )

        text_chunks = _split_text_at_sentences(input.text)
        state = _ChunkState()
        audio_emitter = _TTSAudioChunkEmitter(input, state, s3_writer, ctx, self.logger)

        try:
            loop = asyncio.get_event_loop()

            # Write metadata first so inference can start immediately
            await loop.run_in_executor(
                None,
                lambda: s3_writer.write_metadata(
                    estimated_duration_sec=estimated_duration_sec,
                    estimated_chunks=estimated_chunks,
                ),
            )

            for text_chunk in text_chunks:
                await self._tts_chunk_respecting_length_limit(text_chunk, input, state, s3_writer, ctx, audio_emitter=audio_emitter)
            await audio_emitter.finish()

        except Exception as e:
            self.logger.exception(f"TTS streaming failed: {e}")
            s3_writer.write_error(str(e))
            raise convert_to_movio_exception(e)

        audio_url = await self._finalize_audio(state, s3_writer, word_publisher=audio_emitter.word_publisher)
        self.logger.info(f"TTS streaming complete: {state.chunk_idx} chunks, {state.cumulative_duration:.2f}s total")

        return AvatarRealtimeEmitterOutput(
            s3_prefix=s3_writer.prefix,
            total_duration_sec=state.cumulative_duration,
            total_chunks=state.chunk_idx,
            audio_url=audio_url,
            full_text=input.text,
        )

    async def _preprocess_from_text_stream(self, input: AvatarRealtimeEmitterInput) -> AvatarRealtimeEmitterOutput:
        """Consume streamed text deltas and emit inference-sized TTS audio chunks."""
        import asyncio

        from core.cache.base import get_redis_cache

        assert input.text_stream_key is not None
        if not input.voice or not input.voice.voice_id:
            raise ValueError("voice with voice_id is required for streaming TTS")

        redis_client = get_redis_cache()
        s3_writer = S3ChunkWriter(input.tts_stream_location)
        ctx = TTSContext(username=input.username or "", space_id=input.space_id or "")
        state = _ChunkState()
        batcher = _StreamingTextBatcher()
        audio_emitter = _TTSAudioChunkEmitter(input, state, s3_writer, ctx, self.logger)
        loop = asyncio.get_running_loop()

        # Placeholder metadata — total duration is unknown until `final` arrives.
        # The inference side keys off `complete.json` (written in finalize),
        # not these fields.
        await loop.run_in_executor(
            None,
            lambda: s3_writer.write_metadata(estimated_duration_sec=0.0, estimated_chunks=0),
        )

        last_id: bytes | str = "0"
        end_reason = "final_marker"

        try:
            while not batcher.final_seen:
                stream_key = input.text_stream_key
                cursor = last_id

                def _xread() -> object:
                    return redis_client.xread({stream_key: cursor}, block=_XREAD_BLOCK_MS)

                entries = await loop.run_in_executor(None, _xread)
                activity.heartbeat()

                now = time.monotonic()
                for event in _decode_text_stream_events(entries):
                    last_id = event.entry_id
                    batcher.push(event.delta, event.final, now)

                emitted_batch = False
                while True:
                    chunk_text = batcher.pop_ready_batch()
                    if chunk_text is None:
                        break
                    self.logger.info(f"Flush {len(chunk_text)} chars to TTS (~{_estimate_audio_seconds(chunk_text):.1f}s estimated audio)")
                    await self._tts_chunk_respecting_length_limit(chunk_text, input, state, s3_writer, ctx, audio_emitter=audio_emitter)
                    emitted_batch = True

                if emitted_batch:
                    continue

                now = time.monotonic()
                idle_for = now - batcher.last_data_ts
                # Runway = audio buffered ahead of realtime playback. Playback
                # baseline is the first chunk emit (before that, nothing plays).
                # Pending TTS audio counts — it's already generated, just not
                # yet committed to a chunk.
                audio_generated = state.cumulative_duration + audio_emitter.pending_audio_sec
                if state.first_chunk_emit_ts is None:
                    audio_consumed = 0.0
                else:
                    audio_consumed = now - state.first_chunk_emit_ts
                audio_runway_sec = audio_generated - audio_consumed
                if idle_for >= input.idle_timeout and audio_runway_sec <= _ABANDON_RUNWAY_SAFETY_SEC:
                    # Producer went silent without sending `final: true`. Treat as
                    # end-of-stream: drain whatever's buffered, finalize, return
                    # success. The inference pipeline finalizes the partial video
                    # and the workflow follows the happy path (quota deducted for
                    # what was actually produced).
                    self.logger.info(
                        f"Text stream {input.text_stream_key} idle for {idle_for:.0f}s without final marker; "
                        f"finalizing with {state.cumulative_duration:.2f}s of audio"
                    )
                    end_reason = "idle_timeout"
                    break

            final_text = batcher.drain_final()
            if final_text is not None:
                await self._tts_chunk_respecting_length_limit(final_text, input, state, s3_writer, ctx, audio_emitter=audio_emitter)
            await audio_emitter.finish()

        except Exception as e:
            self.logger.exception(f"Streaming-input TTS failed: {e}")
            s3_writer.write_error(str(e))
            raise convert_to_movio_exception(e)

        audio_url = await self._finalize_audio(state, s3_writer, word_publisher=audio_emitter.word_publisher)
        self.logger.info(f"Streaming-input TTS complete: {state.chunk_idx} chunks, {state.cumulative_duration:.2f}s total")

        return AvatarRealtimeEmitterOutput(
            s3_prefix=s3_writer.prefix,
            total_duration_sec=state.cumulative_duration,
            total_chunks=state.chunk_idx,
            audio_url=audio_url,
            full_text=batcher.full_text,
            end_reason=end_reason,
        )
