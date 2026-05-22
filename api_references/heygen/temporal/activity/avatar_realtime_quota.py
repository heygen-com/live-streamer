"""Activities for Avatar Streaming quota deduction and pacific video updates."""

import logging
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any, Dict, Optional

import boto3
from temporalio import activity

from core.common.common import APIStatusCode
from core.db.droplet.db_session import read_only_session_scope
from craft.utils.movio_utils import is_v2_paid_space
from db.droplet.daos.movio_user import MovioUserDao
from db.droplet.daos.pacific_video import PacificVideoDao
from heygen.temporal.activity.core.registry import TemporalCoreActivity
from heygen.temporal.model.avatar_realtime import (
    IDLE_TIMEOUT_BILL_EXTRA_SEC,
    AvatarRealtimeDeductQuotaActivityInput,
    AvatarRealtimeDeductQuotaActivityOutput,
    AvatarRealtimeUpdatePacificVideoActivityInput,
    AvatarRealtimeUpdatePacificVideoActivityOutput,
)
from heygen.transactions.common.pacific_video import tx_update_pacific_video
from movio.common.exceptions import MovioException
from movio.common.service.payment.quota_deduction import deduct_api_quota_with_bill
from movio.common.service.payment.quota_deduction_strategy import AvatarRealtimeAPIDeductStrategy

logger = logging.getLogger(__name__)

# After inference closes the KVS stream, the last few fragments take a moment
# to commit to the index. Retry once after a short pause if the first probe
# returns 0 so we don't bill 0 for an otherwise successful session.
_KVS_DURATION_RETRY_DELAY_SEC = 5.0


def _kvs_total_duration_sec(stream_id: str) -> float:
    """Sum FragmentLengthInMilliseconds across all KVS fragments for the stream.

    Paginates until exhausted. Returns 0.0 on any boto3 failure rather than
    raising — the caller decides what to do with a zero duration (typically:
    skip the deduct).
    """
    try:
        kvs = boto3.client("kinesisvideo")
        endpoint = kvs.get_data_endpoint(StreamName=stream_id, APIName="LIST_FRAGMENTS")["DataEndpoint"]
    except Exception:
        logger.exception("Failed to resolve KVS data endpoint for stream %s", stream_id)
        return 0.0

    archived = boto3.client("kinesis-video-archived-media", endpoint_url=endpoint)
    total_ms = 0
    next_token: Optional[str] = None
    selector = {
        "FragmentSelectorType": "SERVER_TIMESTAMP",
        "TimestampRange": {
            "StartTimestamp": datetime(2020, 1, 1, tzinfo=timezone.utc),
            "EndTimestamp": datetime.now(timezone.utc) + timedelta(minutes=1),
        },
    }
    while True:
        kwargs: Dict[str, Any] = {"StreamName": stream_id, "MaxResults": 1000, "FragmentSelector": selector}
        if next_token:
            kwargs["NextToken"] = next_token
        try:
            resp = archived.list_fragments(**kwargs)
        except Exception:
            logger.exception("KVS list_fragments failed for stream %s", stream_id)
            return 0.0
        for frag in resp.get("Fragments", []):
            total_ms += int(frag.get("FragmentLengthInMilliseconds", 0))
        next_token = resp.get("NextToken")
        if not next_token:
            break
    return total_ms / 1000.0


class AvatarRealtimeQuotaActivity:
    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_DEDUCT_QUOTA)
    def avatar_realtime_deduct_quota_activity(self, input: AvatarRealtimeDeductQuotaActivityInput) -> AvatarRealtimeDeductQuotaActivityOutput:
        """Settle API quota for an Avatar Realtime session.

        Probes KVS for the total streamed duration (source of truth) and
        deducts credits for it. Returns 0 credits if no fragments are visible
        — that's a session that never produced video, so nothing to bill.
        """
        username = input.username
        space_id = input.space_id

        if not username or not space_id:
            raise MovioException(
                api_status=APIStatusCode.WORKFLOW_VALIDATION_ERROR,
                http_status=HTTPStatus.INTERNAL_SERVER_ERROR,
                msg="Username or space_id is not provided",
            )

        duration_sec = _kvs_total_duration_sec(input.stream_id)
        if duration_sec <= 0:
            # Fragments take a beat to commit after inference closes the
            # stream — retry once before declaring this a 0-duration session.
            time.sleep(_KVS_DURATION_RETRY_DELAY_SEC)
            duration_sec = _kvs_total_duration_sec(input.stream_id)

        if duration_sec <= 0:
            logger.info("KVS reports 0s for stream %s; skipping deduct", input.stream_id)
            return AvatarRealtimeDeductQuotaActivityOutput(quota_deducted=0, duration_sec=0.0)

        # If the text_stream emitter exited via idle-timeout, bill the watchdog
        # wait window — inference and the workflow stayed up that long waiting
        # for the producer, and we don't want to silently absorb that cost.
        if input.end_reason == "idle_timeout":
            duration_sec += IDLE_TIMEOUT_BILL_EXTRA_SEC
            logger.info(
                "Idle-timeout surcharge: +%ds billed for stream %s (total %.2fs)",
                IDLE_TIMEOUT_BILL_EXTRA_SEC,
                input.stream_id,
                duration_sec,
            )

        with read_only_session_scope() as session:
            user = MovioUserDao().get_by_username(session, username, include_deleted=False)

        if not user:
            raise MovioException(
                api_status=APIStatusCode.USER_DELETED,
                http_status=HTTPStatus.BAD_REQUEST,
                msg="User not found or deleted",
            )

        strategy = AvatarRealtimeAPIDeductStrategy(
            id=input.video_id,
            duration=int(duration_sec),
            space_id=space_id,
        )

        quota_deducted = deduct_api_quota_with_bill(
            user=user,
            space_id=space_id,
            strategy=strategy,
            video_id=input.video_id,
            video_title=f"Avatar Realtime - {input.video_id}",
            duration=duration_sec,
            extra_meta={"scene_type": "avatar_realtime"},
        )

        logger.info(
            f"Deducted {quota_deducted} API quota for avatar streaming "
            f"video_id={input.video_id} stream_id={input.stream_id} duration={duration_sec:.2f}s"
        )

        return AvatarRealtimeDeductQuotaActivityOutput(quota_deducted=quota_deducted, duration_sec=duration_sec)

    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_UPDATE_PACIFIC_VIDEO)
    def avatar_realtime_update_pacific_video_activity(
        self, input: AvatarRealtimeUpdatePacificVideoActivityInput
    ) -> AvatarRealtimeUpdatePacificVideoActivityOutput:
        """Update the pacific video record with final video URL, duration, and status."""
        update_dict: Dict[str, Any] = {
            "status": input.status,
            "video_url": input.video_url,
            "duration": input.duration,
        }

        if input.status == "completed":
            update_dict["completed_at"] = datetime.now(timezone.utc)
            if input.space_id and is_v2_paid_space(space_id=input.space_id, from_api=True):
                update_dict["is_paid"] = True

        with read_only_session_scope() as session:
            existing_pv = PacificVideoDao().get_by_id(session, input.video_id)
        tx_update_pacific_video(
            video_id=input.video_id,
            update_dict=update_dict,
            username=existing_pv.username if existing_pv else None,
        )

        logger.info(
            f"Updated pacific video {input.video_id}: status={input.status}, "
            f"duration={input.duration}, video_url={'set' if input.video_url else 'empty'}"
        )

        return AvatarRealtimeUpdatePacificVideoActivityOutput()
