from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional, Sequence, Type

from heygen.temporal.common.queue import TemporalQueue
from heygen.temporal.worker.config.base_config import BaseConfig


class AvatarRealtimeCpuConfig(BaseConfig):
    """Dedicated CPU worker for every sync AvatarRealtime activity.

    Holds the settle deduct, pacific-video update, abort sentinel writer, and
    Redis quota hold/release helpers. Carved off of the shared `cpu` queue so
    streaming-session housekeeping (especially the deduct activity's paginated
    KVS reads in `finally`) can't starve unrelated CPU work and can be scaled
    independently. The emitter is the only async-def activity and lives on
    AvatarRealtimeAsyncCpuConfig.
    """

    def queue(self) -> str:
        return TemporalQueue.AVATAR_REALTIME_CPU_QUEUE.value

    def workflows(self) -> Sequence[Type[Any]]:
        return []

    def activities(self) -> Sequence[Callable[..., Any]]:
        from heygen.temporal.activity.avatar_realtime_abort import AvatarRealtimeAbortStreamActivity
        from heygen.temporal.activity.avatar_realtime_hold_quota import AvatarRealtimeHoldQuotaActivity
        from heygen.temporal.activity.avatar_realtime_quota import AvatarRealtimeQuotaActivity
        from heygen.temporal.activity.avatar_realtime_release_quota_hold import AvatarRealtimeReleaseQuotaHoldActivity

        quota = AvatarRealtimeQuotaActivity()
        return [
            quota.avatar_realtime_deduct_quota_activity,
            quota.avatar_realtime_update_pacific_video_activity,
            AvatarRealtimeAbortStreamActivity().avatar_realtime_abort_stream_activity,
            AvatarRealtimeHoldQuotaActivity().avatar_realtime_hold_quota_activity,
            AvatarRealtimeReleaseQuotaHoldActivity().avatar_realtime_release_quota_hold_activity,
        ]

    def activity_executor(self) -> ThreadPoolExecutor:
        # Every activity here is sync (paginated KVS reads, S3 puts, Redis HSET/HDEL,
        # DB sessions) so Temporal requires a thread pool executor.
        return ThreadPoolExecutor(max_workers=self.max_concurrent_activities())

    def max_concurrent_activities(self) -> Optional[int]:
        return 4
