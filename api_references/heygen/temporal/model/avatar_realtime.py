"""Models for Avatar Streaming workflow — TTS + inference in parallel."""

from typing import Optional

from pydantic import Field, model_validator

from heygen.temporal.model.base import BaseActivityInput, BaseActivityOutput, BaseWorkflowInput, BaseWorkflowOutput
from heygen.temporal.model.common import Voice

TTS_STREAM_S3_BUCKET = "heygen-product"

# Defaults for new workflow inputs.
DEFAULT_MAX_SESSION_TIME_SEC = 3600
# Idle timeout — how long the emitter waits for the next text delta before
# treating the producer as gone. 30s catches the common "client crashed
# mid-session" case quickly. Spaces with bursty producers (LLM-driven
# clients that pause mid-stream while reasoning) loosen this — up to
# a day — via the `idle_timeout_sec` field on the
# AVATAR_REALTIME_RUNTIME_CONFIG Nacos blob.
DEFAULT_IDLE_TIMEOUT_SEC = 30


# Redis key for the live word-timestamp output stream. Shares the
# `{stream_id}` hash tag with the other avatar_stream keys so all of a
# session's keys colocate on the same Redis cluster slot.
def word_stream_key(stream_id: str) -> str:
    return f"avatar_stream:{{{stream_id}}}:words"


# TTL on the word stream — matches the text-input stream TTL. Refreshed on
# every XADD so abandoned sessions self-clean.
WORD_STREAM_TTL_SEC = 30 * 60

# Cap the stream so a runaway producer can't OOM Redis. ~3 words/sec for a
# 60min cap is ~10k entries; this matches the text stream's cap.
WORD_STREAM_MAXLEN = 10_000


class AvatarRealtimeEmitterInput(BaseActivityInput):
    """Input for the avatar streaming preprocessing activity.

    Provide one of:
      - (text + voice) for one-shot TTS generation
      - audio_url for a pre-existing audio file
      - (text_stream_key + voice) for streaming text-to-speech, where deltas
        arrive via the ingest endpoint and land in a Redis stream
    """

    # Option A: one-shot TTS
    text: Optional[str] = None
    voice: Optional[Voice] = None

    # Option B: pre-existing audio
    audio_url: Optional[str] = None

    # Option C: streaming TTS — Redis key of the text-delta stream
    text_stream_key: Optional[str] = None

    tts_stream_location: str = Field(description="S3 URI to upload audio chunks to (e.g. s3://bucket/prefix)")
    video_id: Optional[str] = None
    # Seconds the producer can go silent (no text deltas, no `final` event) before
    # the emitter treats the stream as ended. Only meaningful for the text_stream_key
    # path; the other source modes ignore it.
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT_SEC

    @model_validator(mode="after")
    def validate_audio_source(self) -> "AvatarRealtimeEmitterInput":
        sources = sum(1 for s in (self.text, self.audio_url, self.text_stream_key) if s)
        if sources == 0:
            raise ValueError("Exactly one of text, audio_url, or text_stream_key must be provided")
        if sources > 1:
            raise ValueError("Only one of text, audio_url, or text_stream_key may be provided")
        if (self.text or self.text_stream_key) and not self.voice:
            raise ValueError("voice is required when text or text_stream_key is provided")
        return self


class AvatarRealtimeEmitterOutput(BaseActivityOutput):
    """Output from the avatar IV streaming preprocessing activity."""

    s3_prefix: str
    total_duration_sec: float
    total_chunks: int
    audio_url: Optional[str] = None
    # Complete text spoken in this session. Populated for text-driven sources
    # (one-shot `text` and streaming-input `text_stream_key`). None for audio
    # URL sources where no source text exists.
    full_text: Optional[str] = None
    # How the emitter finished. Currently only set for the text-stream path:
    # "final_marker" — producer sent a `final: true` event.
    # "idle_timeout" — producer went silent past _ABANDON_TIMEOUT_SEC; emitter
    #   treats this as end-of-stream and finalizes whatever audio was produced.
    end_reason: Optional[str] = None


class AvatarRealtimeWorkflowInput(BaseWorkflowInput):
    """Input for the Avatar Streaming workflow.

    Audio source: provide one of (text + voice), audio_url, or (text_stream_key + voice).
    """

    # Audio — Option A: one-shot TTS
    text: Optional[str] = None
    voice: Optional[Voice] = None

    # Audio — Option B: pre-existing audio
    audio_url: Optional[str] = None

    # Audio — Option C: streaming TTS — Redis key of the text-delta stream
    text_stream_key: Optional[str] = None

    # Avatar image
    source_image_url: str
    avatar_id: Optional[str] = None

    stream_id: Optional[str] = None
    video_id: Optional[str] = None

    # Hard cap on workflow runtime (and therefore on the quota-hold ladder).
    # Renew loop stops attempting to hold past this many seconds.
    max_session_time: int = DEFAULT_MAX_SESSION_TIME_SEC

    # Forwarded into AvatarRealtimeEmitterInput for the text-stream path.
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT_SEC

    # When True, the workflow dispatches inference to the dedicated
    # AVATAR_REALTIME_INFERENCE_QUEUE instead of the shared
    # AVATAR_INFERENCE_QUEUE. Enabled per-space via the
    # AVATAR_REALTIME_DEDICATED_QUEUE_SPACES Nacos config. Spaces flipped
    # on here get isolated GPU capacity rather than competing with the
    # general avatar-iv batch fleet.
    use_dedicated_queue: bool = False

    @model_validator(mode="after")
    def validate_audio_source(self) -> "AvatarRealtimeWorkflowInput":
        sources = sum(1 for s in (self.text, self.audio_url, self.text_stream_key) if s)
        if sources == 0:
            raise ValueError("Exactly one of text, audio_url, or text_stream_key must be provided")
        if sources > 1:
            raise ValueError("Only one of text, audio_url, or text_stream_key may be provided")
        if (self.text or self.text_stream_key) and not self.voice:
            raise ValueError("voice is required when text or text_stream_key is provided")
        return self


# Extra seconds billed when a text_stream session ends via idle_timeout. Covers
# part of the watchdog wait window — the workflow stays up that long waiting
# for the producer to send more text, holding inference resources, so we
# surface some of it on the bill rather than absorbing it silently.
IDLE_TIMEOUT_BILL_EXTRA_SEC = 15


class AvatarRealtimeDeductQuotaActivityInput(BaseActivityInput):
    """Input for the avatar streaming quota deduction activity.

    Final settle: the activity probes KVS for the actual streamed duration
    and deducts API quota for it. Callers no longer pass `duration` — that's
    derived from the source of truth (KVS fragments).
    """

    video_id: str
    stream_id: str = Field(description="KVS stream name to probe for total fragment duration")
    # How the emitter finished — only meaningful for the text_stream path.
    # When "idle_timeout", an extra IDLE_TIMEOUT_BILL_EXTRA_SEC is added to the
    # billed duration to cover the watchdog wait window.
    end_reason: Optional[str] = None


class AvatarRealtimeDeductQuotaActivityOutput(BaseActivityOutput):
    """Output from the avatar streaming quota deduction activity."""

    quota_deducted: int
    duration_sec: float


class AvatarRealtimeHoldQuotaActivityInput(BaseActivityInput):
    """Input for the per-window quota hold activity.

    The renew loop calls this every 60s. The activity:
      - optionally probes KVS to learn whether inference has started writing
        frames yet (skip when caller already knows frames started),
      - reads the user's remaining quota in seconds and the existing aggregate
        of in-flight holds across all sessions in this space,
      - HSETs the session's accumulated held seconds into a Redis hash if
        balance permits the additional window,
      - refreshes the hash TTL on every successful write.
    """

    space_id: str
    workflow_id: str
    hold_sec: int = Field(description="Seconds to add to this session's hold this tick")
    ttl_sec: int = Field(description="TTL applied to the Redis hash on every successful HSET")
    stream_id: Optional[str] = Field(default=None, description="KVS stream name; required iff check_frames is true")
    check_frames: bool = Field(default=False, description="If true, gate the hold on KVS list_fragments having at least one fragment")


class AvatarRealtimeHoldQuotaActivityOutput(BaseActivityOutput):
    """Output from the per-window quota hold activity."""

    held: bool
    frames_started: bool


class AvatarRealtimeReleaseQuotaHoldActivityInput(BaseActivityInput):
    """Input for the release activity (called once at session end)."""

    space_id: str
    workflow_id: str


class AvatarRealtimeReleaseQuotaHoldActivityOutput(BaseActivityOutput):
    """Output from the release activity."""

    pass


class AvatarRealtimeUpdatePacificVideoActivityInput(BaseActivityInput):
    """Input for updating the pacific video record after streaming completes."""

    video_id: str
    video_url: str
    duration: float
    status: str


class AvatarRealtimeUpdatePacificVideoActivityOutput(BaseActivityOutput):
    """Output from the update pacific video activity."""

    pass


class AvatarRealtimeAbortStreamActivityInput(BaseActivityInput):
    """Input for the abort-stream activity.

    Writes a terminal `complete.json` to the TTS stream prefix with an `error`
    field so the inference pipeline (which polls that key as its exit condition)
    stops promptly when the workflow fails.
    """

    tts_stream_location: str = Field(description="S3 URI of the TTS stream prefix (e.g. s3://bucket/prefix)")
    error: str


class AvatarRealtimeAbortStreamActivityOutput(BaseActivityOutput):
    """Output from the abort-stream activity."""

    # False if a complete.json already existed (success path already wrote one).
    aborted: bool


class AvatarRealtimeWorkflowOutput(BaseWorkflowOutput):
    """Output from the Avatar Streaming workflow."""

    video_url: Optional[str] = None
    duration: Optional[float] = None
    # How a text_stream session terminated — surfaced to the polling endpoint
    # so callers can distinguish "producer closed cleanly" from "we gave up
    # waiting on the producer". None for one-shot text and audio_url sources.
    end_reason: Optional[str] = None
