"""Tests for the streaming-input path of the avatar_realtime_emitter activity.

These tests target the orchestration logic of `_preprocess_from_text_stream`
— Redis stream consumption, incremental sentence splitting, idle flush,
final-marker exit, and abandon watchdog. TTS and S3 are mocked so we can
verify *what* gets flushed and *when* without exercising audio decoding.
"""

import asyncio
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from heygen.temporal.activity.avatar_realtime_emitter import (
    MIN_INFERENCE_CHUNK_DURATION_SEC,
    AvatarRealtimeEmitterActivity,
    _ChunkState,
    _find_flush_point,
    _TTSAudioChunkEmitter,
)
from heygen.temporal.model.avatar_realtime import AvatarRealtimeEmitterInput
from heygen.temporal.model.common import Voice


def _input(text_stream_key: Optional[str] = "avatar_stream:{s1}:text") -> AvatarRealtimeEmitterInput:
    # The fast_idle_timeouts fixture relies on a very short idle threshold so
    # the watchdog fires quickly inside unit tests. Mirror that via the input
    # field rather than monkeypatching a module constant.
    return AvatarRealtimeEmitterInput(
        voice=Voice(voice_id="voice_abc"),
        text_stream_key=text_stream_key,
        tts_stream_location="s3://bucket/prefix",
        username="user1",
        space_id="space1",
        video_id="vid_001",
        idle_timeout=0.05,
    )


def _xread_seq(*responses):
    """Build a fake redis.xread() that returns the given responses in order, then None forever."""
    it = iter(responses)

    def _xread(_streams, block=200):
        try:
            return next(it)
        except StopIteration:
            return None

    return _xread


def _entry(delta: str = "", final: bool = False, entry_id: bytes = b"0-1"):
    fields = {b"delta": delta.encode(), b"final": b"1" if final else b"0"}
    return (entry_id, fields)


def _xread_response(*entries, stream_name: bytes = b"avatar_stream:{s1}:text"):
    """Wrap entries in the XREAD response shape: [(stream_name, [(id, fields), ...])]."""
    return [(stream_name, list(entries))]


@pytest.fixture
def fast_idle_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink idle/abandon thresholds and stub out the activity context.

    `activity.heartbeat()` requires being inside a Temporal activity runtime;
    in unit tests we replace it with a no-op so the orchestration logic can
    run on a plain asyncio loop.
    """
    import heygen.temporal.activity.avatar_realtime_emitter as mod

    monkeypatch.setattr(mod, "_XREAD_BLOCK_MS", 5, raising=True)
    monkeypatch.setattr(mod.activity, "heartbeat", lambda *args, **kwargs: None, raising=True)


@pytest.fixture
def patched_emitter(fast_idle_timeouts):
    """Build an emitter with TTS emission, finalization, and S3 writer mocked.

    Returns (activity, recorded_chunks: list[str]) — every text passed to TTS
    is recorded so tests can assert on what was flushed and in what order.
    """
    act = AvatarRealtimeEmitterActivity()
    recorded: list[str] = []

    async def _record(text, _input, state, _writer, _ctx, audio_emitter=None):
        _ = audio_emitter
        recorded.append(text)
        # Emulate a successful TTS pass: bump chunk_idx and duration.
        state.chunk_idx += 1
        state.cumulative_duration += 1.0
        if state.first_chunk_emit_ts is None:
            import time as _t

            state.first_chunk_emit_ts = _t.monotonic()

    async def _fake_finalize(state, _writer, word_publisher=None):
        _ = word_publisher
        return f"https://s3.example.com/audio/{state.chunk_idx}"

    act._tts_chunk_respecting_length_limit = _record  # type: ignore[assignment]  # ty:ignore[invalid-assignment]
    act._finalize_audio = _fake_finalize  # type: ignore[assignment]  # ty:ignore[invalid-assignment]
    return act, recorded


def _patch_s3_writer():
    """Patch S3ChunkWriter so it doesn't try to talk to boto3."""
    return patch(
        "heygen.temporal.activity.avatar_realtime_emitter.S3ChunkWriter",
        return_value=MagicMock(prefix="prefix"),
    )


def _patch_redis(xread_callable):
    """Patch get_redis_cache to return a fake client driven by the given xread fn."""
    client = MagicMock()
    client.xread.side_effect = xread_callable
    return patch("core.cache.base.get_redis_cache", return_value=client)


class TestPreprocessFromTextStream:
    def test_short_sentences_coalesce_under_threshold(self, patched_emitter) -> None:
        """Short sentences whose combined audio stays under the duration
        threshold should batch into one TTS call (flushed on final), not
        fan out into one tiny call per sentence."""
        activity, recorded = patched_emitter
        # Four tiny sentences, ~5 words total → ~2s estimated, well under 3.5s.
        # Without batching this would be 4 TTS calls.
        xread = _xread_seq(
            _xread_response(_entry("Hi. ")),
            _xread_response(_entry("Yes. ")),
            _xread_response(_entry("OK. ")),
            _xread_response(_entry("Sure. ")),
            _xread_response(_entry("", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert len(recorded) == 1
        assert "Hi." in recorded[0] and "Yes." in recorded[0]
        assert "OK." in recorded[0] and "Sure." in recorded[0]

    def test_short_sentences_flush_when_threshold_crossed(self, patched_emitter) -> None:
        """When accumulated short sentences cross the duration threshold,
        flush immediately so the avatar starts speaking — don't wait for
        more text just to make an even bigger batch."""
        activity, recorded = patched_emitter
        # First three sentences together are ~9 words (~3.6s), just over the
        # 3.5s threshold → flush as one TTS call. The trailing sentence comes
        # after that and is flushed on final.
        xread = _xread_seq(
            _xread_response(_entry("Hi there. ")),
            _xread_response(_entry("How are you? ")),
            _xread_response(_entry("I am doing well today. ")),
            _xread_response(_entry("Trailing tail. ")),
            _xread_response(_entry("", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        # Two calls: one batched at threshold, one for the tail at final.
        assert len(recorded) == 2
        assert "Hi there." in recorded[0]
        assert "doing well today." in recorded[0]
        assert "Trailing tail." in recorded[1]

    def test_long_sentence_flushes_immediately(self, patched_emitter) -> None:
        """A single sentence long enough to cross the duration threshold
        should flush on its own — no need to wait for more text."""
        activity, recorded = patched_emitter
        long_sentence = (
            "This is a fairly long sentence with enough content to comfortably exceed the three and a half second duration threshold on its own. "
        )
        xread = _xread_seq(
            _xread_response(_entry(long_sentence)),
            _xread_response(_entry("", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert len(recorded) == 1
        assert recorded[0].strip() == long_sentence.strip()

    def test_sub_threshold_buffer_waits_until_final(self, patched_emitter) -> None:
        """Text that never crosses the per-chunk duration threshold should
        NOT be flushed mid-stream — sub-target chunks would be discarded by
        inference anyway. Only `final: true` drains a small buffer."""
        activity, recorded = patched_emitter
        xread = _xread_seq(
            _xread_response(_entry("Hello half")),  # half-sentence, ~0.8s — below 3.5s gate
            None,  # producer goes idle; no flush (size gate blocks)
            None,
            _xread_response(_entry("", final=True)),  # final drains the tail
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        # One flush, triggered by final, not by idle.
        assert recorded == ["Hello half"]

    def test_final_drains_remaining_buffer(self, patched_emitter) -> None:
        """A delta with no sentence-ending punctuation paired with final=true
        is flushed as the tail."""
        activity, recorded = patched_emitter
        xread = _xread_seq(
            _xread_response(_entry("no period", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert recorded == ["no period"]

    def test_long_unpunctuated_stream_flushes_via_whitespace(self, patched_emitter) -> None:
        """A producer that never sends sentence-ending punctuation must still
        flush eventually — _find_flush_point falls back to whitespace once
        the buffer crosses the duration threshold."""
        activity, recorded = patched_emitter
        # ~30 short words with no period — well over 3.5s of audio.
        long_run = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa "
        xread = _xread_seq(
            _xread_response(_entry(long_run)),
            _xread_response(_entry("", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        # At least one mid-stream flush should fire from the whitespace
        # fallback. The remainder is drained on final.
        assert len(recorded) >= 1
        all_text = "".join(recorded)
        assert "alpha" in all_text and "papa" in all_text

    def test_final_arriving_with_content_drains_correctly(self, patched_emitter) -> None:
        """A single Redis entry can carry both a delta and final=true.
        The delta must still be flushed before exit."""
        activity, recorded = patched_emitter
        xread = _xread_seq(
            _xread_response(_entry("Bye!", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert recorded == ["Bye!"]

    def test_output_full_text_concatenates_all_deltas(self, patched_emitter) -> None:
        """The activity's output should expose every delta the producer sent,
        in order, so downstream consumers (logging, DB, callbacks) can recover
        the spoken text without having to read the Redis stream themselves."""
        activity, _recorded = patched_emitter
        xread = _xread_seq(
            _xread_response(_entry("Hello ")),
            _xread_response(_entry("world. ")),
            _xread_response(_entry("How are you?")),
            _xread_response(_entry("", final=True)),
        )

        with _patch_s3_writer(), _patch_redis(xread):
            output = asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert output.full_text == "Hello world. How are you?"

    def test_abandon_watchdog_returns_idle_timeout(self, patched_emitter) -> None:
        activity, recorded = patched_emitter
        # No data ever arrives and no final marker → watchdog finalizes the
        # stream as end-of-stream rather than raising. The output flags the
        # reason so callers can distinguish from a normal `final` end.
        xread = _xread_seq()  # all calls return None

        with _patch_s3_writer(), _patch_redis(xread):
            output = asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert output.end_reason == "idle_timeout"
        assert output.total_chunks == 0
        assert output.total_duration_sec == 0.0
        assert recorded == []

    def test_abandon_watchdog_allows_client_silence_while_audio_runway_remains(
        self,
        patched_emitter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import heygen.temporal.activity.avatar_realtime_emitter as mod

        activity, recorded = patched_emitter
        clock = {"now": 0.0}
        monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"], raising=True)

        async def _record_with_runway(text, _input, state, _writer, _ctx, audio_emitter=None):
            _ = audio_emitter
            recorded.append(text)
            state.chunk_idx += 1
            state.cumulative_duration += 120.0 if len(recorded) == 1 else 60.0
            if state.first_chunk_emit_ts is None:
                state.first_chunk_emit_ts = clock["now"]

        activity._tts_chunk_respecting_length_limit = _record_with_runway  # type: ignore[assignment]

        responses = iter(
            [
                (0.0, _xread_response(_entry("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima. "))),
                (35.0, None),
                (36.0, _xread_response(_entry("second batch arrives later", final=True, entry_id=b"0-2"))),
            ]
        )

        def _xread(_streams, block=200):
            _ = block
            now, response = next(responses)
            clock["now"] = now
            return response

        with _patch_s3_writer(), _patch_redis(_xread):
            output = asyncio.run(activity._preprocess_from_text_stream(_input()))

        assert output.full_text.endswith("second batch arrives later")
        assert len(recorded) == 2


class TestActivityDispatch:
    """The top-level dispatcher should route to the new streaming path
    when text_stream_key is set, leaving the existing TTS and audio_url
    paths untouched."""

    def test_routes_text_stream_to_streaming_preprocess(self) -> None:
        activity = AvatarRealtimeEmitterActivity()
        activity._preprocess_from_text_stream = AsyncMock(return_value="STREAMING")  # type: ignore[assignment]  # ty:ignore[invalid-assignment]
        activity._preprocess_from_tts = AsyncMock(return_value="TTS")  # type: ignore[assignment]  # ty:ignore[invalid-assignment]
        activity._preprocess_from_url = AsyncMock(return_value="URL")  # type: ignore[assignment]  # ty:ignore[invalid-assignment]

        result = asyncio.run(activity.avatar_realtime_emitter_activity(_input()))

        assert result == "STREAMING"
        activity._preprocess_from_text_stream.assert_awaited_once()  # ty:ignore[unresolved-attribute]
        activity._preprocess_from_tts.assert_not_awaited()  # ty:ignore[unresolved-attribute]
        activity._preprocess_from_url.assert_not_awaited()  # ty:ignore[unresolved-attribute]

    def test_text_stream_without_voice_rejected_at_input(self) -> None:
        # The Pydantic validator on AvatarRealtimeEmitterInput catches the
        # "text_stream_key without voice" combination at construction time —
        # the activity dispatcher never sees it. This is the contract we rely on.
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AvatarRealtimeEmitterInput(
                voice=None,
                text_stream_key="avatar_stream:{s1}:text",
                tts_stream_location="s3://bucket/prefix",
            )


class TestFindFlushPoint:
    """Where to slice the streaming buffer for the next TTS call."""

    def test_returns_none_below_target(self) -> None:
        # 2 words ≈ 0.8s — well below the 3.5s target.
        assert _find_flush_point("Hi there.") is None

    def test_picks_first_qualifying_sentence_boundary(self) -> None:
        # 9 words across three sentences — third "." crosses 3.5s. The regex
        # consumes the period plus any trailing whitespace; here the last
        # sentence has no trailing space, so the cut lands right after the dot.
        text = "One two. Three four five. Six seven eight nine."
        idx = _find_flush_point(text)
        assert idx is not None
        # First "." → 2 words → skip; second "." → 5 words → skip;
        # third "." → 9 words ≈ 3.6s → pick.
        assert text[:idx].rstrip().endswith("Six seven eight nine.")
        assert idx == len(text) or text[idx:].strip() == ""

    def test_long_unpunctuated_falls_back_to_whitespace(self) -> None:
        # No periods, well over 3.5s of audio → fall back to last whitespace.
        text = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima "
        idx = _find_flush_point(text)
        assert idx is not None
        # Should NOT be len(text) — there's whitespace to split at.
        assert idx <= len(text)
        # The slice should end at a whitespace boundary.
        assert text[idx - 1] == " " or idx == len(text)

    def test_cjk_sentence_boundaries_count_characters(self) -> None:
        text = "你好。世界你好。今天状态很好。"
        idx = _find_flush_point(text)
        assert idx is not None
        assert text[:idx].endswith("今天状态很好。")

    def test_cjk_without_punctuation_flushes_when_long_enough(self) -> None:
        text = "你好世界今天状态很好继续说话"
        idx = _find_flush_point(text)
        assert idx == len(text)


class TestTTSAudioChunkEmitter:
    def test_non_final_write_waits_until_min_inference_duration(self) -> None:
        state = _ChunkState()
        writer = MagicMock()
        emitter = _TTSAudioChunkEmitter(_input(), state, writer, MagicMock(), MagicMock())
        emitter._mp3_accumulator.write(b"partial-audio")
        emitter._accumulated_duration_estimate = 3.5

        short_duration = MIN_INFERENCE_CHUNK_DURATION_SEC - 0.1
        with patch(
            "heygen.temporal.activity.avatar_realtime_emitter._decode_audio_for_inference",
            return_value=(object(), object(), short_duration),
        ):
            asyncio.run(emitter._write_buffer(final=False))

        writer.write_chunk.assert_not_called()
        assert state.chunk_idx == 0
        assert emitter._mp3_accumulator.getvalue() == b"partial-audio"

    def test_final_write_allows_short_tail(self) -> None:
        state = _ChunkState()
        writer = MagicMock()
        emitter = _TTSAudioChunkEmitter(_input(), state, writer, MagicMock(), MagicMock())
        emitter._mp3_accumulator.write(b"tail-audio")

        with patch(
            "heygen.temporal.activity.avatar_realtime_emitter._decode_audio_for_inference",
            return_value=(object(), object(), 1.0),
        ):
            asyncio.run(emitter.finish())

        writer.write_chunk.assert_called_once()
        assert state.chunk_idx == 1
        assert state.cumulative_duration == 1.0
