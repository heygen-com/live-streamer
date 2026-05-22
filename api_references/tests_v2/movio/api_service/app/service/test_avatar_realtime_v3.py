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
    _DEFAULT_MAX_SESSION_DURATION_SEC,
    _check_global_concurrency_limit,
    _get_max_concurrent_streams,
    _resolve_max_session_duration,
    append_avatar_realtime_text_delta,
    create_avatar_realtime_session,
    get_avatar_realtime_session,
)
from movio.common.exceptions import MovioException

_POSTHOG_PATH = "heygen.core.common.clients.posthog.get_posthog_client"
_HAS_ENOUGH_QUOTA_PATH = "movio.common.service.payment.quota_deduction.has_enough_quota"
_SESSION_SCOPE_PATH = "movio.api_service.app.service.avatar_realtime_v3.session_scope"
_CONCURRENCY_CHECK_PATH = "movio.api_service.app.service.avatar_realtime_v3._check_global_concurrency_limit"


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
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    @patch("heygen.core.common.clients.workflow_service.create_workflow")
    @patch("movio.common.service.payment.space.get_space_tier", return_value=MagicMock(value="free"))
    @patch("core.db.common.id_generator.generate_uuid_id", return_value="stream_001")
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
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("db.droplet.daos.voice.VoiceDao", mock_voice_dao):
            with patch("core.db.droplet.db_session.read_only_session_scope") as mock_session:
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
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    @patch("heygen.core.common.clients.workflow_service.create_workflow")
    @patch("movio.common.service.payment.space.get_space_tier", return_value=MagicMock(value="free"))
    @patch("core.db.common.id_generator.generate_uuid_id", return_value="stream_002")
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
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    def test_rejects_video_avatar(self, mock_lookup: MagicMock, _mock_concurrency: MagicMock, _mock_posthog: MagicMock) -> None:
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
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    def test_rejects_unknown_voice_id(self, mock_lookup: MagicMock, _mock_concurrency: MagicMock, _mock_posthog: MagicMock) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = None

        with patch("db.droplet.daos.voice.VoiceDao", mock_voice_dao):
            with patch("core.db.droplet.db_session.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTTS(type="tts", avatar_id="av_123", text="Hello", voice_id="nonexistent")
                with pytest.raises(MovioException) as exc_info:
                    create_avatar_realtime_session("user1", "space1", body)
                assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch(_CONCURRENCY_CHECK_PATH)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    @patch("heygen.core.common.clients.workflow_service.create_workflow")
    @patch("movio.common.service.payment.space.get_space_tier", return_value=MagicMock(value="free"))
    @patch("core.db.common.id_generator.generate_uuid_id", return_value="stream_text_001")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(True, 100))
    @patch("movio.api_service.app.service.avatar_realtime_v3._create_pacific_video_record")
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.register_session")
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.append_delta")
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
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("db.droplet.daos.voice.VoiceDao", mock_voice_dao):
            with patch("core.db.droplet.db_session.read_only_session_scope") as mock_session:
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
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    def test_text_stream_rejects_unknown_voice_id(self, mock_lookup: MagicMock, _mock_posthog: MagicMock) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = None

        with patch("db.droplet.daos.voice.VoiceDao", mock_voice_dao):
            with patch("core.db.droplet.db_session.read_only_session_scope") as mock_session:
                mock_session.return_value.__enter__ = MagicMock()
                mock_session.return_value.__exit__ = MagicMock(return_value=False)

                body = CreateAvatarRealtimeTextStream(type="text_stream", avatar_id="av_123", voice_id="nonexistent", text="Hello.")
                with pytest.raises(MovioException) as exc_info:
                    create_avatar_realtime_session("user1", "space1", body)
                assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch(_POSTHOG_PATH, new_callable=_posthog_enabled)
    @patch("movio.api_service.app.service.videos.lookup_avatar")
    @patch("movio.common.service.payment.space.get_space_tier", return_value=MagicMock(value="free"))
    @patch("core.db.common.id_generator.generate_uuid_id", return_value="stream_003")
    @patch(_HAS_ENOUGH_QUOTA_PATH, return_value=(False, 2))
    def test_rejects_when_insufficient_quota(
        self,
        mock_has_quota: MagicMock,
        mock_uuid: MagicMock,
        mock_tier: MagicMock,
        mock_lookup: MagicMock,
        _mock_concurrency: MagicMock,
        _mock_posthog: MagicMock,
    ) -> None:
        from movio.api_service.app.service.videos import AvatarType

        mock_lookup.return_value = MagicMock(
            avatar_type=AvatarType.PHOTO,
            marshaled_data=MagicMock(image_url="https://s3.example.com/photo.png", image_width=1920, image_height=1080),
        )

        mock_voice_dao = MagicMock()
        mock_voice_dao.return_value.get_by_voice_id.return_value = MagicMock(voice_id="voice_abc")

        with patch("db.droplet.daos.voice.VoiceDao", mock_voice_dao):
            with patch("core.db.droplet.db_session.read_only_session_scope") as mock_session:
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
    @patch("lib.streaming.client.AmazonKVSClient")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_returns_streaming_when_kvs_has_stream(self, mock_wf_svc_cls: MagicMock, mock_kvs_cls: MagicMock) -> None:
        # RUNNING workflow + KVS ready → active streaming.
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        mock_kvs_cls.return_value.get_hls_streaming_session_url.return_value = "https://kvs.example.com/hls/stream_001"

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "streaming"
        assert result.hls_url == "https://kvs.example.com/hls/stream_001"

    @patch("lib.streaming.client.AmazonKVSClient")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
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

    @patch("lib.streaming.client.AmazonKVSClient")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_returns_pending_when_kvs_not_ready_and_workflow_running(self, mock_wf_svc_cls: MagicMock, mock_kvs_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=1)
        mock_kvs_cls.return_value.get_hls_streaming_session_url.side_effect = Exception("stream not found")

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "pending"
        assert result.hls_url is None

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_returns_error_when_workflow_failed(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=3, result_message="GPU OOM")

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "error"
        assert result.error_message == "GPU OOM"

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_returns_completed_when_workflow_done_with_idle_timeout(self, mock_wf_svc_cls: MagicMock) -> None:
        output = MagicMock()
        output.model_dump.return_value = {"end_reason": "idle_timeout", "duration": 12.0}
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=2, output=output)

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "completed"
        assert result.end_reason == "idle_timeout"
        assert result.hls_url is None

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_returns_completed_without_end_reason_when_output_missing(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="space1", execution_status=2, output=None)

        result = get_avatar_realtime_session("stream_001", "user1", "space1")

        assert result.status == "completed"
        assert result.end_reason is None

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_raises_not_found_for_unknown_stream(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = None

        with pytest.raises(MovioException) as exc_info:
            get_avatar_realtime_session("nonexistent", "user1", "space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_raises_not_found_for_wrong_space(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="other_space", execution_status=2)

        with pytest.raises(MovioException) as exc_info:
            get_avatar_realtime_session("stream_001", "user1", "space1")
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("lib.streaming.client.AmazonKVSClient")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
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


_TEXT_STREAM_MODULE = "movio.api_service.app.service.avatar_realtime_text_stream"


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


class TestResolveMaxSessionDuration:
    def test_falls_back_when_nacos_unreachable(self) -> None:
        with patch(_NACOS_CLIENT_PATH, side_effect=RuntimeError("nacos down")):
            assert _resolve_max_session_duration("pro", "space1") == _DEFAULT_MAX_SESSION_DURATION_SEC

    def test_falls_back_when_config_is_not_dict(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = "not a dict"
            assert _resolve_max_session_duration("pro", "space1") == _DEFAULT_MAX_SESSION_DURATION_SEC

    def test_falls_back_when_config_empty(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {}
            assert _resolve_max_session_duration("pro", "space1") == _DEFAULT_MAX_SESSION_DURATION_SEC

    def test_uses_default_from_config(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {"default": 1800}
            assert _resolve_max_session_duration(None, None) == 1800

    def test_uses_tier_override(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": 1800,
                "tiers": {"pro": 7200, "free": 600},
            }
            assert _resolve_max_session_duration("pro", "space1") == 7200
            assert _resolve_max_session_duration("free", "space1") == 600

    def test_space_takes_precedence_over_tier(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": 1800,
                "tiers": {"pro": 7200},
                "spaces": {"vip_space": 10800},
            }
            assert _resolve_max_session_duration("pro", "vip_space") == 10800

    def test_falls_through_when_space_not_in_config(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": 1800,
                "tiers": {"pro": 7200},
                "spaces": {"some_other_space": 10800},
            }
            assert _resolve_max_session_duration("pro", "not_listed_space") == 7200

    def test_ignores_non_positive_values(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {
                "default": 1800,
                "tiers": {"pro": 0, "free": -5},
                "spaces": {"space1": "bogus"},
            }
            # space1 has malformed value -> falls to tier
            # tier "pro" has 0 -> falls to default
            assert _resolve_max_session_duration("pro", "space1") == 1800

    def test_returns_hardcoded_fallback_when_no_positive_anywhere(self) -> None:
        with patch(_NACOS_CLIENT_PATH) as mock_nacos:
            mock_nacos.return_value.get_object.return_value = {"default": "bogus", "tiers": {"pro": -1}}
            assert _resolve_max_session_duration("pro", "space1") == _DEFAULT_MAX_SESSION_DURATION_SEC
