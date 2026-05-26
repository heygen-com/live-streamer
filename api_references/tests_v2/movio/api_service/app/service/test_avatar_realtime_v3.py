"""Tests for Avatar Streaming V3 service layer."""

import logging
from http import HTTPStatus
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from core.common.common import APIStatusCode
from movio.api_service.app.api_types.asset_input import AssetUrl
from movio.api_service.app.api_types.avatar_realtime_v3_dto import CreateAvatarRealtimeAudio, CreateAvatarRealtimeTextStream, CreateAvatarRealtimeTTS
from movio.api_service.app.service.avatar_realtime_v3 import (
    _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS,
    _DEFAULT_MAX_CONCURRENT_PER_SPACE,
    _DEFAULT_MAX_SESSION_DURATION_SEC,
    _check_global_concurrency_limit,
    _check_per_space_concurrency_limit,
    _get_max_concurrent_streams,
    _RealtimeRuntimeConfig,
    _resolve_realtime_runtime_config,
    append_avatar_realtime_text_delta,
    create_avatar_realtime_session,
    get_avatar_realtime_session,
)
from movio.common.exceptions import MovioException

_POSTHOG_PATH = "movio.api_service.app.service.avatar_realtime_v3.get_posthog_client"
_HAS_ENOUGH_QUOTA_PATH = "movio.api_service.app.service.avatar_realtime_v3.has_enough_quota"
_SESSION_SCOPE_PATH = "movio.api_service.app.service.avatar_realtime_v3.session_scope"
_CONCURRENCY_CHECK_PATH = "movio.api_service.app.service.avatar_realtime_v3._check_global_concurrency_limit"
_PER_SPACE_CONCURRENCY_CHECK_PATH = "movio.api_service.app.service.avatar_realtime_v3._check_per_space_concurrency_limit"


def _posthog_enabled() -> MagicMock:
    m = MagicMock()
    m.return_value.get_enabled.return_value = True
    return m


def _posthog_disabled() -> MagicMock:
    m = MagicMock()
    m.return_value.get_enabled.return_value = False
    return m


def _mock_session_scope() -> MagicMock:
    m = MagicMock()
    m.return_value.__enter__ = MagicMock()
    m.return_value.__exit__ = MagicMock(return_value=False)
    return m


class TestCreateAvatarRealtimeSession:
    @patch(_POSTHOG_PATH, new_callable=_posthog_disabled)
    def test_returns_404_when_feature_flag_disabled(self, _mock_posthog: MagicMock) -> None:
        body = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello", voice_id="v1")
        with pytest.raises(MovioException) as exc_info:
            create_avatar_realtime_session("user1", "space1", body)
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    @patch("movio.api_service.app.service.avatar_realtime_v3.create_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3.get_space_tier", return_value=MagicMock(value="free"))
    @patch("movio.api_service.app.service.avatar_realtime_v3.generate_uuid_id", return_value="stream_001")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(True, 100))
    @patch("movio.api_service.app.service.avatar_realtime_v3._create_pacific_video_record")
    def test_creates_workflow_with_tts(
        self,
        mock_create_pv: MagicMock,
        mock_has_quota: MagicMock,
        mock_uuid: MagicMock,
        mock_tier: MagicMock,
        mock_create_wf: MagicMock,
        mock_lookup: MagicMock,
        _mock_concurrency: MagicMock,
        _mock_per_space_concurrency: MagicMock,
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("movio.api_service.app.service.avatar_realtime_v3.VoiceDao", mock_voice_dao):
            with patch("movio.api_service.app.service.avatar_realtime_v3.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello world", voice_id="voice_abc")
                result = create_avatar_realtime_session("user1", "space1", body)

        assert result == "stream_001"
        mock_create_wf.assert_called_once()
        wf_input = mock_create_wf.call_args.kwargs["input"]
        assert wf_input.text == "Hello world"
        assert wf_input.voice.voice_id == "voice_abc"
        assert wf_input.source_image_url == "https://s3.example.com/photo.png"
        assert wf_input.stream_id == "stream_001"
        assert wf_input.video_id == "stream_001"
        assert mock_create_wf.call_args.kwargs["workflow_id"] == "stream_001"
        mock_create_pv.assert_called_once_with("stream_001", "user1", "space1", 1920, 1080)

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    @patch("movio.api_service.app.service.avatar_realtime_v3.create_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3.get_space_tier", return_value=MagicMock(value="free"))
    @patch("movio.api_service.app.service.avatar_realtime_v3.generate_uuid_id", return_value="stream_002")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(True, 100))
    @patch("movio.api_service.app.service.avatar_realtime_v3._create_pacific_video_record")
    def test_creates_workflow_with_audio_url(
        self,
        mock_create_pv: MagicMock,
        mock_has_quota: MagicMock,
        mock_uuid: MagicMock,
        mock_tier: MagicMock,
        mock_create_wf: MagicMock,
        mock_lookup: MagicMock,
        _mock_concurrency: MagicMock,
        _mock_per_space_concurrency: MagicMock,
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        body = CreateAvatarRealtimeAudio(type="audio", avatar_id="av_123", audio=AssetUrl(type="url", url="https://example.com/audio.mp3"))
        result = create_avatar_realtime_session("user1", "space1", body)

        assert result == "stream_002"
        mock_create_wf.assert_called_once()
        wf_input = mock_create_wf.call_args.kwargs["input"]
        assert wf_input.audio_url == "https://example.com/audio.mp3"
        assert wf_input.text is None
        assert wf_input.voice is None
        assert wf_input.video_id == "stream_002"

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    def test_rejects_video_avatar(
        self, mock_lookup: MagicMock, _mock_concurrency: MagicMock, _mock_per_space_concurrency: MagicMock, _mock_posthog: MagicMock
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.VIDEO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/video.mp4"),
        )

        body = CreateAvatarRealtimeAudio(type="audio", avatar_id="av_123", audio=AssetUrl(type="url", url="https://example.com/audio.mp3"))
        with pytest.raises(MovioException) as exc_info:
            create_avatar_realtime_session("user1", "space1", body)
        assert exc_info.value.http_status == HTTPStatus.BAD_REQUEST
        assert exc_info.value.msg == "Streaming is only supported for photo avatars."

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    def test_rejects_unknown_voice_id(
        self, mock_lookup: MagicMock, _mock_concurrency: MagicMock, _mock_per_space_concurrency: MagicMock, _mock_posthog: MagicMock
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = None

        with patch("movio.api_service.app.service.avatar_realtime_v3.VoiceDao", mock_voice_dao):
            with patch("movio.api_service.app.service.avatar_realtime_v3.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello", voice_id="nonexistent")
                with pytest.raises(MovioException) as exc_info:
                    create_avatar_realtime_session("user1", "space1", body)
                assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    @patch("movio.api_service.app.service.avatar_realtime_v3.create_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3.get_space_tier", return_value=MagicMock(value="free"))
    @patch("movio.api_service.app.service.avatar_realtime_v3.generate_uuid_id", return_value="stream_text_001")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(True, 100))
    @patch("movio.api_service.app.service.avatar_realtime_v3._create_pacific_video_record")
    @patch("movio.api_service.app.service.avatar_realtime_v3.register_session")
    @patch("movio.api_service.app.service.avatar_realtime_v3.append_delta")
    def test_creates_workflow_with_text_stream(
        self,
        mock_append: MagicMock,
        mock_register: MagicMock,
        mock_create_pv: MagicMock,
        mock_has_quota: MagicMock,
        mock_uuid: MagicMock,
        mock_tier: MagicMock,
        mock_create_wf: MagicMock,
        mock_lookup: MagicMock,
        _mock_concurrency: MagicMock,
        _mock_per_space_concurrency: MagicMock,
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("movio.api_service.app.service.avatar_realtime_v3.VoiceDao", mock_voice_dao):
            with patch("movio.api_service.app.service.avatar_realtime_v3.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="voice_abc", text="Hello world.")
                result = create_avatar_realtime_session("user1", "space1", body)

        assert result == "stream_text_001"
        mock_create_wf.assert_called_once()
        wf_input = mock_create_wf.call_args.kwargs["input"]
        assert wf_input.text is None
        assert wf_input.audio_url is None
        assert wf_input.voice.voice_id == "voice_abc"
        # stream_key uses {stream_id} hash tag for Redis cluster slot routing
        assert wf_input.text_stream_key == "avatar_stream:{stream_text_001}:text"
        assert wf_input.stream_id == "stream_text_001"
        mock_register.assert_called_once_with("stream_text_001", "space1")
        mock_append.assert_called_once_with("stream_text_001", "Hello world.", final=False)

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    def test_text_stream_rejects_unknown_voice_id(self, mock_lookup: MagicMock, _mock_posthog: MagicMock) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = None

        with patch("movio.api_service.app.service.avatar_realtime_v3.VoiceDao", mock_voice_dao):
            with patch("movio.api_service.app.service.avatar_realtime_v3.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="nonexistent", text="Hello.")
                with pytest.raises(MovioException) as exc_info:
                    create_avatar_realtime_session("user1", "space1", body)
                assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_PER_SPACE_CONCURRENCY_CHECK_PATH)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.avatar_realtime_v3.lookup_avatar")
    @patch("movio.api_service.app.service.avatar_realtime_v3.get_space_tier", return_value=MagicMock(value="free"))
    @patch("movio.api_service.app.service.avatar_realtime_v3.generate_uuid_id", return_value="stream_003")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(False, 2))
    def test_rejects_when_insufficient_quota(
        self,
        mock_has_quota: MagicMock,
        mock_uuid: MagicMock,
        mock_tier: MagicMock,
        mock_lookup: MagicMock,
        _mock_concurrency: MagicMock,
        _mock_per_space_concurrency: MagicMock,
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("movio.api_service.app.service.avatar_realtime_v3.VoiceDao", mock_voice_dao):
            with patch("movio.api_service.app.service.avatar_realtime_v3.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello", voice_id="voice_abc")
                with pytest.raises(MovioException) as exc_info:
                    create_avatar_realtime_session("user1", "space1", body)
                assert exc_info.value.http_status == HTTPStatus.PAYMENT_REQUIRED


def _mock_workflow(
    space_id: str = "space1",
    execution_status: int = 1,
    result_message: Optional[str] = None,
    output: Optional[MagicMock] = None,
) -> MagicMock:
    """Helper to build a mock Workflow object."""
    from heygen.services.workflow_service.schemas.common import ExecutionStatus

    wf = MagicMock()
    wf.space_id = space_id
    wf.execution_status = ExecutionStatus(execution_status)
    wf.result_message = result_message
    wf.output = output
    return wf


class TestGetAvatarRealtimeSession:
    @patch("movio.api_service.app.service.avatar_realtime_v3.AmazonKVSClient")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_returns_streaming_when_kvs_has_stream(self, mock_wf_svc_cls: MagicMock, mock_kvs_cls: MagicMock) -> None:
        # RUNNING workflow + KVS ready → active streaming.
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        mock_kvs_cls.return_value.get_hls_streaming_session_url.return_value = "https://kvs.example.com/hls/stream_001"

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "streaming"
        assert result.hls_url == "https://kvs.example.com/hls/stream_001"

    @patch("movio.api_service.app.service.avatar_realtime_v3.AmazonKVSClient")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_rewrites_kvs_origin_to_stream_proxy(self, mock_wf_svc_cls: MagicMock, mock_kvs_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        kvs_url = "https://b-54c7cb80.kinesisvideo.us-east-2.amazonaws.com/hls/v1/getHLSMasterPlaylist.m3u8?SessionToken=abc123"
        mock_kvs_cls.return_value.get_hls_streaming_session_url.return_value = kvs_url

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "streaming"
        assert result.hls_url is not None
        assert result.hls_url.startswith("https://stream.heygen.com/")
        assert "SessionToken=abc123" in result.hls_url
        assert "kinesisvideo" not in result.hls_url

    @patch("movio.api_service.app.service.avatar_realtime_v3.AmazonKVSClient")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_returns_pending_when_kvs_not_ready_and_workflow_running(self, mock_wf_svc_cls: MagicMock, mock_kvs_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        mock_kvs_cls.return_value.get_hls_streaming_session_url.side_effect = Exception("stream not found")

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "pending"
        assert result.hls_url is None

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_returns_error_when_workflow_failed(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=3, result_message="GPU OOM")

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "error"
        assert result.error_message == "GPU OOM"

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_returns_completed_when_workflow_done_with_idle_timeout(self, mock_wf_svc_cls: MagicMock) -> None:
        output = MagicMock()
        output.model_dump.return_value = {"end_reason": "idle_timeout", "duration": 12.0}
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=2, output=output)

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "completed"
        assert result.end_reason == "idle_timeout"
        assert result.hls_url is None

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_returns_completed_without_end_reason_when_output_missing(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=2, output=None)

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "completed"
        assert result.end_reason is None

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_raises_not_found_for_unknown_stream(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = None

        with pytest.raises(MovioException) as exc_info:
            get_avatar_realtime_session("nonexistent", "user1", "space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_raises_not_found_for_wrong_space(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="other_space", execution_status=2)

        with pytest.raises(MovioException) as exc_info:
            get_avatar_realtime_session("stream_001", "user1", "space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("movio.api_service.app.service.avatar_realtime_v3.AmazonKVSClient")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_logs_hls_url_with_stream_id_when_streaming(
        self,
        mock_wf_svc_cls: MagicMock,
        mock_kvs_cls: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        mock_kvs_cls.return_value.get_hls_streaming_session_url.return_value = "https://kvs.example.com/hls/stream_001"

        with caplog.at_level(logging.INFO, logger="movio.api_service.app.service.avatar_realtime_v3"):
            get_avatar_realtime_session("stream_001", "user1", "space1")

        hls_records = [r for r in caplog.records if r.message == "avatar_stream.hls_returned"]
        assert len(hls_records) == 1
        assert hls_records[0].stream_id == "stream_001"
        assert hls_records[0].hls_url == "https://kvs.example.com/hls/stream_001"


_NACOS_CLIENT_PATH = "movio.api_service.app.service.avatar_realtime_v3.get_nacos_client"
_COUNT_RUNNING_PATH = "movio.api_service.app.service.avatar_realtime_v3._count_running_avatar_realtime_workflows"


class TestGlobalConcurrencyLimit:
    def test_default_used_when_nacos_returns_none(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_int.return_value = None
            assert _get_max_concurrent_streams() == _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS

    def test_default_used_when_nacos_returns_zero(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_int.return_value = 0
            assert _get_max_concurrent_streams() == _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS

    def test_default_used_when_nacos_raises(self) -> None:
        with patch(_NACOS_CLIENT_PATH, side_effect=RuntimeError("nacos unreachable")):
            assert _get_max_concurrent_streams() == _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS

    def test_configured_value_used_when_positive(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_int.return_value = 50
            assert _get_max_concurrent_streams() == 50

    def test_passes_through_when_below_limit(self, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos, patch(_COUNT_RUNNING_PATH, return_value=10):
            mock_nacos.return_value.get_int.return_value = 100
            with caplog.at_level(logging.INFO, logger="movio.api_service.app.service.avatar_realtime_v3"):
                _check_global_concurrency_limit()  # no raise

        records = [r for r in caplog.records if r.message == "avatar_stream.concurrency_check"]
        assert len(records) == 1
        assert records[0].running == 10
        assert records[0].limit == 100
        assert records[0].rejected is False

    def test_raises_429_when_at_or_above_limit(self, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos, patch(_COUNT_RUNNING_PATH, return_value=200):
            mock_nacos.return_value.get_int.return_value = 200
            with caplog.at_level(logging.INFO, logger="movio.api_service.app.service.avatar_realtime_v3"):
                with pytest.raises(MovioException) as exc_info:
                    _check_global_concurrency_limit()

        assert exc_info.value.http_status == HTTPStatus.TOO_MANY_REQUESTS
        assert exc_info.value.api_status == APIStatusCode.MOVIO_API_EXCEED_RATE_LIMIT

        records = [r for r in caplog.records if r.message == "avatar_stream.concurrency_check"]
        assert len(records) == 1
        assert records[0].rejected is True

    def test_fail_open_when_temporal_query_raises(self, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos, patch(_COUNT_RUNNING_PATH, side_effect=TimeoutError("temporal slow")):
            mock_nacos.return_value.get_int.return_value = 100
            with caplog.at_level(logging.WARNING, logger="movio.api_service.app.service.avatar_realtime_v3"):
                _check_global_concurrency_limit()  # no raise — fail open

        warnings = [r for r in caplog.records if r.message == "avatar_stream.concurrency_check_failed_fail_open"]
        assert len(warnings) == 1
        assert warnings[0].limit == 100


_COUNT_RUNNING_PER_SPACE_PATH = "movio.api_service.app.service.avatar_realtime_v3._count_running_avatar_realtime_workflows_for_space"


def _runtime_cfg(
    max_session_time_sec: int = 3600,
    idle_timeout_sec: int = 30,
    use_dedicated_queue: bool = False,
    max_concurrent_per_space: int = 5,
) -> _RealtimeRuntimeConfig:
    return _RealtimeRuntimeConfig(
        max_session_time_sec=max_session_time_sec,
        idle_timeout_sec=idle_timeout_sec,
        use_dedicated_queue=use_dedicated_queue,
        max_concurrent_per_space=max_concurrent_per_space,
    )


class TestCheckPerSpaceConcurrencyLimit:
    """The check now takes a pre-resolved `_RealtimeRuntimeConfig` so the
    create flow only hits Nacos once. Tests exercise the count → limit
    comparison directly, with the limit injected via the cfg."""

    def test_passes_through_when_below_limit(self, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_COUNT_RUNNING_PER_SPACE_PATH, return_value=2):
            with caplog.at_level(logging.INFO, logger="movio.api_service.app.service.avatar_realtime_v3"):
                _check_per_space_concurrency_limit("pro", "s1", _runtime_cfg(max_concurrent_per_space=5))  # no raise

        records = [r for r in caplog.records if r.message == "avatar_stream.per_space_concurrency_check"]
        assert len(records) == 1
        assert records[0].running == 2
        assert records[0].limit == 5
        assert records[0].space_id == "s1"
        assert records[0].rejected is False

    def test_raises_429_when_at_or_above_limit(self) -> None:
        with patch(_COUNT_RUNNING_PER_SPACE_PATH, return_value=5):
            with pytest.raises(MovioException) as exc_info:
                _check_per_space_concurrency_limit("pro", "s1", _runtime_cfg(max_concurrent_per_space=5))

        assert exc_info.value.http_status == HTTPStatus.TOO_MANY_REQUESTS
        assert exc_info.value.api_status == APIStatusCode.MOVIO_API_EXCEED_RATE_LIMIT
        # Message identifies this as workspace-scoped, not global, so callers
        # can give the user actionable feedback ("close an existing session").
        assert "workspace" in exc_info.value.msg

    def test_fail_open_when_temporal_query_raises(self, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_COUNT_RUNNING_PER_SPACE_PATH, side_effect=TimeoutError("temporal slow")):
            with caplog.at_level(logging.WARNING, logger="movio.api_service.app.service.avatar_realtime_v3"):
                _check_per_space_concurrency_limit("pro", "s1", _runtime_cfg(max_concurrent_per_space=5))

        warnings = [r for r in caplog.records if r.message == "avatar_stream.per_space_concurrency_check_failed_fail_open"]
        assert len(warnings) == 1
        assert warnings[0].space_id == "s1"


class TestResolveRealtimeRuntimeConfig:
    """Consolidated Nacos blob covers idle_timeout_sec + use_dedicated_queue
    + max_concurrent_per_space. Per-field resolution priority: spaces > tiers
    > default > hardcoded. Hardcoded defaults: idle = 1 day,
    use_dedicated_queue = False, max_concurrent_per_space = 3."""

    def test_default_when_nacos_returns_none(self) -> None:
        from heygen.temporal.model.avatar_realtime import DEFAULT_IDLE_TIMEOUT_SEC

        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = None
            cfg = _resolve_realtime_runtime_config(tier="pro", space_id="s1")
            assert cfg.idle_timeout_sec == DEFAULT_IDLE_TIMEOUT_SEC
            assert cfg.use_dedicated_queue is False
            assert cfg.max_concurrent_per_space == _DEFAULT_MAX_CONCURRENT_PER_SPACE

    def test_default_idle_timeout_constant(self) -> None:
        # Hardcoded fallback contract — locked-in. 30s catches "client
        # crashed mid-session" quickly; bursty LLM clients loosen via Nacos.
        from heygen.temporal.model.avatar_realtime import DEFAULT_IDLE_TIMEOUT_SEC

        assert DEFAULT_IDLE_TIMEOUT_SEC == 30

    def test_per_field_resolution_with_inheritance(self) -> None:
        # Space overrides idle but inherits use_dedicated_queue + max_concurrent
        # from the tier layer.
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"idle_timeout_sec": 86400, "use_dedicated_queue": False, "max_concurrent_per_space": 3},
                "tiers": {"enterprise": {"use_dedicated_queue": True, "max_concurrent_per_space": 20}},
                "spaces": {"vip_space": {"idle_timeout_sec": 300}},
            }
            cfg = _resolve_realtime_runtime_config(tier="enterprise", space_id="vip_space")
            assert cfg.idle_timeout_sec == 300  # from space layer
            assert cfg.use_dedicated_queue is True  # inherited from tier
            assert cfg.max_concurrent_per_space == 20  # inherited from tier

    def test_tier_falls_through_to_default_for_unset_fields(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"idle_timeout_sec": 86400, "use_dedicated_queue": False, "max_concurrent_per_space": 3},
                "tiers": {"free": {"idle_timeout_sec": 60, "max_concurrent_per_space": 1}},
            }
            cfg = _resolve_realtime_runtime_config(tier="free", space_id="unknown")
            assert cfg.idle_timeout_sec == 60
            assert cfg.use_dedicated_queue is False
            assert cfg.max_concurrent_per_space == 1

    def test_malformed_layers_are_skipped(self) -> None:
        # A non-dict layer (e.g. someone shoved a number in) is ignored;
        # resolution falls through to the next layer.
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"idle_timeout_sec": 86400, "max_concurrent_per_space": 7},
                "tiers": {"free": "bogus"},
                "spaces": {"s1": 42},
            }
            cfg = _resolve_realtime_runtime_config(tier="free", space_id="s1")
            assert cfg.idle_timeout_sec == 86400
            assert cfg.max_concurrent_per_space == 7

    def test_invalid_field_values_fall_through(self) -> None:
        # Positive-int fields must be int > 0; bool fields must be bool.
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"idle_timeout_sec": 86400, "use_dedicated_queue": True, "max_concurrent_per_space": 5},
                "tiers": {
                    "free": {"idle_timeout_sec": -1, "use_dedicated_queue": "yes please", "max_concurrent_per_space": 0},
                },
                "spaces": {"s1": {"idle_timeout_sec": "not a number"}},
            }
            cfg = _resolve_realtime_runtime_config(tier="free", space_id="s1")
            assert cfg.idle_timeout_sec == 86400
            assert cfg.use_dedicated_queue is True  # "yes please" is not bool → falls through
            assert cfg.max_concurrent_per_space == 5

    def test_fail_open_on_nacos_error(self) -> None:
        from heygen.temporal.model.avatar_realtime import DEFAULT_IDLE_TIMEOUT_SEC

        with patch(_NACOS_CLIENT_PATH, side_effect=RuntimeError("nacos down")):
            cfg = _resolve_realtime_runtime_config(tier="pro", space_id="s1")
            assert cfg.idle_timeout_sec == DEFAULT_IDLE_TIMEOUT_SEC
            assert cfg.use_dedicated_queue is False
            assert cfg.max_concurrent_per_space == _DEFAULT_MAX_CONCURRENT_PER_SPACE


class TestCancelAvatarRealtimeSession:
    """Cancel writes the same `complete.json` abort sentinel the workflow
    writes on failure, then asks the workflow_service to cancel the
    workflow. Idempotent on terminal sessions, 404 on cross-space."""

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_raises_not_found_for_unknown_session(self, mock_wf_svc_cls: MagicMock) -> None:
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        mock_wf_svc_cls.return_value.get_workflow.return_value = None
        with pytest.raises(MovioException) as exc_info:
            cancel_avatar_realtime_session(stream_id="ghost", space_id="space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_raises_not_found_for_wrong_space(self, mock_wf_svc_cls: MagicMock) -> None:
        from heygen.services.workflow_service.schemas.common import ExecutionStatus
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        wf = MagicMock()
        wf.space_id = "other_space"
        wf.execution_status = ExecutionStatus.RUNNING
        mock_wf_svc_cls.return_value.get_workflow.return_value = wf

        with pytest.raises(MovioException) as exc_info:
            cancel_avatar_realtime_session(stream_id="s1", space_id="space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("movio.api_service.app.service.avatar_realtime_v3.cancel_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3._write_cancel_sentinel", return_value=True)
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_running_session_writes_sentinel_and_cancels(
        self, mock_wf_svc_cls: MagicMock, mock_write_sentinel: MagicMock, mock_cancel: MagicMock
    ) -> None:
        from heygen.services.workflow_service.schemas.common import ExecutionStatus
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        wf = MagicMock()
        wf.space_id = "space1"
        wf.execution_status = ExecutionStatus.RUNNING
        mock_wf_svc_cls.return_value.get_workflow.return_value = wf

        assert cancel_avatar_realtime_session(stream_id="s1", space_id="space1") is True
        mock_write_sentinel.assert_called_once_with("s1", error="cancelled by user")
        mock_cancel.assert_called_once_with("s1")

    @patch("movio.api_service.app.service.avatar_realtime_v3.cancel_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3._write_cancel_sentinel")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_terminal_session_is_noop(self, mock_wf_svc_cls: MagicMock, mock_write_sentinel: MagicMock, mock_cancel: MagicMock) -> None:
        from heygen.services.workflow_service.schemas.common import ExecutionStatus
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        wf = MagicMock()
        wf.space_id = "space1"
        wf.execution_status = ExecutionStatus.COMPLETED
        mock_wf_svc_cls.return_value.get_workflow.return_value = wf

        assert cancel_avatar_realtime_session(stream_id="s1", space_id="space1") is False
        mock_write_sentinel.assert_not_called()
        mock_cancel.assert_not_called()

    @patch("movio.api_service.app.service.avatar_realtime_v3.cancel_workflow")
    @patch("movio.api_service.app.service.avatar_realtime_v3._write_cancel_sentinel", side_effect=RuntimeError("s3 down"))
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_sentinel_write_failure_does_not_block_cancel(
        self, mock_wf_svc_cls: MagicMock, _mock_write_sentinel: MagicMock, mock_cancel: MagicMock
    ) -> None:
        # The sentinel is a latency optimization — if S3 flakes, we still
        # want the workflow cancellation to fire so the workflow's own
        # abort activity (with retries) gets a chance to write it.
        from heygen.services.workflow_service.schemas.common import ExecutionStatus
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        wf = MagicMock()
        wf.space_id = "space1"
        wf.execution_status = ExecutionStatus.RUNNING
        mock_wf_svc_cls.return_value.get_workflow.return_value = wf

        assert cancel_avatar_realtime_session(stream_id="s1", space_id="space1") is True
        mock_cancel.assert_called_once_with("s1")

    @patch("movio.api_service.app.service.avatar_realtime_v3.cancel_workflow", side_effect=RuntimeError("workflow-service down"))
    @patch("movio.api_service.app.service.avatar_realtime_v3._write_cancel_sentinel")
    @patch("movio.api_service.app.service.avatar_realtime_v3.WorkflowService")
    def test_workflow_cancel_failure_raises_500(self, mock_wf_svc_cls: MagicMock, _mock_write_sentinel: MagicMock, _mock_cancel: MagicMock) -> None:
        from heygen.services.workflow_service.schemas.common import ExecutionStatus
        from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

        wf = MagicMock()
        wf.space_id = "space1"
        wf.execution_status = ExecutionStatus.RUNNING
        mock_wf_svc_cls.return_value.get_workflow.return_value = wf

        with pytest.raises(MovioException) as exc_info:
            cancel_avatar_realtime_session(stream_id="s1", space_id="space1")
        assert exc_info.value.http_status == HTTPStatus.INTERNAL_SERVER_ERROR


_TEXT_STREAM_MODULE = "movio.api_service.app.service.avatar_realtime_v3"


class TestAppendAvatarRealtimeTextDelta:
    @patch(f"{_TEXT_STREAM_MODULE}.append_delta", return_value=42)
    @patch(f"{_TEXT_STREAM_MODULE}.is_closed", return_value=False)
    @patch(f"{_TEXT_STREAM_MODULE}.get_owner_space", return_value="space1")
    def test_happy_path_returns_cumulative_bytes(
        self,
        mock_owner: MagicMock,
        mock_closed: MagicMock,
        mock_append: MagicMock,
    ) -> None:
        result = append_avatar_realtime_text_delta(stream_id="stream_abc", space_id="space1", delta="Hello ", final=False)
        assert result == 42
        mock_owner.assert_called_once_with("stream_abc")
        mock_closed.assert_called_once_with("stream_abc")
        mock_append.assert_called_once_with("stream_abc", "Hello ", False)

    @patch(f"{_TEXT_STREAM_MODULE}.get_owner_space", return_value=None)
    def test_unknown_stream_returns_404(self, mock_owner: MagicMock) -> None:
        with pytest.raises(MovioException) as exc_info:
            append_avatar_realtime_text_delta(stream_id="ghost", space_id="space1", delta="x", final=False)
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(f"{_TEXT_STREAM_MODULE}.get_owner_space", return_value="different_space")
    def test_wrong_space_returns_404(self, mock_owner: MagicMock) -> None:
        # 404 (not 403) so we don't leak existence to non-owners.
        with pytest.raises(MovioException) as exc_info:
            append_avatar_realtime_text_delta(stream_id="stream_abc", space_id="space1", delta="x", final=False)
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(f"{_TEXT_STREAM_MODULE}.is_closed", return_value=True)
    @patch(f"{_TEXT_STREAM_MODULE}.get_owner_space", return_value="space1")
    def test_closed_stream_returns_410(self, mock_owner: MagicMock, mock_closed: MagicMock) -> None:
        with pytest.raises(MovioException) as exc_info:
            append_avatar_realtime_text_delta(stream_id="stream_abc", space_id="space1", delta="x", final=False)
        assert exc_info.value.http_status == HTTPStatus.GONE

    @patch(f"{_TEXT_STREAM_MODULE}.append_delta", return_value=100)
    @patch(f"{_TEXT_STREAM_MODULE}.is_closed", return_value=False)
    @patch(f"{_TEXT_STREAM_MODULE}.get_owner_space", return_value="space1")
    def test_final_flag_passed_through(
        self,
        mock_owner: MagicMock,
        mock_closed: MagicMock,
        mock_append: MagicMock,
    ) -> None:
        append_avatar_realtime_text_delta(stream_id="s", space_id="space1", delta="end", final=True)
        mock_append.assert_called_once_with("s", "end", True)


class TestRuntimeConfigMaxSessionTime:
    """`max_session_time_sec` lives in the consolidated runtime config blob —
    coverage of the per-field resolution priority is in
    TestResolveRealtimeRuntimeConfig; this class adds focused coverage of
    the fallback + non-positive coercion specific to this field."""

    def test_falls_back_when_nacos_unreachable(self) -> None:
        with patch(_NACOS_CLIENT_PATH, side_effect=RuntimeError("nacos down")):
            cfg = _resolve_realtime_runtime_config("pro", "space1")
            assert cfg.max_session_time_sec == _DEFAULT_MAX_SESSION_DURATION_SEC

    def test_tier_overrides_default(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"max_session_time_sec": 1800},
                "tiers": {"pro": {"max_session_time_sec": 7200}},
            }
            assert _resolve_realtime_runtime_config("pro", "space1").max_session_time_sec == 7200

    def test_space_takes_precedence(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"max_session_time_sec": 1800},
                "tiers": {"pro": {"max_session_time_sec": 7200}},
                "spaces": {"vip_space": {"max_session_time_sec": 10800}},
            }
            assert _resolve_realtime_runtime_config("pro", "vip_space").max_session_time_sec == 10800

    def test_non_positive_values_fall_through(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": {"max_session_time_sec": 1800},
                "tiers": {"pro": {"max_session_time_sec": 0}},
                "spaces": {"space1": {"max_session_time_sec": "bogus"}},
            }
            # space1 → invalid; tier pro → 0 (non-positive); falls to default.
            assert _resolve_realtime_runtime_config("pro", "space1").max_session_time_sec == 1800
