"""Periodic quota-hold activity for Avatar Realtime.

Maintains a Redis hash `quota_held:{space_id}` whose fields are workflow IDs
and values are the cumulative credits held for that session. Each periodic
call adds `hold_sec` worth of credits (converted via the existing Avatar IV
billing rate) to this session's field, if total holds across the space leave
the user's balance non-negative.

Optionally gates the hold on KVS having ingested at least one fragment for
the inference stream — so a session that never produces video is not billed.

Helpers (Redis, KVS, balance read) live inline because this is experimental.
Promote to movio/common/service/payment/ once the pattern stabilises.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import boto3
from temporalio import activity

from core.cache.base import get_redis_cache
from heygen.temporal.activity.core.registry import TemporalCoreActivity
from heygen.temporal.model.avatar_realtime import AvatarRealtimeHoldQuotaActivityInput, AvatarRealtimeHoldQuotaActivityOutput
from movio.common.service.payment.quota_deduction_strategy import AvatarRealtimeAPIDeductStrategy
from movio.model.quota import QuotaFeature

logger = logging.getLogger(__name__)


def _redis_key(space_id: str) -> str:
    return f"quota_held:{space_id}"


def _hvals_sum(space_id: str) -> int:
    """Sum every in-flight session's held credits for this space."""
    redis = get_redis_cache()
    raw = redis.hvals(_redis_key(space_id))
    # get_redis_cache() returns a sync client; redis-py's stubs type hvals
    # with a union including Awaitable that ty can't narrow at this call site.
    values: list = []
    if raw and hasattr(raw, "__iter__"):
        values = list(raw)  # ty: ignore[invalid-argument-type]
    total = 0
    for v in values:
        try:
            total += int(v)  # ty: ignore[invalid-argument-type]
        except (ValueError, TypeError):
            # Skip malformed fields rather than crashing the activity. Real
            # writers only ever HINCRBY integers; anything else is corruption
            # we can't reason about anyway.
            continue
    return total


def _hincrby_and_expire(space_id: str, workflow_id: str, increment: int, ttl_sec: int) -> None:
    redis = get_redis_cache()
    key = _redis_key(space_id)
    redis.hincrby(key, workflow_id, increment)
    redis.expire(key, ttl_sec)


def _read_balance_credits(space_id: str, feature: QuotaFeature) -> int:
    """Sum unexpired remaining quota for this space + feature."""
    from craft.modules.movio.service.quota_service import list_available_quotas

    quotas = list_available_quotas(space_id=space_id, feature=feature, check_subspace=True) or []
    return sum(int(q.remain or 0) for q in quotas)


def _credits_for_seconds(space_id: str, hold_sec: int) -> int:
    """Convert seconds of avatar runtime to API quota via the same strategy
    the final settle deduct will use, so reservations match the final bill."""
    strategy = AvatarRealtimeAPIDeductStrategy(
        id="hold_check",
        duration=hold_sec,
        space_id=space_id,
    )
    return int(strategy.calculate_quota_to_deduct())


def _kvs_has_first_fragment(stream_id: str) -> bool:
    """Return True iff at least one fragment has been ingested into the KVS stream."""
    kvs = boto3.client("kinesisvideo")
    try:
        endpoint = kvs.get_data_endpoint(StreamName=stream_id, APIName="LIST_FRAGMENTS")["DataEndpoint"]
    except Exception:
        logger.exception("Failed to resolve KVS data endpoint for stream %s", stream_id)
        return False

    archived = boto3.client("kinesis-video-archived-media", endpoint_url=endpoint)
    try:
        resp = archived.list_fragments(
            StreamName=stream_id,
            MaxResults=1,
            FragmentSelector={
                "FragmentSelectorType": "SERVER_TIMESTAMP",
                "TimestampRange": {
                    "StartTimestamp": datetime(2020, 1, 1, tzinfo=timezone.utc),
                    "EndTimestamp": datetime.now(timezone.utc) + timedelta(minutes=1),
                },
            },
        )
    except Exception:
        logger.exception("KVS list_fragments failed for stream %s", stream_id)
        return False
    return bool(resp.get("Fragments"))


class AvatarRealtimeHoldQuotaActivity:
    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_HOLD_QUOTA)
    def avatar_realtime_hold_quota_activity(self, input: AvatarRealtimeHoldQuotaActivityInput) -> AvatarRealtimeHoldQuotaActivityOutput:
        frames_started_local: Optional[bool] = None
        if input.check_frames:
            if not input.stream_id:
                logger.warning("hold_quota_activity: check_frames=True but no stream_id; skipping hold")
                return AvatarRealtimeHoldQuotaActivityOutput(held=False, frames_started=False)
            if not _kvs_has_first_fragment(input.stream_id):
                logger.info(
                    "quota hold skipped (no frames yet): space=%s wf=%s stream_id=%s",
                    input.space_id,
                    input.workflow_id,
                    input.stream_id,
                )
                return AvatarRealtimeHoldQuotaActivityOutput(held=False, frames_started=False)
            frames_started_local = True

        additional_credits = _credits_for_seconds(input.space_id, input.hold_sec)
        balance = _read_balance_credits(input.space_id, QuotaFeature.API)
        aggregate = _hvals_sum(input.space_id)

        if balance < aggregate + additional_credits:
            logger.info(
                "quota hold denied: space=%s wf=%s balance=%d aggregate=%d need=%d",
                input.space_id,
                input.workflow_id,
                balance,
                aggregate,
                additional_credits,
            )
            return AvatarRealtimeHoldQuotaActivityOutput(held=False, frames_started=frames_started_local or True)

        _hincrby_and_expire(input.space_id, input.workflow_id, additional_credits, input.ttl_sec)
        logger.info(
            "quota hold granted: space=%s wf=%s held=+%d quota for %ds window (balance=%d aggregate_after=%d)",
            input.space_id,
            input.workflow_id,
            additional_credits,
            input.hold_sec,
            balance,
            aggregate + additional_credits,
        )
        return AvatarRealtimeHoldQuotaActivityOutput(held=True, frames_started=frames_started_local or True)
