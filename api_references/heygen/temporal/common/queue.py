from __future__ import annotations

import os
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from movio.model.v2v import AvatarIVModel


def _get_queue_name(queue_key: str, default_value: str) -> str:
    """Get queue name from environment variable with fallback to default value."""
    env_var_name = f"TEMPORAL_{queue_key}_QUEUE"
    return os.environ.get(env_var_name, default_value)


class TemporalQueue(str, Enum):
    SHARED_CPU_QUEUE = _get_queue_name("SHARED_CPU", "shared_cpu_queue")  # for lightweight async tasks.
    CPU_QUEUE = _get_queue_name("CPU", "cpu")  # for general cpu tasks.
    CPU_VEO_QUEUE = _get_queue_name("VEO_CPU", "veo_cpu")  # for general cpu tasks.
    CPU_CANARY_QUEUE = _get_queue_name("CPU_CANARY", "cpu_canary")  # for general cpu tasks in canary.
    HEYGEN_VIDEO_CPU_QUEUE = _get_queue_name("HEYGEN_VIDEO_CPU", "heygen_video_cpu")  # for heygen video cpu tasks.
    HEYGEN_VIDEO_CPU_CANARY_QUEUE = _get_queue_name("HEYGEN_VIDEO_CPU_CANARY", "heygen_video_cpu_canary")  # for heygen video cpu tasks in canary.
    HEYGEN_VIDEO_ASYNC_CPU_QUEUE = _get_queue_name("HEYGEN_VIDEO_ASYNC_CPU", "heygen_video_async_cpu")  # for heygen video async cpu tasks.
    HEYGEN_VIDEO_ASYNC_CPU_CANARY_QUEUE = _get_queue_name("HEYGEN_VIDEO_ASYNC_CPU_CANARY", "heygen_video_async_cpu_canary")
    HEYGEN_VIDEO_WORKFLOW_QUEUE = _get_queue_name("HEYGEN_VIDEO_WORKFLOW", "heygen_video_workflow")  # for heygen video workflow tasks.
    HEYGEN_VIDEO_WORKFLOW_CANARY_QUEUE = _get_queue_name("HEYGEN_VIDEO_WORKFLOW_CANARY", "heygen_video_workflow_canary")  # .
    # Remove CPU_PYDANTIC2_QUEUE after we migrate CPU_QUEUE to pydantic 2.x.x.
    CPU_PYDANTIC2_QUEUE = _get_queue_name("CPU_PYDANTIC2", "cpu_pydantic2")  # for general cpu tasks that requires pydantic 2.x.x.
    AVATAR_CPU_QUEUE = _get_queue_name("AVATAR_CPU", "avatar_cpu")  # for avatar domain cpu tasks.
    AVATAR_CPU_CANARY_QUEUE = _get_queue_name("AVATAR_CPU_CANARY", "avatar_cpu_canary")  # for avatar domain cpu tasks in canary.
    VOICE_CPU_QUEUE = _get_queue_name("VOICE_CPU", "voice_cpu")  # for voice domain cpu tasks.
    VOICE_CPU_CANARY_QUEUE = _get_queue_name("VOICE_CPU_CANARY", "voice_cpu_canary")  # for voice domain cpu tasks in canary.
    # Isolated fleet for voice-domain experiments (e.g. retry-heavy A/B paths) so they
    # don't contend with prod voice_cpu schedule-to-start. Mirrors the voice_cpu pattern;
    # workers register the same CPU activity set and route via task_queue selection.
    VOICE_CPU_EXPERIMENTS_QUEUE = _get_queue_name("VOICE_CPU_EXPERIMENTS", "voice_cpu_experiments")
    GEN_OS_CPU_QUEUE = _get_queue_name("GEN_OS_CPU", "gen_os_cpu")  # for gen os domain cpu tasks.
    GEN_OS_CPU_CANARY_QUEUE = _get_queue_name("GEN_OS_CPU_CANARY", "gen_os_cpu_canary")  # for gen os domain cpu tasks.
    GEN_OS_WORKFLOW_QUEUE = _get_queue_name("GEN_OS_WORKFLOW", "gen_os_workflow")  # for gen os workflow tasks.
    GEN_OS_WORKFLOW_CANARY_QUEUE = _get_queue_name("GEN_OS_WORKFLOW_CANARY", "gen_os_workflow_canary")  # for gen os workflow canary.
    VIDEO_TRANSLATE_ASYNC_CPU_QUEUE = _get_queue_name("VIDEO_TRANSLATE_ASYNC_CPU", "video_translate_async_cpu")
    VIDEO_TRANSLATE_ASYNC_CPU_CANARY_QUEUE = _get_queue_name("VIDEO_TRANSLATE_ASYNC_CPU_CANARY", "video_translate_async_cpu_canary")
    VIDEO_TRANSLATE_CPU_QUEUE = _get_queue_name("VIDEO_TRANSLATE_CPU", "video_translate_cpu")
    VIDEO_TRANSLATE_CPU_CANARY_QUEUE = _get_queue_name("VIDEO_TRANSLATE_CPU_CANARY", "video_translate_cpu_canary")
    VIDEO_TRANSLATE_GPU_QUEUE = _get_queue_name("VIDEO_TRANSLATE_GPU", "video_translate_gpu")
    VIDEO_TRANSLATE_AVATAR_IV_INFERENCE_QUEUE = _get_queue_name("VIDEO_TRANSLATE_AVATAR_IV_INFERENCE", "video_translate_avatar_iv_inference")
    VIDEO_TRANSLATE_WORKFLOW = _get_queue_name("VIDEO_TRANSLATE_WORKFLOW", "video_translate_workflow")  # for video translate workflows tasks.
    VIDEO_TRANSLATE_WORKFLOW_CANARY = _get_queue_name(
        "VIDEO_TRANSLATE_WORKFLOW_CANARY", "video_translate_workflow_canary"
    )  # for video translate workflows tasks in canary.
    # for video translate quality gating tasks in shadow
    VIDEO_TRANSLATE_ASYNC_CPU_SHADOW_QUEUE = _get_queue_name("VIDEO_TRANSLATE_ASYNC_CPU_SHADOW", "video_translate_async_cpu_shadow")
    VIDEO_TRANSLATE_CPU_SHADOW_QUEUE = _get_queue_name("VIDEO_TRANSLATE_CPU_SHADOW", "video_translate_cpu_shadow")
    VIDEO_TRANSLATE_GPU_SHADOW_QUEUE = _get_queue_name("VIDEO_TRANSLATE_GPU_SHADOW", "video_translate_gpu_shadow")
    VIDEO_TRANSLATE_WORKFLOW_SHADOW_QUEUE = _get_queue_name(
        "VIDEO_TRANSLATE_WORKFLOW_SHADOW", "video_translate_workflow_shadow"
    )  # for video translate workflows tasks in shadow
    ASYNC_CPU_QUEUE = _get_queue_name("ASYNC_CPU", "async_cpu")  # for async cpu tasks.
    ASYNC_CPU_CANARY_QUEUE = _get_queue_name("ASYNC_CPU_CANARY", "async_cpu_canary")  # for async cpu tasks in canary.
    MOBILE_ASYNC_CPU_QUEUE = _get_queue_name("MOBILE_ASYNC_CPU", "mobile_async_cpu")  # for mobile related tasks.
    TRANSCODE_QUEUE = _get_queue_name("TRANSCODE", "transcode")  # for media transcoding tasks.
    TRANSCODE_VIDEO_QUEUE = _get_queue_name("TRANSCODE_VIDEO", "transcode_video")  # for video transcoding tasks (GPU+CPU).
    A2V_QUEUE = _get_queue_name("A2V", "a2v")  # for a2v inference tasks.
    INSTANT_AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "INSTANT_AVATAR_INFERENCE", "instant_avatar_inference"
    )  # for instant/motion avatar inference tasks.
    VT_INSTANT_AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "VT_INSTANT_AVATAR_INFERENCE", "vt_instant_avatar_inference"
    )  # for video translate instant avatar inference tasks.
    EXPRESSIVE_AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "EXPRESSIVE_AVATAR_INFERENCE", "expressive_avatar_inference"
    )  # for expressive avatar inference tasks.
    TALKING_PHOTO_INFERENCE_QUEUE = _get_queue_name("TALKING_PHOTO_INFERENCE", "talking_photo_inference")  # for talking photo related tasks.
    TALKING_PHOTO_AVATAR_IV_INFERENCE_QUEUE = _get_queue_name(
        "TALKING_PHOTO_AVATAR_IV_INFERENCE",
        "talking_photo_avatar_iv_inference",  # for new avatariv model based talking photo tasks.
    )
    VIDEO_REF_PREPROCESSING_QUEUE = _get_queue_name(
        "VIDEO_REF_PREPROCESSING",
        "video_ref_preprocessing",  # for video ref preprocessing tasks.
    )
    VIDEO_REF_PREPROCESSING_SHADOW_QUEUE = _get_queue_name(
        "VIDEO_REF_PREPROCESSING_SHADOW",
        "video_ref_preprocessing_shadow",  # for video ref preprocessing shadow tasks.
    )
    AVATAR_IV_CAPTIONER_QUEUE = _get_queue_name(
        "AVATAR_IV_CAPTIONER",
        "avatar_iv_captioner",  # for avatariv captioner tasks.
    )
    TALKING_PHOTO_AVATAR_IV_INFERENCE_SHADOW_QUEUE = _get_queue_name(
        "TALKING_PHOTO_AVATAR_IV_INFERENCE_SHADOW",
        "talking_photo_avatar_iv_inference_shadow",  # for new avatariv model based talking photo tasks.
    )
    TALKING_PHOTO_AVATAR_IV_EXPERIMENTS_QUEUE = _get_queue_name(
        "TALKING_PHOTO_AVATAR_IV_EXPERIMENTS",
        "talking_photo_avatar_iv_experiments",
    )
    AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "AVATAR_INFERENCE",
        "avatar_inference",
    )
    AVATAR_INFERENCE_LIGHT_QUEUE = _get_queue_name(
        "AVATAR_INFERENCE_LIGHT",
        "avatar_inference_light",
    )
    LEGACY_V2V_INFERENCE_QUEUE = _get_queue_name("LEGACY_V2V_INFERENCE", "legacy_v2v_inference")  # for legacy v2v inference tasks.
    VIDEO_RENDERING_QUEUE = _get_queue_name("VIDEO_RENDERING", "video_rendering")  # for video rendering tasks.
    VIDEO_RENDERING_CANARY_QUEUE = _get_queue_name("VIDEO_RENDERING", "video_rendering_canary")  # uses same env var as VIDEO_RENDERING_QUEUE
    VIDEO_RENDERING_GPU_QUEUE = _get_queue_name("VIDEO_RENDERING_GPU", "video_rendering_gpu")  # for GPU-accelerated video rendering tasks.
    VIDEO_RENDERING_GPU_CANARY_QUEUE = _get_queue_name("VIDEO_RENDERING_GPU_CANARY", "video_rendering_gpu_canary")  # for GPU video rendering canary.
    GSAP_RENDERING_QUEUE = _get_queue_name("GSAP_RENDERING", "gsap_rendering")  # for GSAP animation rendering tasks.
    INSTANT_EXPRESSIVE_AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "INSTANT_EXPRESSIVE_AVATAR_INFERENCE",
        "instant_expressive_avatar_inference_queue",
    )
    INSTANT_EXPRESSIVE_AVATAR_TRAIN_QUEUE = _get_queue_name("INSTANT_EXPRESSIVE_AVATAR_TRAIN", "instant_expressive_avatar_train_queue")
    INSTANT_AVATAR_CREATION_MULTI_CONCURRENCY_QUEUE = _get_queue_name(
        "INSTANT_AVATAR_CREATION_MULTI_CONCURRENCY", "instant_avatar_creation_multi_concurrency"
    )  # for instant avatar creation tasks.
    EYE_CONTACT_CORRECTION_QUEUE = _get_queue_name("EYE_CONTACT_CORRECTION", "eye_contact_correction")  # for eye contact correction tasks.
    WORKFLOW_QUEUE = _get_queue_name("WORKFLOW", "workflow")  # for workflows & related management tasks only.
    WORKFLOW_CANARY_QUEUE = _get_queue_name("WORKFLOW_CANARY", "workflow_canary")  # for generic workflow tasks in canary.
    # A-roll workflows: avatar-squad workflows carved out of the generic workflow queue.
    AROLL_WORKFLOW_QUEUE = _get_queue_name("AROLL_WORKFLOW", "aroll_workflow")
    AROLL_WORKFLOW_CANARY_QUEUE = _get_queue_name("AROLL_WORKFLOW_CANARY", "aroll_workflow_canary")  # for a-roll workflow tasks in canary.
    STARFISH_TTS_INFERENCE_QUEUE = _get_queue_name("STARFISH_TTS_INFERENCE", "starfish_tts_inference")  # for starfish tts inference tasks.
    STARFISH_TTS_INFERENCE_V2_QUEUE = _get_queue_name("STARFISH_TTS_INFERENCE_V2", "starfish_tts_inference_v2")  # for starfish tts inference tasks.
    STARFISH_WORKFLOW_QUEUE = _get_queue_name("STARFISH_WORKFLOW", "starfish_workflow")  # for starfish workflow tasks.
    VIDEOTTS_INFERENCE_QUEUE = _get_queue_name("VIDEOTTS_INFERENCE", "videotts_inference")  # for videotts activity tasks.
    MIGRATION_CPU_QUEUE = _get_queue_name("MIGRATION_CPU", "migration_cpu")  # for migration cpu tasks.
    VIDEO_REPURPOSE_QUEUE = _get_queue_name("VIDEO_REPURPOSE", "video_repurpose")
    HEYGEN_FACESWAP_QUEUE = _get_queue_name("HEYGEN_FACESWAP", "heygen_faceswap")  # for faceswap gpu tasks.
    LEGACY_LIVE_AVATAR_CREATION_QUEUE = _get_queue_name(
        "LEGACY_LIVE_AVATAR_CREATION", "legacy_live_avatar_creation"
    )  # for legacy live avatar creation tasks.
    LIVE_AVATAR_CREATION_QUEUE = _get_queue_name("LIVE_AVATAR_CREATION", "live_avatar_creation")  # for live avatar creation tasks.
    JUMPCUTS_INTERPOLATION_QUEUE = _get_queue_name("JUMPCUTS_INTERPOLATION", "jumpcuts_interpolation")  # for jumpcuts interpolation tasks.
    PERSONALIZATION_HEAVY_CPU_QUEUE = _get_queue_name("PERSONALIZATION_HEAVY", "personalization_heavy_cpu")  # for personalization heavy tasks.
    REMOTION_RENDERER_QUEUE = _get_queue_name("REMOTION_RENDERER", "remotion_renderer")  # for remotion video rendering tasks.
    HYPERFRAMES_PRODUCER_QUEUE = _get_queue_name("HYPERFRAMES_PRODUCER", "hyperframes_producer")  # for hyperframes producer rendering tasks.
    LOCAL_BRIA_BG_REMOVAL_QUEUE = _get_queue_name("LOCAL_BRIA_BG_REMOVAL", "local_bria_bg_removal")  # for local bria bg removal tasks.
    TALKING_PHOTO_DECODE_QUEUE = _get_queue_name("TALKING_PHOTO_DECODE", "talking_photo_decode")  # for VAE decode tasks.
    AVATAR_IV_INSTANT_AVATAR_INFERENCE_QUEUE = _get_queue_name(
        "AVATAR_IV_INSTANT_AVATAR_INFERENCE", "avatar_iv_instant_avatar_inference"
    )  # avatariv instant avatar inference # noqa: E501
    AVATAR_REALTIME_WORKFLOW_QUEUE = _get_queue_name("AVATAR_REALTIME_WORKFLOW", "avatar_realtime_workflow")  # for avatar realtime workflow tasks.
    AVATAR_REALTIME_ASYNC_CPU_QUEUE = _get_queue_name(
        "AVATAR_REALTIME_ASYNC_CPU", "avatar_realtime_async_cpu"
    )  # for avatar realtime emitter async cpu tasks.
    AVATAR_REALTIME_CPU_QUEUE = _get_queue_name("AVATAR_REALTIME_CPU", "avatar_realtime_cpu")  # for avatar realtime settle/update cpu tasks.
    # Dedicated inference queue for opt-in spaces — see AVATAR_REALTIME_DEDICATED_QUEUE_SPACES
    # in Nacos. Spaces that route here get isolated GPU capacity instead of
    # contending for AVATAR_INFERENCE_QUEUE alongside the rest of the fleet.
    AVATAR_REALTIME_INFERENCE_QUEUE = _get_queue_name("AVATAR_REALTIME_INFERENCE", "avatar_realtime_inference")


def resolve_task_queue(queue: TemporalQueue, is_canary: bool = False) -> TemporalQueue:
    """Return the appropriate queue (canary or normal) for a given base queue.

    If a canary mapping exists and is_canary is True, returns the canary queue.
    Otherwise returns the provided queue unchanged.
    """
    if not is_canary:
        return queue

    # Explicit mapping for canary counterparts
    canary_map = {
        TemporalQueue.VIDEO_RENDERING_QUEUE: TemporalQueue.VIDEO_RENDERING_CANARY_QUEUE,
        TemporalQueue.GEN_OS_CPU_QUEUE: TemporalQueue.GEN_OS_CPU_CANARY_QUEUE,
        TemporalQueue.GEN_OS_WORKFLOW_QUEUE: TemporalQueue.GEN_OS_WORKFLOW_CANARY_QUEUE,
        TemporalQueue.HEYGEN_VIDEO_CPU_QUEUE: TemporalQueue.HEYGEN_VIDEO_CPU_CANARY_QUEUE,
        TemporalQueue.HEYGEN_VIDEO_ASYNC_CPU_QUEUE: TemporalQueue.HEYGEN_VIDEO_ASYNC_CPU_CANARY_QUEUE,
        TemporalQueue.HEYGEN_VIDEO_WORKFLOW_QUEUE: TemporalQueue.HEYGEN_VIDEO_WORKFLOW_CANARY_QUEUE,
        TemporalQueue.WORKFLOW_QUEUE: TemporalQueue.WORKFLOW_CANARY_QUEUE,
        TemporalQueue.AROLL_WORKFLOW_QUEUE: TemporalQueue.AROLL_WORKFLOW_CANARY_QUEUE,
        TemporalQueue.VIDEO_TRANSLATE_WORKFLOW: TemporalQueue.VIDEO_TRANSLATE_WORKFLOW_CANARY,
        TemporalQueue.VIDEO_TRANSLATE_CPU_QUEUE: TemporalQueue.VIDEO_TRANSLATE_CPU_CANARY_QUEUE,
        TemporalQueue.VIDEO_TRANSLATE_ASYNC_CPU_QUEUE: TemporalQueue.VIDEO_TRANSLATE_ASYNC_CPU_CANARY_QUEUE,
        TemporalQueue.AVATAR_CPU_QUEUE: TemporalQueue.AVATAR_CPU_CANARY_QUEUE,
        TemporalQueue.ASYNC_CPU_QUEUE: TemporalQueue.ASYNC_CPU_CANARY_QUEUE,
        TemporalQueue.CPU_QUEUE: TemporalQueue.CPU_CANARY_QUEUE,
    }

    if queue in canary_map:
        return canary_map[queue]

    # No canary mapping configured; return the input queue unchanged for safety.
    return queue


def resolve_video_rendering_queue(is_canary: bool = False, use_gpu: bool = False) -> TemporalQueue:
    """Return the appropriate video rendering queue based on canary and GPU flags.

    This function handles the routing logic for video rendering tasks:
    - Normal CPU: VIDEO_RENDERING_QUEUE
    - Canary CPU: VIDEO_RENDERING_CANARY_QUEUE
    - Normal GPU: VIDEO_RENDERING_GPU_QUEUE
    - Canary GPU: VIDEO_RENDERING_GPU_CANARY_QUEUE

    Args:
        is_canary: Whether this is a canary deployment
        use_gpu: Whether to use GPU-accelerated rendering

    Returns:
        The appropriate TemporalQueue for video rendering
    """
    if use_gpu:
        if is_canary:
            return TemporalQueue.VIDEO_RENDERING_GPU_CANARY_QUEUE
        return TemporalQueue.VIDEO_RENDERING_GPU_QUEUE
    else:
        if is_canary:
            return TemporalQueue.VIDEO_RENDERING_CANARY_QUEUE
        return TemporalQueue.VIDEO_RENDERING_QUEUE


# SBS variants whose inference should run on the lightweight inference queue
# (AVATAR_INFERENCE_LIGHT_QUEUE) instead of the default experiments queue.
SBS_LIGHT_QUEUE_EXPERIMENT_NAMES = frozenset({"test_photo_iv_vs_ultra_iv"})


def resolve_avatar_inference_queue(
    *,
    is_side_by_side: bool = False,
    use_unlimited_queue: bool = False,
    model: "AvatarIVModel | None" = None,
    sbs_experiment_name: str | None = None,
    is_sbs_alt: bool = False,
) -> TemporalQueue:
    """Return the appropriate avatar IV inference queue.

    Args:
        is_side_by_side: Whether the parent workflow is doing side-by-side.
            True for BOTH the main and the alt inference of an SBS pair.
        use_unlimited_queue: Route to unlimited duration queue (AVATAR_INFERENCE_QUEUE).
        model: The AvatarIVModel being used. Models with `uses_experimentation_queue`
            are routed to the experiments queue.
        sbs_experiment_name: SBS experiment name (set on both main and alt of an SBS pair).
        is_sbs_alt: Whether THIS particular inference is the alt (child-duplicate) flow.
            False for main and for non-SBS runs.

    Routing:
      - Main of any SBS pair (and any non-SBS run) → standard resolution below
        (uses_experimentation_queue → experiments queue, unlimited → AVATAR_INFERENCE_QUEUE,
        otherwise default TALKING_PHOTO_AVATAR_IV_INFERENCE_QUEUE).
      - Alt of an SBS pair:
          - variant in SBS_LIGHT_QUEUE_EXPERIMENT_NAMES → AVATAR_INFERENCE_LIGHT_QUEUE
          - otherwise                                   → TALKING_PHOTO_AVATAR_IV_EXPERIMENTS_QUEUE
    """
    if is_side_by_side and is_sbs_alt:
        if sbs_experiment_name in SBS_LIGHT_QUEUE_EXPERIMENT_NAMES:
            return TemporalQueue.AVATAR_INFERENCE_LIGHT_QUEUE
        return TemporalQueue.TALKING_PHOTO_AVATAR_IV_EXPERIMENTS_QUEUE

    if model is not None and model.uses_experimentation_queue:
        return TemporalQueue.TALKING_PHOTO_AVATAR_IV_EXPERIMENTS_QUEUE

    if use_unlimited_queue:
        return TemporalQueue.AVATAR_INFERENCE_QUEUE

    return TemporalQueue.TALKING_PHOTO_AVATAR_IV_INFERENCE_QUEUE


def should_check_concurrency(
    queue: TemporalQueue,
    activity: str,
) -> bool:
    """This function determines which queue we will add concurrency limit"""
    return queue in [TemporalQueue.VIDEO_TRANSLATE_GPU_QUEUE]
