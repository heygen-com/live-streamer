"""Tests for the WordTimestampPublisher used by the avatar realtime emitter.

Covers the stream-relative time rebase (across multiple back-to-back TTS
requests), punctuation-as-own-event passthrough, and Redis XADD shape.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

from heygen.temporal.activity.avatar_realtime_emitter import _WordTimestampPublisher
from movio.model.word_with_timestamp import WordWithTimestamp


@pytest.fixture
def logger() -> logging.Logger:
    return logging.getLogger("test")


@pytest.fixture
def mock_redis():
    """Patch get_redis_cache so XADD/expire calls are observable."""
    cache = MagicMock()
    with patch("core.cache.base.get_redis_cache", return_value=cache):
        yield cache


class TestWordTimestampPublisher:
    def test_single_request_words_offset_from_zero(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words([WordWithTimestamp(word="Hello", start=0.0, end=0.5)])
        pub.end_request(request_audio_duration_sec=0.5)

        words = pub.all_words()
        assert words == [{"word": "Hello", "start": 0.0, "end": 0.5}]

    def test_second_request_words_offset_after_first(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # The second TTS request emits timestamps relative to its own audio
        # start. The publisher must add the prior request's duration before
        # emitting, so the SSE client sees a single monotonic timeline.
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)

        pub.start_request()
        pub.add_words([WordWithTimestamp(word="Hello", start=0.0, end=0.5)])
        pub.end_request(request_audio_duration_sec=0.5)

        pub.start_request()
        pub.add_words([WordWithTimestamp(word="world", start=0.0, end=0.4)])
        pub.end_request(request_audio_duration_sec=0.4)

        words = pub.all_words()
        # Use pytest.approx for the second word — 0.5 + 0.4 isn't exactly 0.9
        # in float math, but the value should be close enough that any client
        # downstream rendering this to ms would be off by a microsecond at
        # most.
        assert len(words) == 2
        assert words[0] == {"word": "Hello", "start": 0.0, "end": 0.5}
        assert words[1]["word"] == "world"
        assert words[1]["start"] == pytest.approx(0.5)
        assert words[1]["end"] == pytest.approx(0.9)

    def test_punctuation_passed_through_as_own_event(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # Per agreed semantics, punctuation arrives as its own word with its
        # own timing. The publisher does no merging — clients can filter if
        # they don't want them.
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="Hi", start=0.0, end=0.2),
                WordWithTimestamp(word=".", start=0.2, end=0.22),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.22)

        words = pub.all_words()
        assert [w["word"] for w in words] == ["Hi", "."]
        assert words[1]["start"] == pytest.approx(0.2)
        assert words[1]["end"] == pytest.approx(0.22)

    def test_xadd_payload_shape(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        pub = _WordTimestampPublisher(stream_id="abc", logger=logger)
        pub.start_request()
        pub.add_words([WordWithTimestamp(word="Hi", start=0.0, end=0.1)])

        assert mock_redis.xadd.call_count == 1
        args, kwargs = mock_redis.xadd.call_args
        assert args[0] == "avatar_stream:{abc}:words"
        fields = args[1]
        assert fields[b"word"] == b"Hi"
        # Wire-format float seconds — repr() round-trips losslessly via float().
        assert float(fields[b"start"]) == pytest.approx(0.0)
        assert float(fields[b"end"]) == pytest.approx(0.1)
        # Stream is capped + TTL'd so abandoned sessions self-clean.
        assert kwargs.get("approximate") is True
        mock_redis.expire.assert_called_once()

    def test_no_redis_when_stream_id_missing(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # Audio-URL sessions don't get a stream_id; the publisher should
        # still accumulate words for the S3 snapshot but skip Redis.
        pub = _WordTimestampPublisher(stream_id=None, logger=logger)
        pub.start_request()
        pub.add_words([WordWithTimestamp(word="Hi", start=0.0, end=0.1)])

        assert pub.all_words() == [{"word": "Hi", "start": 0.0, "end": pytest.approx(0.1)}]
        mock_redis.xadd.assert_not_called()

    def test_redis_failure_does_not_break_accumulation(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # Word timestamps are auxiliary — a Redis outage must not break the
        # avatar streaming workflow. After one failure we stop trying.
        mock_redis.xadd.side_effect = RuntimeError("redis down")

        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="Hi", start=0.0, end=0.1),
                WordWithTimestamp(word="there", start=0.1, end=0.3),
            ]
        )

        # Both words still accumulated; only one XADD attempted before
        # giving up.
        assert len(pub.all_words()) == 2
        assert mock_redis.xadd.call_count == 1

    def test_empty_word_list_is_noop(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(None)
        pub.add_words([])
        pub.end_request(request_audio_duration_sec=0.0)

        assert pub.all_words() == []
        mock_redis.xadd.assert_not_called()


class TestSsmlBoundaryFiltering:
    """ElevenLabs emits `<start>` and `<end>` SSML markers per TTS request.

    Across a multi-request session those would surface to clients as noise
    bracketing every internal request boundary. We keep only the very first
    `<start>` and the very last `<end>` of the session — everything in
    between is dropped.
    """

    def test_single_request_keeps_bracketing_start_and_end(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="Hello", start=0.0, end=0.5),
                WordWithTimestamp(word="<end>", start=0.5, end=0.5),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.5)
        pub.flush_final()

        assert [w["word"] for w in pub.all_words()] == ["<start>", "Hello", "<end>"]

    def test_internal_boundaries_dropped_across_requests(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)

        # Request 1: produces leading <start>, real word, trailing <end>.
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="Hello", start=0.0, end=0.5),
                WordWithTimestamp(word="<end>", start=0.5, end=0.5),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.5)

        # Request 2: another pair of boundary markers around a real word.
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="world", start=0.0, end=0.4),
                WordWithTimestamp(word="<end>", start=0.4, end=0.4),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.4)

        # No flush_final yet — trailing <end> is still buffered, not yet
        # emitted. The internal <start>/<end> from request 1 and the leading
        # <start> from request 2 are dropped.
        assert [w["word"] for w in pub.all_words()] == ["<start>", "Hello", "world"]

        pub.flush_final()
        # Final flush releases the trailing <end> (from request 2).
        assert [w["word"] for w in pub.all_words()] == ["<start>", "Hello", "world", "<end>"]

    def test_flush_final_with_no_buffered_end_is_noop(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # If the session ends without an `<end>` marker from TTS (e.g.,
        # audio-only path produces no words at all), flush_final does nothing.
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words([WordWithTimestamp(word="Hello", start=0.0, end=0.5)])
        pub.end_request(request_audio_duration_sec=0.5)
        pub.flush_final()

        assert [w["word"] for w in pub.all_words()] == ["Hello"]

    def test_unknown_ssml_marker_dropped(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # Anything matching `<...>` is treated as an SSML control token. We
        # don't pass these through to clients — even if a future ElevenLabs
        # update adds a new marker shape we haven't explicitly handled.
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="Hi", start=0.0, end=0.2),
                WordWithTimestamp(word="<break time='200ms'/>", start=0.2, end=0.2),
                WordWithTimestamp(word="there", start=0.4, end=0.6),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.6)
        pub.flush_final()

        assert [w["word"] for w in pub.all_words()] == ["<start>", "Hi", "there"]

    def test_xadd_only_called_for_emitted_words(self, logger: logging.Logger, mock_redis: MagicMock) -> None:
        # Internal boundary markers shouldn't generate Redis writes either —
        # the SSE consumer would otherwise see them.
        pub = _WordTimestampPublisher(stream_id="s1", logger=logger)
        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="Hello", start=0.0, end=0.5),
                WordWithTimestamp(word="<end>", start=0.5, end=0.5),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.5)

        pub.start_request()
        pub.add_words(
            [
                WordWithTimestamp(word="<start>", start=0.0, end=0.0),
                WordWithTimestamp(word="world", start=0.0, end=0.4),
                WordWithTimestamp(word="<end>", start=0.4, end=0.4),
            ]
        )
        pub.end_request(request_audio_duration_sec=0.4)
        pub.flush_final()

        # Expect XADDs for: <start>, Hello, world, <end> — i.e. 4 emits.
        # The internal <end> from req 1 and <start> from req 2 are filtered.
        assert mock_redis.xadd.call_count == 4
        published_words = [call.args[1][b"word"].decode() for call in mock_redis.xadd.call_args_list]
        assert published_words == ["<start>", "Hello", "world", "<end>"]
