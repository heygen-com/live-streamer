"""Business logic for the Avatar Realtime V3 API."""

import asyncio
import logging
import math
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Optional, Union

from core.common.common import APIStatusCode
from heygen.services.workflow_service.temporal.client import TemporalServiceClient
from heygen.temporal.workflow.model.workflow_type import WorkflowType
from heygen.transactions.common.pacific_video import tx_insert_pacific_video
from movio.api_service.app.api_types.avatar_realtime_v3_dto import (
    AvatarRealtimeStatusResponse,
    CreateAvatarRealtimeAudio,
    CreateAvatarRealtimeTextStream,
    CreateAvatarRealtimeTTS,
)
from movio.common.exceptions import MovioException
from movio.common.module.nacos.config import GROUP_NORMAL, NacosConfigKeys
from movio.common.module.nacos.mynacos import get_nacos_client
from movio.common.service.payment.quota_deduction_strategy import APIDurationFactors

if TYPE_CHECKING:
    from heygen.temporal.model.common import Voice

logger = logging.getLogger(__name__)

_UNITS_PER_MINUTE = 150  # words for Latin scripts, characters for CJK
_FALLBACK_ESTIMATED_DURATION_SEC = 60

# Workflow's renewer loop holds in 60s windows. Require the user to be able to
# afford at least one window's worth of quota before we even start the session
# — otherwise the workflow would just turn around and write the abort sentinel
# at its first hold tick anyway.
_MIN_REQUIRED_DURATION_SEC = 60

# Fail-open default for global concurrency cap when Nacos is unavailable, returns
# a non-positive value, or the live Temporal count query times out / errors.
_DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS = 100
_CONCURRENCY_COUNT_TIMEOUT_SEC = 2.0

# Fallback per-session runtime cap when the Nacos config is unavailable or
# malformed. Matches AvatarRealtimeWorkflowInput.max_session_time default so
# the workflow behavior is unchanged on a Nacos outage.
_DEFAULT_MAX_SESSION_DURATION_SEC = 3600


def _estimate_tts_duration(text: str) -> float:
    """Estimate TTS duration from text at ~150 units per minute.

    For space-segmented languages (English, etc.): counts words.
    For CJK (Chinese, Japanese, Korean, Thai, etc.): counts characters,
    matching the logic in lib/video_dub text_unit_num().
    """
    text = text.strip()
    if not text:
        return _FALLBACK_ESTIMATED_DURATION_SEC

    # Detect if text is predominantly CJK/Thai/Khmer/Lao (no-space languages)
    cjk_count = sum(1 for ch in text if _is_no_space_char(ch))
    total_non_space = sum(1 for ch in text if ch != " ")

    if total_non_space > 0 and cjk_count / total_non_space > 0.5:
        # Character-based counting (exclude spaces), same as text_unit_num for CJK
        unit_count = total_non_space
    else:
        # Word-based counting for Latin/space-segmented languages
        unit_count = len(text.split())

    if unit_count > 0:
        return unit_count / _UNITS_PER_MINUTE * 60.0
    return _FALLBACK_ESTIMATED_DURATION_SEC


def _is_no_space_char(ch: str) -> bool:
    """Check if a character belongs to a CJK/Thai/Khmer/Lao script (no-space languages)."""
    cp = ord(ch)
    return (
        (0x4E00 <= cp <= 0x9FFF)  # CJK Unified Ideographs
        or (0x3400 <= cp <= 0x4DBF)  # CJK Extension A
        or (0x3040 <= cp <= 0x309F)  # Hiragana
        or (0x30A0 <= cp <= 0x30FF)  # Katakana
        or (0xAC00 <= cp <= 0xD7AF)  # Hangul Syllables
        or (0x0E00 <= cp <= 0x0E7F)  # Thai
        or (0x0E80 <= cp <= 0x0EFF)  # Lao
        or (0x1780 <= cp <= 0x17FF)  # Khmer
    )


def _estimate_audio_duration(text: Optional[str], audio_url: Optional[str]) -> float:
    """Estimate audio duration for quota pre-check.

    For TTS: estimate from text units at 150 units/min (words for Latin, characters for CJK).
    For audio URL: probe container metadata via ffprobe (reads only headers, no full download).
    Falls back to 60 seconds if estimation fails.
    """
    if text is not None:
        return _estimate_tts_duration(text)

    if audio_url is not None:
        try:
            import json
            import subprocess

            result = subprocess.run(
                ["ffprobe", "-show_format", "-of", "json", audio_url],
                capture_output=True,
                timeout=3,
            )
            if result.returncode == 0:
                fmt = json.loads(result.stdout).get("format", {})
                duration_str = fmt.get("duration")
                if duration_str is not None:
                    duration = float(duration_str)
                    start_time = float(fmt.get("start_time", "0"))
                    return max(duration - start_time, 1.0)
        except Exception:
            logger.warning("Failed to probe audio duration from URL, using fallback estimate", extra={"audio_url": audio_url})

    return _FALLBACK_ESTIMATED_DURATION_SEC


def _resolve_audio_url(variant: CreateAvatarRealtimeAudio, username: str, space_id: str) -> str:
    """Resolve an AssetInput to a plain audio URL string."""
    from movio.api_service.app.api_types.asset_input import AssetBase64, AssetId, AssetUrl

    audio = variant.audio
    if isinstance(audio, AssetUrl):
        return audio.url
    elif isinstance(audio, AssetId):
        from movio.upload_service.app.utils.heygen_s3 import heygen_s3

        from core.db.droplet.db_session import read_only_session_scope
        from db.droplet.daos.movio_asset import MovioAssetDao
        from db.droplet.daos.movio_audio import MovioAudioDao

        with read_only_session_scope() as session:
            asset = MovioAssetDao().get_by_id_or_none(session, audio.asset_id, space_id)
            if asset is None:
                raise MovioException(
                    api_status=APIStatusCode.ASSET_NOT_FOUND,
                    http_status=HTTPStatus.NOT_FOUND,
                    msg=f"Audio asset not found: {audio.asset_id}",
                )
            audio_record = MovioAudioDao().get_by_id_or_none(session, asset.file_id)
        if audio_record is None:
            raise MovioException(
                api_status=APIStatusCode.RESOURCE_NOT_FOUND,
                http_status=HTTPStatus.NOT_FOUND,
                msg="Audio not found",
            )
        return heygen_s3.generate_public_url(audio_record.key)
    elif isinstance(audio, AssetBase64):
        from movio.api_service.app.service.asset_resolution import decode_and_upload_base64

        return decode_and_upload_base64(audio.data, audio.media_type, 0, username, space_id)
    else:
        raise MovioException(
            api_status=APIStatusCode.INVALID_PARAMETER,
            http_status=HTTPStatus.BAD_REQUEST,
            msg="Unsupported audio input type.",
        )


def _resolve_max_session_duration(tier: Optional[str], space_id: Optional[str]) -> int:
    """Read the configured per-session runtime cap from Nacos.

    Config shape (JSON):
        {
            "default": 3600,
            "tiers": {"free": 1800, "pro": 3600, "enterprise": 7200},
            "spaces": {"abc123": 5400}
        }

    Resolution priority: spaces[space_id] > tiers[tier] > default >
    _DEFAULT_MAX_SESSION_DURATION_SEC. Any malformed value (non-int, <= 0)
    is ignored and the next layer is consulted.

    Fail-open: on Nacos error, returns the fallback default so streaming
    creation isn't broken by a config-system outage.
    """
    try:
        cfg = get_nacos_client().get_object(NacosConfigKeys.AVATAR_REALTIME_MAX_SESSION_DURATION, GROUP_NORMAL)
    except Exception:
        logger.warning("avatar_realtime.max_session_duration_nacos_failed", exc_info=True)
        return _DEFAULT_MAX_SESSION_DURATION_SEC

    if not isinstance(cfg, dict):
        return _DEFAULT_MAX_SESSION_DURATION_SEC

    def _coerce_positive_int(v: Any) -> Optional[int]:
        try:
            n = int(v)
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None

    if space_id:
        spaces = cfg.get("spaces")
        if isinstance(spaces, dict):
            value = _coerce_positive_int(spaces.get(space_id))
            if value is not None:
                return value

    if tier:
        tiers = cfg.get("tiers")
        if isinstance(tiers, dict):
            value = _coerce_positive_int(tiers.get(tier))
            if value is not None:
                return value

    default = _coerce_positive_int(cfg.get("default"))
    if default is not None:
        return default
    return _DEFAULT_MAX_SESSION_DURATION_SEC


def _get_max_concurrent_streams() -> int:
    """Read the configured global concurrency cap from Nacos.

    Returns the fail-open default if Nacos is unavailable or returns a
    non-positive value. A non-positive value is treated as "unconfigured"
    rather than "disabled" — operators flip a positive number to enable.
    """
    try:
        value = get_nacos_client().get_int(NacosConfigKeys.AVATAR_STREAMING_MAX_CONCURRENT_WORKFLOWS, GROUP_NORMAL)
    except Exception:
        logger.warning("avatar_stream.concurrency_limit_nacos_failed", exc_info=True)
        return _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS

    if value is None or value <= 0:
        return _DEFAULT_MAX_CONCURRENT_AVATAR_STREAMS
    return value


def _count_running_avatar_realtime_workflows(workflow_type: str) -> int:
    """Query Temporal for the number of currently running workflows of the given type.

    Bridges from gevent-based sync Flask into async Temporal SDK via ``asyncio.run``,
    matching the precedent in ``movio/api_service/app/controller/avatar.py``.
    Wrapped in ``asyncio.wait_for`` so a hung gRPC call cannot stall the request
    beyond the configured timeout.
    """

    async def _query() -> int:
        client = TemporalServiceClient()
        await client.connect()
        return await client.count_running_workflows(workflow_type)

    return asyncio.run(asyncio.wait_for(_query(), timeout=_CONCURRENCY_COUNT_TIMEOUT_SEC))


def _check_global_concurrency_limit() -> None:
    """Enforce the global concurrency cap on avatar streaming workflows.

    Fail-open: any error reading Nacos or querying Temporal logs a warning and
    allows the request through, so an upstream outage cannot break stream creation.
    The check result is logged on every call (allowed or rejected) for observability.
    """
    workflow_type = WorkflowType.AVATAR_REALTIME.value
    limit = _get_max_concurrent_streams()

    try:
        running = _count_running_avatar_realtime_workflows(workflow_type)
    except Exception:
        logger.warning(
            "avatar_stream.concurrency_check_failed_fail_open",
            extra={"workflow_type": workflow_type, "limit": limit},
            exc_info=True,
        )
        return

    rejected = running >= limit
    logger.info(
        "avatar_stream.concurrency_check",
        extra={
            "workflow_type": workflow_type,
            "running": running,
            "limit": limit,
            "rejected": rejected,
        },
    )

    if rejected:
        raise MovioException(
            api_status=APIStatusCode.MOVIO_API_EXCEED_RATE_LIMIT,
            http_status=HTTPStatus.TOO_MANY_REQUESTS,
            msg=f"Avatar streaming concurrency limit reached ({running}/{limit}). Please retry shortly.",
        )


def create_avatar_realtime_session(
    username: str,
    space_id: str,
    body: Union[CreateAvatarRealtimeTTS, CreateAvatarRealtimeAudio, CreateAvatarRealtimeTextStream],
) -> str:
    """Create an avatar streaming session by starting the AvatarRealtimeWorkflow.

    Returns the stream_id (which is also the workflow_id).
    """
    from core.db.common.id_generator import generate_uuid_id
    from heygen.core.common.clients.posthog import get_posthog_client
    from heygen.core.common.clients.workflow_service import create_workflow
    from heygen.core.models.posthog.posthog_schema import PosthogExperiment
    from heygen.services.workflow_service.schemas.workflow import WorkflowSource
    from heygen.temporal.common.queue import TemporalQueue, resolve_task_queue
    from heygen.temporal.model.avatar_realtime import AvatarRealtimeWorkflowInput
    from heygen.temporal.workflow.model.workflow_type import WorkflowType
    from movio.api_service.app.service.avatar_realtime_text_stream import append_delta, register_session, stream_key
    from movio.api_service.app.service.videos import AvatarType, lookup_avatar
    from movio.common.service.payment.space import get_space_tier

    # 0. Feature gate
    if not get_posthog_client().get_enabled(PosthogExperiment.ENABLE_AVATAR_STREAMING, username):
        raise MovioException(
            api_status=APIStatusCode.RESOURCE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg="Not found.",
        )

    # 0.5. Global concurrency cap — reject early before DB writes / quota checks.
    _check_global_concurrency_limit()

    # 1. Look up the avatar and validate type
    result = lookup_avatar(body.avatar_id, username, space_id)

    if result.avatar_type != AvatarType.PHOTO:
        raise MovioException(
            api_status=APIStatusCode.INVALID_PARAMETER,
            http_status=HTTPStatus.BAD_REQUEST,
            msg="Streaming is only supported for photo avatars.",
        )

    # 2. Extract source image URL from PhotarData
    marshaled = result.marshaled_data
    image_url = getattr(marshaled, "image_url", None)
    if image_url is None:
        raise MovioException(
            api_status=APIStatusCode.INVALID_PARAMETER,
            http_status=HTTPStatus.BAD_REQUEST,
            msg="Streaming is only supported for photo avatars.",
        )
    source_image_url = str(image_url)

    # 3. Generate stream_id early — text_stream variant needs it to allocate Redis keys
    stream_id = generate_uuid_id()

    # 4. Build audio fields based on variant type
    text: Optional[str] = None
    voice: Optional[Voice] = None
    audio_url: Optional[str] = None
    text_stream_key: Optional[str] = None

    if isinstance(body, CreateAvatarRealtimeTTS):
        text = body.text
        voice = _resolve_voice(body.voice_id)
    elif isinstance(body, CreateAvatarRealtimeTextStream):
        voice = _resolve_voice(body.voice_id)
        text_stream_key = stream_key(stream_id)
    else:
        audio_url = _resolve_audio_url(body, username, space_id)

    # 5. Check API quota availability
    tier = get_space_tier(space_id)

    from movio.common.service.payment.quota_deduction import has_enough_quota  # noqa: E402
    from movio.model.quota import QuotaFeature  # noqa: E402

    # For tts and audio variants we can estimate the duration from the input
    # (text length or ffprobe-on-headers) and gate on roughly that amount of
    # quota. The text_stream variant has no duration upfront — text trickles in
    # over time — so we require at least one hold-window (60s) of quota, which
    # matches what the workflow's renewer would try to hold on its first tick.
    if text_stream_key is not None:
        estimated_duration: float = _MIN_REQUIRED_DURATION_SEC
    else:
        estimated_duration = _estimate_audio_duration(text, audio_url)
    estimated_credits = int(math.ceil(estimated_duration * APIDurationFactors.AVATAR_REALTIME_API_DURATION_FACTOR))
    estimated_credits = max(estimated_credits, 1)

    has_enough, left_quota = has_enough_quota(tier, space_id, estimated_credits, QuotaFeature.API)
    if not has_enough:
        raise MovioException(
            api_status=APIStatusCode.QUOTA_LIMIT,
            http_status=HTTPStatus.PAYMENT_REQUIRED,
            msg=f"Insufficient API quota for avatar streaming. Required: ~{estimated_credits}, available: {int(left_quota)}",
        )

    # 6. Create PacificVideo record (PROCESSING)
    image_width = getattr(marshaled, "image_width", 0)
    image_height = getattr(marshaled, "image_height", 0)
    _create_pacific_video_record(stream_id, username, space_id, image_width, image_height)

    # 7. Record ingest ownership in Redis so the text-append endpoint can verify
    # the caller without per-delta workflow-service / DB lookups.
    if text_stream_key is not None:
        register_session(stream_id, space_id)

    # 8. Build workflow input and submit
    max_session_time = _resolve_max_session_duration(tier, space_id)
    workflow_input = AvatarRealtimeWorkflowInput(
        username=username,
        space_id=space_id,
        tier=tier,
        text=text,
        voice=voice,
        audio_url=audio_url,
        text_stream_key=text_stream_key,
        source_image_url=source_image_url,
        avatar_id=body.avatar_id,
        stream_id=stream_id,
        video_id=stream_id,
        max_session_time=max_session_time,
    )

    create_workflow(
        workflow_id=stream_id,
        workflow_type=WorkflowType.AVATAR_REALTIME,
        input=workflow_input,
        source=WorkflowSource.API,
        task_queue=resolve_task_queue(TemporalQueue.AVATAR_REALTIME_WORKFLOW_QUEUE).value,
    )

    # Seed the Redis text stream with the initial text the caller provided.
    # The emitter's XREAD picks it up as soon as the activity starts, so the
    # avatar has audio to play before any further deltas arrive — and the
    # session is never created in a zero-content state that would trip the
    # idle-timeout watchdog immediately.
    if isinstance(body, CreateAvatarRealtimeTextStream):
        append_delta(stream_id, body.text, final=False)

    return stream_id


def _resolve_voice(voice_id: str) -> "Voice":
    """Look up a voice by ID, raising MovioException if not found."""
    from core.db.droplet.db_session import read_only_session_scope
    from db.droplet.daos.voice import VoiceDao
    from heygen.temporal.model.common import Voice

    with read_only_session_scope() as session:
        db_voice = VoiceDao().get_by_voice_id(session, voice_id)
    if db_voice is None:
        raise MovioException(
            api_status=APIStatusCode.VOICE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg=f"Voice not found: {voice_id}",
        )
    return Voice(voice_id=voice_id)


def append_avatar_realtime_text_delta(stream_id: str, space_id: str, delta: str, final: bool) -> int:
    """Append a text delta to a streaming session's input buffer.

    Verifies the caller owns the session, rejects appends after `final: true`,
    then forwards the delta to the per-session Redis stream tailed by the
    Temporal emitter activity. Returns cumulative buffered bytes.
    """
    from movio.api_service.app.service.avatar_realtime_text_stream import append_delta, get_owner_space, is_closed

    owner = get_owner_space(stream_id)
    if owner is None or owner != space_id:
        # 404 (not 403) so we don't leak existence to non-owners.
        raise MovioException(
            api_status=APIStatusCode.RESOURCE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg=f"Streaming session not found: {stream_id}",
        )

    if is_closed(stream_id):
        raise MovioException(
            api_status=APIStatusCode.INVALID_PARAMETER,
            http_status=HTTPStatus.GONE,
            msg="Streaming session input is already closed.",
        )

    return append_delta(stream_id, delta, final)


def _create_pacific_video_record(video_id: str, username: str, space_id: str, image_width: int, image_height: int) -> None:
    """Create a PacificVideo record in PROCESSING status for the avatar streaming session."""
    from datetime import datetime, timezone

    from core.db.droplet.model import PacificVideoSourceType, PacificVideoStatus
    from db.droplet.models.movio_video import MovioVideo
    from db.droplet.models.pacific_video import PacificVideo
    from movio.model.movio_file import MovioFilePipeline
    from movio.model.v2v import AvatarIVModel, AvatarIVResolution

    # Use avatar image dimensions for orientation, resolution constant for pixel size
    resolution = AvatarIVResolution._720p
    is_portrait = image_height > image_width if (image_width > 0 and image_height > 0) else False
    orientation = "portrait" if is_portrait else "landscape"
    ratio = "9:16" if is_portrait else "16:9"
    width = resolution.to_height() if is_portrait else resolution.to_width()  # 720 wide for portrait
    height = resolution.to_width() if is_portrait else resolution.to_height()  # 1280 tall for portrait

    now = datetime.now(timezone.utc)

    # Label the video as Avatar IV so the projects page surfaces the right engine
    # badge. Mirrors the (avatar_iv_meta + scene_engines) pair used by the regular
    # Avatar IV generate-video path — the model is the same turbo edge model the
    # AvatarRealtimeWorkflow picks via AvatarIVModel.get_latest_turbo_model().
    avatar_iv_model = AvatarIVModel.get_latest_turbo_model()
    video = PacificVideo(
        video_id=video_id,
        username=username,
        space_id=space_id,
        status=PacificVideoStatus.PROCESSING.value,
        title="Avatar Realtime Video",
        video_url="",
        source_type=PacificVideoSourceType.AVATAR_REALTIME.value,
        orientation=orientation,
        ratio=ratio,
        meta={
            "from_movio_api": True,
            "width": width,
            "height": height,
            "avatar_iv_meta": {"model": avatar_iv_model.value},
            "scene_engines": [{"scene": 1, "model": avatar_iv_model.value}],
        },
        created_ts=now,
        updated_ts=now,
        generated_at=now,
    )

    movio_video = MovioVideo(
        id=video_id,
        flow_id=video_id,
        key=video_id,
        pipeline=MovioFilePipeline.PACIFIC_VIDEO.value,
        meta={"variants": {}},
        properties={"width": width, "height": height},
    )

    from core.db.droplet.db_session import session_scope
    from db.droplet.daos.movio_video import MovioVideoDao

    with session_scope() as session:
        MovioVideoDao().create(session, movio_video)
        tx_insert_pacific_video(video=video, session=session)


_KVS_ORIGIN_HOST = "b-54c7cb80.kinesisvideo.us-east-2.amazonaws.com"
_STREAM_PROXY_HOST = "stream.heygen.com"


def _rewrite_kvs_hls_url(hls_url: str) -> str:
    """Replace known KVS origin host with stream.heygen.com proxy.

    Only rewrites if the host is exactly b-54c7cb80.kinesisvideo.us-east-2.amazonaws.com.
    Any other host (including other KVS endpoints) is returned as-is.
    """
    from urllib.parse import urlparse, urlunparse

    parsed = urlparse(hls_url)
    if parsed.hostname == _KVS_ORIGIN_HOST:
        return urlunparse(parsed._replace(netloc=_STREAM_PROXY_HOST))
    return hls_url


def get_avatar_realtime_session(stream_id: str, username: str, space_id: str) -> AvatarRealtimeStatusResponse:
    """Get the status of a streaming session.

    Always verifies workflow ownership before exposing any data (including
    the HLS URL) to prevent cross-tenant information leakage.
    """
    from heygen.core.common.clients.workflow_service import WorkflowService
    from heygen.services.workflow_service.schemas.common import ExecutionStatus
    from lib.streaming.client import AmazonKVSClient

    # 1. Resolve workflow and verify ownership
    workflow_service = WorkflowService()
    workflow = workflow_service.get_workflow(stream_id)

    if workflow is None:
        raise MovioException(
            api_status=APIStatusCode.RESOURCE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg=f"Streaming session not found: {stream_id}",
        )

    if workflow.space_id != space_id:
        raise MovioException(
            api_status=APIStatusCode.RESOURCE_NOT_FOUND,
            http_status=HTTPStatus.NOT_FOUND,
            msg=f"Streaming session not found: {stream_id}",
        )

    # 2. Check for failure before attempting KVS
    if workflow.execution_status in (ExecutionStatus.FAILED, ExecutionStatus.CANCELLED):
        error_message = "Streaming workflow failed."
        if workflow.result_message:
            error_message = workflow.result_message
        return AvatarRealtimeStatusResponse(
            stream_id=stream_id,
            status="error",
            error_message=error_message,
        )

    # 2.5. If the workflow has completed, the KVS stream is closed and the
    # session is terminal — return "completed" instead of falling back to
    # "pending" after the KVS probe fails. Surface end_reason from the
    # workflow output so callers can tell a clean producer-final from an
    # idle-timeout finalize.
    if workflow.execution_status == ExecutionStatus.COMPLETED:
        end_reason: Optional[str] = None
        if workflow.output is not None:
            output_dict = workflow.output.model_dump()
            raw_reason = output_dict.get("end_reason")
            if isinstance(raw_reason, str):
                end_reason = raw_reason
        return AvatarRealtimeStatusResponse(
            stream_id=stream_id,
            status="completed",
            end_reason=end_reason,
        )

    # 3. Try HLS — if KVS has the stream, return the URL
    try:
        kvs_client = AmazonKVSClient()
        hls_url = kvs_client.get_hls_streaming_session_url(stream_name=stream_id)
        hls_url = _rewrite_kvs_hls_url(hls_url)

        # Measure time from workflow creation to client fetching the HLS link
        from datetime import datetime, timezone

        from core.monitoring.stats import stats

        now = datetime.now(timezone.utc)
        created_at = workflow.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        fetch_time_sec = (now - created_at).total_seconds()
        stats.distribution("avatar_stream.client_fetch_time", fetch_time_sec)
        logger.info("avatar_stream.client_fetch_time stream_id=%s fetch_time_sec=%.2f", stream_id, fetch_time_sec)

        logger.info(
            "avatar_stream.hls_returned",
            extra={"stream_id": stream_id, "hls_url": hls_url},
        )

        return AvatarRealtimeStatusResponse(
            stream_id=stream_id,
            status="streaming",
            hls_url=hls_url,
        )
    except Exception:
        logger.debug("KVS stream not ready for %s, falling back to workflow status", stream_id)

    # 4. WAITING, SCHEDULED, RUNNING, COMPLETED (but KVS not ready yet)
    return AvatarRealtimeStatusResponse(
        stream_id=stream_id,
        status="pending",
    )
