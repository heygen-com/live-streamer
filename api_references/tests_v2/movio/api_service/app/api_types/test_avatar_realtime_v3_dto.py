"""Tests for Avatar Streaming V3 DTOs."""

import pytest
from pydantic import ValidationError

from movio.api_service.app.api_types.asset_input import AssetBase64, AssetId, AssetUrl
from movio.api_service.app.api_types.avatar_realtime_v3_dto import (
    AppendTextDeltaRequest,
    AppendTextDeltaResponse,
    AvatarRealtimeStatusResponse,
    CreateAvatarRealtimeAudio,
    CreateAvatarRealtimeRequestBody,
    CreateAvatarRealtimeResponse,
    CreateAvatarRealtimeTextStream,
    CreateAvatarRealtimeTTS,
)


class TestCreateAvatarRealtimeTTS:
    def test_valid_tts_request(self) -> None:
        req = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello world", voice_id="voice_abc")
        assert req.avatar_id == "av_123"
        assert req.text == "Hello world"
        assert req.voice_id == "voice_abc"

    def test_empty_text_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="", voice_id="voice_abc")

    def test_missing_voice_id_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello")  # type: ignore[call-arg]

    def test_extra_fields_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            CreateAvatarRealtimeTTS(**{"type": "tts", "avatar_id": "av_123", "text": "Hello", "voice_id": "v1", "unknown": "x"})  # type: ignore[misc]  # ty:ignore[invalid-argument-type]


class TestCreateAvatarRealtimeAudio:
    def test_valid_audio_url_request(self) -> None:
        req = CreateAvatarRealtimeAudio(type="audio", avatar_id="av_123", audio=AssetUrl(type="url", url="https://example.com/audio.mp3"))
        assert req.avatar_id == "av_123"
        assert req.audio.url == "https://example.com/audio.mp3"  # type: ignore[union-attr]  # ty:ignore[unresolved-attribute]

    def test_valid_audio_asset_id_request(self) -> None:
        req = CreateAvatarRealtimeAudio(type="audio", avatar_id="av_123", audio=AssetId(type="asset_id", asset_id="asset_abc"))
        assert req.audio.asset_id == "asset_abc"  # type: ignore[union-attr]  # ty:ignore[unresolved-attribute]

    def test_valid_audio_base64_request(self) -> None:
        req = CreateAvatarRealtimeAudio(type="audio", avatar_id="av_123", audio=AssetBase64(type="base64", media_type="audio/mpeg", data="AAAA"))
        assert req.audio.media_type == "audio/mpeg"  # type: ignore[union-attr]  # ty:ignore[unresolved-attribute]

    def test_extra_fields_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            CreateAvatarRealtimeAudio(
                **{"type": "audio", "avatar_id": "av_123", "audio": {"type": "url", "url": "https://example.com/a.mp3"}, "extra": "x"}  # type: ignore[misc]  # ty:ignore[invalid-argument-type]
            )


class TestCreateAvatarRealtimeTextStream:
    def test_valid_text_stream_request(self) -> None:
        req = CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="voice_abc", text="Hello")
        assert req.avatar_id == "av_123"
        assert req.voice_id == "voice_abc"
        assert req.text == "Hello"

    def test_missing_voice_id_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", text="Hello")  # type: ignore[call-arg]

    def test_missing_text_rejected(self) -> None:
        # text_stream sessions must seed an initial non-empty text so the avatar
        # has something to start speaking before the producer sends more deltas.
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="v1")  # type: ignore[call-arg]

    def test_empty_text_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="v1", text="")

    def test_extra_fields_rejected(self) -> None:
        payload = {"type": "text_stream", "avatar_id": "av_123", "voice_id": "v1", "text": "Hello", "unknown": "x"}
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            CreateAvatarRealtimeTextStream(**payload)  # type: ignore[arg-type]  # ty:ignore[invalid-argument-type]


class TestCreateAvatarRealtimeRequestBody:
    def test_discriminates_tts(self) -> None:
        body = CreateAvatarRealtimeRequestBody.model_validate({"type": "tts", "avatar_id": "av_123", "text": "Hello", "voice_id": "v1"})
        assert isinstance(body.root, CreateAvatarRealtimeTTS)

    def test_discriminates_audio(self) -> None:
        body = CreateAvatarRealtimeRequestBody.model_validate(
            {"type": "audio", "avatar_id": "av_123", "audio": {"type": "url", "url": "https://example.com/a.mp3"}}
        )
        assert isinstance(body.root, CreateAvatarRealtimeAudio)

    def test_discriminates_text_stream(self) -> None:
        body = CreateAvatarRealtimeRequestBody.model_validate({"type": "text_stream", "avatar_id": "av_123", "voice_id": "v1", "text": "Hello"})
        assert isinstance(body.root, CreateAvatarRealtimeTextStream)

    def test_invalid_type_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CreateAvatarRealtimeRequestBody.model_validate({"type": "invalid", "avatar_id": "av_123"})


class TestCreateAvatarRealtimeResponse:
    def test_response_fields(self) -> None:
        resp = CreateAvatarRealtimeResponse(stream_id="stream_abc")
        assert resp.stream_id == "stream_abc"


class TestAvatarRealtimeStatusResponse:
    def test_streaming_with_hls_url(self) -> None:
        resp = AvatarRealtimeStatusResponse(stream_id="s1", status="streaming", hls_url="https://kvs.example.com/hls")
        assert resp.status == "streaming"
        assert resp.hls_url == "https://kvs.example.com/hls"
        assert resp.error_message is None

    def test_pending_without_hls_url(self) -> None:
        resp = AvatarRealtimeStatusResponse(stream_id="s1", status="pending")
        assert resp.status == "pending"
        assert resp.hls_url is None

    def test_error_with_message(self) -> None:
        resp = AvatarRealtimeStatusResponse(stream_id="s1", status="error", error_message="Something went wrong")
        assert resp.status == "error"
        assert resp.error_message == "Something went wrong"

    def test_invalid_status_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AvatarRealtimeStatusResponse(stream_id="s1", status="unknown")  # ty:ignore[invalid-argument-type]

    def test_exclude_none_omits_optional_fields(self) -> None:
        resp = AvatarRealtimeStatusResponse(stream_id="s1", status="pending")
        dumped = resp.model_dump(exclude_none=True)
        assert "hls_url" not in dumped
        assert "error_message" not in dumped
        assert "end_reason" not in dumped
        assert dumped == {"stream_id": "s1", "status": "pending"}

    def test_completed_with_end_reason(self) -> None:
        resp = AvatarRealtimeStatusResponse(stream_id="s1", status="completed", end_reason="idle_timeout")
        assert resp.status == "completed"
        assert resp.end_reason == "idle_timeout"


class TestAppendTextDeltaRequest:
    def test_minimal_valid(self) -> None:
        req = AppendTextDeltaRequest(delta="Hello ")
        assert req.delta == "Hello "
        assert req.final is False

    def test_with_final(self) -> None:
        req = AppendTextDeltaRequest(delta="world.", final=True)
        assert req.final is True

    def test_empty_delta_allowed_when_final(self) -> None:
        # Allow empty delta so clients can send a pure end-of-input marker.
        req = AppendTextDeltaRequest(delta="", final=True)
        assert req.delta == ""
        assert req.final is True

    def test_empty_delta_rejected_when_not_final(self) -> None:
        # Empty deltas otherwise are no-ops that just keep the stream alive
        # without producing content — reject them.
        with pytest.raises(ValidationError, match="non-empty"):
            AppendTextDeltaRequest(delta="", final=False)

    def test_extra_fields_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            AppendTextDeltaRequest(**{"delta": "x", "unknown": "y"})  # type: ignore[misc]  # ty:ignore[invalid-argument-type]

    def test_seq_field_removed(self) -> None:
        # seq was speculative idempotency that we never used — verify it's gone.
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            AppendTextDeltaRequest(**{"delta": "x", "seq": 0})  # type: ignore[misc]  # ty:ignore[invalid-argument-type]


class TestAppendTextDeltaResponse:
    def test_response_fields(self) -> None:
        resp = AppendTextDeltaResponse(buffered_bytes=42)
        assert resp.ok is True
        assert resp.buffered_bytes == 42
