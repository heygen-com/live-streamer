"""Tests for the avatar_realtime_hold_quota activity.

Covers: frames-not-started early return, balance-insufficient denial,
successful hold (HINCRBY + EXPIRE), and idempotent release.
"""

from unittest.mock import MagicMock, patch

from heygen.temporal.activity.avatar_realtime_hold_quota import AvatarRealtimeHoldQuotaActivity
from heygen.temporal.activity.avatar_realtime_release_quota_hold import AvatarRealtimeReleaseQuotaHoldActivity
from heygen.temporal.model.avatar_realtime import AvatarRealtimeHoldQuotaActivityInput, AvatarRealtimeReleaseQuotaHoldActivityInput


def _hold_input(check_frames: bool = False, stream_id: str = "stream_1") -> AvatarRealtimeHoldQuotaActivityInput:
    return AvatarRealtimeHoldQuotaActivityInput(
        space_id="space_1",
        workflow_id="wf_1",
        hold_sec=60,
        ttl_sec=3630,
        stream_id=stream_id,
        check_frames=check_frames,
        username="user_1",
    )


class TestAvatarRealtimeHoldQuotaActivity:
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._kvs_has_first_fragment", return_value=False)
    def test_frames_not_started_returns_no_hold(self, _mock_kvs: MagicMock) -> None:
        activity = AvatarRealtimeHoldQuotaActivity()
        out = activity.avatar_realtime_hold_quota_activity(_hold_input(check_frames=True))
        assert out.held is False
        assert out.frames_started is False

    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._hincrby_and_expire")
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._hvals_sum", return_value=0)
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._read_balance_credits", return_value=10)
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._credits_for_seconds", return_value=100)
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._kvs_has_first_fragment", return_value=True)
    def test_balance_insufficient_returns_not_held_but_frames_started(
        self,
        _mock_kvs: MagicMock,
        _mock_credits: MagicMock,
        _mock_balance: MagicMock,
        _mock_aggregate: MagicMock,
        mock_hincr: MagicMock,
    ) -> None:
        activity = AvatarRealtimeHoldQuotaActivity()
        out = activity.avatar_realtime_hold_quota_activity(_hold_input(check_frames=True))
        assert out.held is False
        assert out.frames_started is True
        mock_hincr.assert_not_called()

    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._hincrby_and_expire")
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._hvals_sum", return_value=20)
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._read_balance_credits", return_value=500)
    @patch("heygen.temporal.activity.avatar_realtime_hold_quota._credits_for_seconds", return_value=36)
    def test_successful_hold_increments_and_expires(
        self,
        _mock_credits: MagicMock,
        _mock_balance: MagicMock,
        _mock_aggregate: MagicMock,
        mock_hincr: MagicMock,
    ) -> None:
        activity = AvatarRealtimeHoldQuotaActivity()
        out = activity.avatar_realtime_hold_quota_activity(_hold_input(check_frames=False))
        assert out.held is True
        assert out.frames_started is True
        mock_hincr.assert_called_once_with("space_1", "wf_1", 36, 3630)


class TestAvatarRealtimeReleaseQuotaHoldActivity:
    @patch("heygen.temporal.activity.avatar_realtime_release_quota_hold.get_redis_cache")
    def test_release_calls_hdel(self, mock_redis: MagicMock) -> None:
        redis_client = MagicMock()
        redis_client.hdel.return_value = 1
        mock_redis.return_value = redis_client

        activity = AvatarRealtimeReleaseQuotaHoldActivity()
        activity.avatar_realtime_release_quota_hold_activity(
            AvatarRealtimeReleaseQuotaHoldActivityInput(space_id="space_1", workflow_id="wf_1", username="user_1")
        )
        redis_client.hdel.assert_called_once_with("quota_held:space_1", "wf_1")

    @patch("heygen.temporal.activity.avatar_realtime_release_quota_hold.get_redis_cache")
    def test_release_idempotent_when_field_missing(self, mock_redis: MagicMock) -> None:
        redis_client = MagicMock()
        redis_client.hdel.return_value = 0  # nothing removed
        mock_redis.return_value = redis_client

        activity = AvatarRealtimeReleaseQuotaHoldActivity()
        activity.avatar_realtime_release_quota_hold_activity(
            AvatarRealtimeReleaseQuotaHoldActivityInput(space_id="space_1", workflow_id="wf_1", username="user_1")
        )
        # Did not raise; that's the contract.
        redis_client.hdel.assert_called_once()
