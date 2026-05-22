"""Release the Redis quota hold for an Avatar Realtime session.

Called once from the workflow's `finally` block. Idempotent — calling it
twice is harmless because HDEL on a missing field is a no-op.
"""

import logging

from temporalio import activity

from core.cache.base import get_redis_cache
from heygen.temporal.activity.core.registry import TemporalCoreActivity
from heygen.temporal.model.avatar_realtime import AvatarRealtimeReleaseQuotaHoldActivityInput, AvatarRealtimeReleaseQuotaHoldActivityOutput

logger = logging.getLogger(__name__)


def _redis_key(space_id: str) -> str:
    return f"quota_held:{space_id}"


class AvatarRealtimeReleaseQuotaHoldActivity:
    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_RELEASE_QUOTA_HOLD)
    def avatar_realtime_release_quota_hold_activity(
        self, input: AvatarRealtimeReleaseQuotaHoldActivityInput
    ) -> AvatarRealtimeReleaseQuotaHoldActivityOutput:
        redis = get_redis_cache()
        removed = redis.hdel(_redis_key(input.space_id), input.workflow_id)
        logger.info(
            "released quota hold: space=%s wf=%s removed_fields=%s",
            input.space_id,
            input.workflow_id,
            removed,
        )
        return AvatarRealtimeReleaseQuotaHoldActivityOutput()
