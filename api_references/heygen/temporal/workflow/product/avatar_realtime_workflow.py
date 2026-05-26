"""Avatar Streaming workflow — parallel TTS + inference with metered quota holds.

Runs audio preprocessing (TTS or URL download) and Avatar IV inference
concurrently. The inference pipeline polls S3 for audio chunks as they
arrive, starting video generation before all audio is ready.

Quota model — metered prepaid holds in Redis, single final deduct settle:
  - A `_renew_loop` task ticks every 60s. On each tick (once KVS has at
    least one fragment) it asks `hold_quota_activity` to reserve another
    60s worth of credits. The reservation is just a Redis-hash increment
    keyed by space, with a TTL so a crashed worker can't leak holds.
  - If the hold ever fails (insufficient balance), the loop writes the
    abort sentinel — same path as any other workflow failure — so the
    inference pipeline exits gracefully and finalises whatever video it
    produced.
  - In `finally`, the hold is released and the final settle deduct runs
    based on actual KVS stream duration. Single bill, exact to the second.
"""

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from core.db.droplet.model import PacificVideoStatus
    from heygen.temporal.activity.core.interface import TemporalActivityInterface
    from heygen.temporal.common.activity import execute_activity
    from heygen.temporal.common.queue import TemporalQueue, resolve_task_queue
    from heygen.temporal.model.avatar_realtime import (
        TTS_STREAM_S3_BUCKET,
        AvatarRealtimeAbortStreamActivityInput,
        AvatarRealtimeDeductQuotaActivityInput,
        AvatarRealtimeEmitterInput,
        AvatarRealtimeHoldQuotaActivityInput,
        AvatarRealtimeReleaseQuotaHoldActivityInput,
        AvatarRealtimeUpdatePacificVideoActivityInput,
        AvatarRealtimeWorkflowInput,
        AvatarRealtimeWorkflowOutput,
    )
    from heygen.temporal.model.common import Audio, TalkingPhotoAvatar
    from heygen.temporal.model.talking_photo_model import TalkingPhotoInferenceActivityInput
    from heygen.temporal.workflow.base_workflow import BaseWorkflow, workflow_setting
    from heygen.temporal.workflow.model.workflow_type import WorkflowType
    from movio.common.metrics_context import BusinessDomain
    from movio.model.v2v import AvatarIVModel, AvatarIVResolution, PhotarImgType


_HOLD_WINDOW_SEC = 60
# Per-activity timeout for the housekeeping calls in `finally`. They run on the
# AvatarRealtime CPU queue and must not block workflow completion — if the
# worker fleet is unavailable or the activity is unregistered, fail fast and
# move on. The settle deduct can take a few seconds (paginated KVS reads with a
# retry on commit lag), so 30s is comfortable.
_FINALLY_ACTIVITY_TIMEOUT = timedelta(seconds=30)

# Heartbeat timeout for the long-running emitter activity. The activity is
# decorated with `@async_auto_heartbeater`, which heartbeats every
# (timeout / 4) — so 30s here means a beat every ~7.5s. If TTS/S3/Redis
# stalls past that window the worker is presumed dead and the activity is
# retried (subject to retry policy) instead of holding the workflow open
# under the start-to-close timeout.
_EMITTER_HEARTBEAT_TIMEOUT = timedelta(seconds=30)

# TTL buffer beyond `max_session_time` — gives the renewer a 30s grace period
# to do its last HSET before the hash auto-expires.
_HOLD_TTL_BUFFER_SEC = 30

# Release-hold gets a retry policy unlike the rest of the AvatarRealtime
# activities. The hold persists in Redis until released or until the hash TTL
# fires (max_session_time + 30s, so up to an hour past the session). If we
# fail to release, the held credits stay reserved against the user's balance
# the entire time. Retry aggressively to make sure release actually lands.
_RELEASE_RETRY_POLICY = RetryPolicy(
    maximum_attempts=5,
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
)


@workflow.defn(name=WorkflowType.AVATAR_REALTIME)
@workflow_setting(business_domain=BusinessDomain.JOB_SYSTEM.value)
class AvatarRealtimeWorkflow(BaseWorkflow):
    def __init__(self) -> None:
        super().__init__()
        self._frames_started: bool = False
        self._quota_exhausted: bool = False
        # Tracks whether the Redis quota hold for this workflow has already
        # been released. The release activity itself is idempotent (HDEL on a
        # missing field is a no-op), but we still gate on this flag so the
        # workflow doesn't dispatch redundant activities and so any future
        # caller can see whether release has happened yet.
        self._hold_released: bool = False

    async def _release_hold_once(
        self,
        input: AvatarRealtimeWorkflowInput,
        workflow_id: str,
    ) -> None:
        """Release the Redis quota hold exactly once per workflow.

        Called from both the workflow's main `except` and `finally` blocks
        because the hold must NEVER be left orphaned — it'd block other
        sessions in the same space from holding new quota until the hash TTL
        expires. Uses a retry policy (unlike most other AvatarRealtime
        activities) so a flaky cpu-worker doesn't strand the hold.
        """
        if self._hold_released:
            return
        try:
            await execute_activity(
                TemporalActivityInterface.avatar_realtime_release_quota_hold_activity,
                AvatarRealtimeReleaseQuotaHoldActivityInput(
                    space_id=input.space_id or "",
                    workflow_id=workflow_id,
                    username=input.username,
                ),
                task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                retry_policy=_RELEASE_RETRY_POLICY,
                start_to_close_timeout=_FINALLY_ACTIVITY_TIMEOUT,
                summary="Release avatar-realtime quota hold",
            )
            self._hold_released = True
        except Exception:
            workflow.logger.exception("Failed to release avatar realtime quota hold; will retry in finally")

    async def _renew_loop(
        self,
        input: AvatarRealtimeWorkflowInput,
        stream_id: str,
        tts_stream_location: str,
        inference_task: "asyncio.Task[Any]",
    ) -> None:
        no_retry = RetryPolicy(maximum_attempts=1)
        ttl_sec = input.max_session_time + _HOLD_TTL_BUFFER_SEC
        elapsed = 0
        while elapsed < input.max_session_time:
            # Race the 60s sleep against inference completion. If inference
            # finishes first, exit the renewer immediately — we should never
            # do another hold once there's nothing to bill for. Await the
            # cancellation so the Temporal Timer is actually cancelled (not
            # left pending in the workflow history).
            sleep_task = asyncio.create_task(workflow.sleep(_HOLD_WINDOW_SEC))
            await asyncio.wait({sleep_task, inference_task}, return_when=asyncio.FIRST_COMPLETED)
            if inference_task.done():
                sleep_task.cancel()
                try:
                    await sleep_task
                except (asyncio.CancelledError, Exception):
                    pass
                return
            elapsed += _HOLD_WINDOW_SEC

            hold_out = await execute_activity(
                TemporalActivityInterface.avatar_realtime_hold_quota_activity,
                AvatarRealtimeHoldQuotaActivityInput(
                    space_id=input.space_id or "",
                    workflow_id=workflow.info().workflow_id,
                    hold_sec=_HOLD_WINDOW_SEC,
                    ttl_sec=ttl_sec,
                    stream_id=stream_id if not self._frames_started else None,
                    check_frames=not self._frames_started,
                    username=input.username,
                ),
                task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                retry_policy=no_retry,
                summary="Hold avatar-realtime quota for next 60s window",
            )
            if hold_out.frames_started:
                self._frames_started = True
            if hold_out.held:
                continue
            if self._frames_started:
                # Frames present but balance insufficient → exhausted. Write
                # abort sentinel so inference exits gracefully and we settle
                # on whatever was produced so far.
                self._quota_exhausted = True
                try:
                    await execute_activity(
                        TemporalActivityInterface.avatar_realtime_abort_stream_activity,
                        AvatarRealtimeAbortStreamActivityInput(
                            tts_stream_location=tts_stream_location,
                            error="quota exhausted",
                            username=input.username,
                            space_id=input.space_id,
                        ),
                        task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                        retry_policy=no_retry,
                        summary="Abort stream — quota exhausted",
                    )
                except Exception:
                    workflow.logger.exception("Failed to write abort sentinel on quota exhaustion")
                return
            # else: frames not started yet — just loop and try again next tick.

    async def run_activities(self, input: AvatarRealtimeWorkflowInput) -> AvatarRealtimeWorkflowOutput:
        workflow_id = workflow.info().workflow_id
        tts_stream_location = f"s3://{TTS_STREAM_S3_BUCKET}/tts_stream/{workflow_id}"
        stream_id = input.stream_id or workflow_id
        video_id = input.video_id or stream_id

        avatar = TalkingPhotoAvatar(
            avatar_id=input.avatar_id or workflow_id,
            source_image_url=input.source_image_url,
        )

        model = AvatarIVModel.get_latest_turbo_model()
        # TODO: remove fake audio_list once remote inference worker supports tts_stream_location
        inference_input = TalkingPhotoInferenceActivityInput(
            avatar=avatar,
            audio_list=[Audio(audio_url="streaming://placeholder", duration=0.0)],
            image_type=PhotarImgType.ORIGIN_IMG,
            model=model,
            resolution=AvatarIVResolution._720p,
            stream_id=stream_id,
            tts_stream_location=tts_stream_location,
            username=input.username,
            space_id=input.space_id,
        )

        # No retries — streaming is time-sensitive, a stale retry is useless
        no_retry = RetryPolicy(maximum_attempts=1)

        emitter_task = asyncio.create_task(
            execute_activity(
                TemporalActivityInterface.avatar_realtime_emitter_activity,
                AvatarRealtimeEmitterInput(
                    text=input.text,
                    voice=input.voice,
                    audio_url=input.audio_url,
                    text_stream_key=input.text_stream_key,
                    tts_stream_location=tts_stream_location,
                    username=input.username,
                    space_id=input.space_id,
                    video_id=video_id,
                    idle_timeout=input.idle_timeout,
                ),
                task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_ASYNC_CPU_QUEUE).value,
                retry_policy=no_retry,
                heartbeat_timeout=_EMITTER_HEARTBEAT_TIMEOUT,
                summary="Emit audio chunks to S3 for streaming inference",
            )
        )
        # Opt-in spaces get isolated GPU capacity on AVATAR_REALTIME_INFERENCE_QUEUE.
        # Allowlist is resolved in the API layer (Nacos) and passed through
        # `use_dedicated_queue` so this workflow stays deterministic and free of
        # outside-world reads.
        inference_queue = (
            TemporalQueue.AVATAR_REALTIME_INFERENCE_QUEUE.value if input.use_dedicated_queue else TemporalQueue.AVATAR_INFERENCE_QUEUE.value
        )
        inference_task = asyncio.create_task(
            execute_activity(
                TemporalActivityInterface.talking_photo_avatar_iv_inference_activity,
                inference_input,
                task_queue=inference_queue,
                retry_policy=no_retry,
                # Realtime sessions are user-facing and time-critical — pin to
                # the highest priority bucket on the shared inference queue so
                # streaming inference is dispatched ahead of batch Avatar IV jobs.
                priority=1,
                summary=f"{WorkflowType.AVATAR_REALTIME.value} - Model: {model.value}",
            )
        )
        renewer_task = asyncio.create_task(self._renew_loop(input, stream_id, tts_stream_location, inference_task))

        video_url: str = ""
        deducted_duration_sec: float = 0.0
        end_reason: str | None = None
        propagate_exception: BaseException | None = None

        try:
            # Wait for the emitter to drain its audio chunks to S3. Capture
            # end_reason so the settle deduct can bill the idle-timeout
            # watchdog window and the workflow output can expose how the
            # session terminated.
            emitter_output = await emitter_task
            end_reason = emitter_output.end_reason if emitter_output else None  # ty:ignore[unresolved-attribute]
            inference_output = await inference_task
            video_url = inference_output.video.video_url if inference_output and inference_output.video else ""

        except Exception as e:
            # If the quota was exhausted, treat as clean termination: inference
            # is already wrapping up via the abort sentinel and we'll settle on
            # whatever was produced. Otherwise write the abort sentinel and
            # propagate the error after we've finished settling.
            if not self._quota_exhausted:
                try:
                    await execute_activity(
                        TemporalActivityInterface.avatar_realtime_abort_stream_activity,
                        AvatarRealtimeAbortStreamActivityInput(
                            tts_stream_location=tts_stream_location,
                            error=str(e) or type(e).__name__,
                            username=input.username,
                            space_id=input.space_id,
                        ),
                        task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                        retry_policy=no_retry,
                        summary="Write abort sentinel so inference polling exits",
                    )
                except Exception:
                    workflow.logger.exception("Failed to write avatar realtime abort sentinel")
                propagate_exception = e

            # Release the hold early on the error path so it doesn't sit in
            # Redis any longer than necessary. The `finally` block will also
            # try, but the call is gated on a flag so it's a no-op the second
            # time. Doing it here means the credits free up before settle.
            await self._release_hold_once(input, workflow_id)

            # Best-effort: try to recover the inference result so the settle
            # deduct still happens. If inference is still running, give it a
            # moment to finish via the sentinel path.
            if not inference_task.done():
                try:
                    inference_output = await inference_task
                    video_url = inference_output.video.video_url if inference_output and inference_output.video else ""
                except Exception:
                    workflow.logger.exception("inference_task failed to settle after abort")

        finally:
            renewer_task.cancel()
            try:
                await renewer_task
            except (asyncio.CancelledError, Exception):
                pass

            # Release the Redis hold if it hasn't already been done by the
            # except branch. A non-released hold sits in `quota_held:{space}`
            # against the user's balance until the hash TTL (max_session_time
            # + 30s, up to an hour) — so unlike the other finally activities,
            # release has its own retry policy.
            await self._release_hold_once(input, workflow_id)

            # Settle: deduct for the actual streamed duration (KVS is the
            # source of truth). Failures here are logged separately — by
            # contract we still release the Redis hold above.
            try:
                deduct_out = await execute_activity(
                    TemporalActivityInterface.avatar_realtime_deduct_quota_activity,
                    AvatarRealtimeDeductQuotaActivityInput(
                        video_id=video_id,
                        stream_id=stream_id,
                        end_reason=end_reason,
                        username=input.username,
                        space_id=input.space_id,
                    ),
                    task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                    retry_policy=no_retry,
                    start_to_close_timeout=_FINALLY_ACTIVITY_TIMEOUT,
                    summary="Settle avatar-realtime quota on actual KVS duration",
                )
                deducted_duration_sec = deduct_out.duration_sec
            except Exception:
                workflow.logger.exception("Failed to settle avatar realtime quota")

            # Update pacific video record. Status reflects whether anything
            # actually got produced.
            status = PacificVideoStatus.COMPLETED.value if deducted_duration_sec > 0 and not propagate_exception else PacificVideoStatus.FAILED.value
            try:
                await execute_activity(
                    TemporalActivityInterface.avatar_realtime_update_pacific_video_activity,
                    AvatarRealtimeUpdatePacificVideoActivityInput(
                        video_id=video_id,
                        video_url=video_url,
                        duration=deducted_duration_sec,
                        status=status,
                        username=input.username,
                        space_id=input.space_id,
                    ),
                    task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_CPU_QUEUE, input.is_canary).value,
                    retry_policy=no_retry,
                    start_to_close_timeout=_FINALLY_ACTIVITY_TIMEOUT,
                    summary="Update pacific video with final URL and duration",
                )
            except Exception:
                workflow.logger.exception("Failed to update pacific video record")

        if propagate_exception is not None:
            raise propagate_exception

        return AvatarRealtimeWorkflowOutput(
            video_url=video_url or None,
            duration=deducted_duration_sec,
            end_reason=end_reason,
        )

    @workflow.run
    async def run(self, input: AvatarRealtimeWorkflowInput) -> AvatarRealtimeWorkflowOutput:
        return await self.run_activities(input)
