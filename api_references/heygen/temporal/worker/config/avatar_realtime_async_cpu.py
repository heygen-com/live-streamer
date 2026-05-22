from typing import Any, Callable, Optional, Sequence, Type

from heygen.temporal.common.queue import TemporalQueue
from heygen.temporal.worker.config.base_config import BaseConfig


class AvatarRealtimeAsyncCpuConfig(BaseConfig):
    """Dedicated async CPU worker for the AvatarRealtime emitter activity.

    The emitter is the only `async def` activity in the AvatarRealtime set —
    it spends most of its time awaiting TTS streams, S3 puts, and Redis xread.
    Keeping it on its own queue lets us cap concurrency independently of the
    once-per-session settle/housekeeping activities (which live on the
    AvatarRealtime CPU queue).

    No `activity_executor` because everything here is `async def` — sync
    activities (abort_stream, hold_quota, release_quota_hold, deduct_quota,
    update_pacific_video) all run on AvatarRealtimeCpuConfig.
    """

    def queue(self) -> str:
        return TemporalQueue.AVATAR_REALTIME_ASYNC_CPU_QUEUE.value

    def workflows(self) -> Sequence[Type[Any]]:
        return []

    def activities(self) -> Sequence[Callable[..., Any]]:
        from heygen.temporal.activity.avatar_realtime_emitter import AvatarRealtimeEmitterActivity

        return [
            AvatarRealtimeEmitterActivity().avatar_realtime_emitter_activity,
        ]

    def activity_executor(self) -> None:
        return None

    def max_concurrent_activities(self) -> Optional[int]:
        return 4
