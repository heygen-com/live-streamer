"""Tests for Avatar Realtime quota deduction and pacific video update activities."""

from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from heygen.temporal.activity.avatar_realtime_quota import AvatarRealtimeQuotaActivity
from heygen.temporal.model.avatar_realtime import (
    IDLE_TIMEOUT_BILL_EXTRA_SEC,
    AvatarRealtimeDeductQuotaActivityInput,
    AvatarRealtimeUpdatePacificVideoActivityInput,
)
from movio.common.exceptions import MovioException


class TestAvatarRealtimeDeductQuotaActivity:
    def _make_input(
        self,
        video_id: str = "vid_001",
        stream_id: str = "stream_001",
        end_reason: Optional[str] = None,
    ) -> AvatarRealtimeDeductQuotaActivityInput:
        return AvatarRealtimeDeductQuotaActivityInput(
            video_id=video_id,
            stream_id=stream_id,
            end_reason=end_reason,
            username="user1",
            space_id="space1",
        )

    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", return_value=30.0)
    @patch("heygen.temporal.activity.avatar_realtime_quota.deduct_api_quota_with_bill", return_value=18)
    @patch("heygen.temporal.activity.avatar_realtime_quota.read_only_session_scope")
    def test_deducts_quota_successfully(self, mock_session: MagicMock, mock_deduct: MagicMock, mock_kvs: MagicMock) -> None:
        mock_user = MagicMock()
        mock_session.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_session.return_value.__exit__ = MagicMock(return_value=False)

        with patch("heygen.temporal.activity.avatar_realtime_quota.MovioUserDao") as mock_dao:
            mock_dao.return_value.get_by_username.return_value = mock_user

            activity = AvatarRealtimeQuotaActivity()
            result = activity.avatar_realtime_deduct_quota_activity(self._make_input())

        assert result.quota_deducted == 18
        assert result.duration_sec == 30.0
        mock_deduct.assert_called_once()
        mock_kvs.assert_called()  # may be called once or twice (retry)
        call_kwargs = mock_deduct.call_args.kwargs
        assert call_kwargs["video_id"] == "vid_001"
        assert call_kwargs["duration"] == 30.0
        assert call_kwargs["video_title"] == "Avatar Realtime - vid_001"

    @patch("heygen.temporal.activity.avatar_realtime_quota.time.sleep", return_value=None)
    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", return_value=0.0)
    def test_skips_deduct_when_kvs_reports_zero(self, mock_kvs: MagicMock, _mock_sleep: MagicMock) -> None:
        """Zero-duration session — no inference frames ingested. Don't bill, don't error."""
        activity = AvatarRealtimeQuotaActivity()
        result = activity.avatar_realtime_deduct_quota_activity(self._make_input())

        assert result.quota_deducted == 0
        assert result.duration_sec == 0.0
        # Retry path was exercised — KVS probe called twice (initial + retry).
        assert mock_kvs.call_count == 2

    @patch("heygen.temporal.activity.avatar_realtime_quota.time.sleep", return_value=None)
    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", side_effect=[0.0, 12.5])
    @patch("heygen.temporal.activity.avatar_realtime_quota.deduct_api_quota_with_bill", return_value=8)
    @patch("heygen.temporal.activity.avatar_realtime_quota.read_only_session_scope")
    def test_retries_once_when_first_kvs_probe_returns_zero(
        self, mock_session: MagicMock, mock_deduct: MagicMock, _mock_kvs: MagicMock, _mock_sleep: MagicMock
    ) -> None:
        mock_session.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_session.return_value.__exit__ = MagicMock(return_value=False)
        with patch("heygen.temporal.activity.avatar_realtime_quota.MovioUserDao") as mock_dao:
            mock_dao.return_value.get_by_username.return_value = MagicMock()
            activity = AvatarRealtimeQuotaActivity()
            result = activity.avatar_realtime_deduct_quota_activity(self._make_input())

        assert result.duration_sec == 12.5
        mock_deduct.assert_called_once()

    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", return_value=30.0)
    @patch("heygen.temporal.activity.avatar_realtime_quota.read_only_session_scope")
    def test_raises_when_user_not_found(self, mock_session: MagicMock, _mock_kvs: MagicMock) -> None:
        mock_session.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_session.return_value.__exit__ = MagicMock(return_value=False)

        with patch("heygen.temporal.activity.avatar_realtime_quota.MovioUserDao") as mock_dao:
            mock_dao.return_value.get_by_username.return_value = None

            activity = AvatarRealtimeQuotaActivity()
            with pytest.raises(MovioException) as exc_info:
                activity.avatar_realtime_deduct_quota_activity(self._make_input())
            assert "User not found" in exc_info.value.msg

    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", return_value=30.0)
    @patch("heygen.temporal.activity.avatar_realtime_quota.deduct_api_quota_with_bill", return_value=42)
    @patch("heygen.temporal.activity.avatar_realtime_quota.read_only_session_scope")
    def test_idle_timeout_adds_grace_seconds(self, mock_session: MagicMock, mock_deduct: MagicMock, _mock_kvs: MagicMock) -> None:
        """idle_timeout sessions bill an extra grace window covering the watchdog wait."""
        mock_session.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_session.return_value.__exit__ = MagicMock(return_value=False)
        with patch("heygen.temporal.activity.avatar_realtime_quota.MovioUserDao") as mock_dao:
            mock_dao.return_value.get_by_username.return_value = MagicMock()
            activity = AvatarRealtimeQuotaActivity()
            result = activity.avatar_realtime_deduct_quota_activity(self._make_input(end_reason="idle_timeout"))

        expected_duration = 30.0 + IDLE_TIMEOUT_BILL_EXTRA_SEC
        assert result.duration_sec == expected_duration
        assert mock_deduct.call_args.kwargs["duration"] == expected_duration

    @patch("heygen.temporal.activity.avatar_realtime_quota._kvs_total_duration_sec", return_value=30.0)
    @patch("heygen.temporal.activity.avatar_realtime_quota.deduct_api_quota_with_bill", return_value=18)
    @patch("heygen.temporal.activity.avatar_realtime_quota.read_only_session_scope")
    def test_final_marker_does_not_add_grace_seconds(self, mock_session: MagicMock, mock_deduct: MagicMock, _mock_kvs: MagicMock) -> None:
        mock_session.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_session.return_value.__exit__ = MagicMock(return_value=False)
        with patch("heygen.temporal.activity.avatar_realtime_quota.MovioUserDao") as mock_dao:
            mock_dao.return_value.get_by_username.return_value = MagicMock()
            activity = AvatarRealtimeQuotaActivity()
            result = activity.avatar_realtime_deduct_quota_activity(self._make_input(end_reason="final_marker"))

        assert result.duration_sec == 30.0

    def test_raises_when_username_missing(self) -> None:
        input_data = AvatarRealtimeDeductQuotaActivityInput(
            video_id="vid_001",
            stream_id="stream_001",
            username="",
            space_id="space1",
        )
        activity = AvatarRealtimeQuotaActivity()
        with pytest.raises(MovioException) as exc_info:
            activity.avatar_realtime_deduct_quota_activity(input_data)
        assert "not provided" in exc_info.value.msg


class TestAvatarRealtimeUpdatePacificVideoActivity:
    def _make_input(
        self, status: str = "completed", video_url: str = "s3://bucket/video.mp4", duration: float = 30.0
    ) -> AvatarRealtimeUpdatePacificVideoActivityInput:
        return AvatarRealtimeUpdatePacificVideoActivityInput(
            video_id="vid_001",
            video_url=video_url,
            duration=duration,
            status=status,
            username="user1",
            space_id="space1",
        )

    @patch("heygen.temporal.activity.avatar_realtime_quota.is_v2_paid_space", return_value=True)
    @patch("heygen.temporal.activity.avatar_realtime_quota.tx_update_pacific_video")
    def test_updates_pacific_video_completed(self, mock_tx_update: MagicMock, mock_paid: MagicMock) -> None:
        activity = AvatarRealtimeQuotaActivity()
        activity.avatar_realtime_update_pacific_video_activity(self._make_input())

        mock_tx_update.assert_called_once()
        update_dict = mock_tx_update.call_args.kwargs["update_dict"]
        assert mock_tx_update.call_args.kwargs["video_id"] == "vid_001"
        assert update_dict["status"] == "completed"
        assert update_dict["video_url"] == "s3://bucket/video.mp4"
        assert update_dict["duration"] == 30.0
        assert "completed_at" in update_dict
        assert update_dict["is_paid"] is True

    @patch("heygen.temporal.activity.avatar_realtime_quota.tx_update_pacific_video")
    def test_updates_pacific_video_failed(self, mock_tx_update: MagicMock) -> None:
        activity = AvatarRealtimeQuotaActivity()
        activity.avatar_realtime_update_pacific_video_activity(self._make_input(status="failed", video_url="", duration=0.0))

        mock_tx_update.assert_called_once()
        update_dict = mock_tx_update.call_args.kwargs["update_dict"]
        assert update_dict["status"] == "failed"
        assert "completed_at" not in update_dict
