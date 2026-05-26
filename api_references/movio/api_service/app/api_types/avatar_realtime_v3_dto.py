"""Pydantic DTOs for the Avatar Realtime V3 API.

Pure Pydantic models — no Flask, no DB imports.
"""

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, Field, RootModel, model_validator

from movio.api_service.app.api_types.asset_input import AssetInput


class CreateAvatarRealtimeTTS(BaseModel):
    """Create a stream with text-to-speech audio."""

    model_config = {"extra": "forbid"}

    type: Literal["tts"] = Field(..., description="Audio source type: text-to-speech.")
    avatar_id: str = Field(..., description="HeyGen photo avatar or motion avatar look ID.")
    text: str = Field(..., min_length=1, description="Text script for the avatar to speak.")
    voice_id: str = Field(..., description="Voice ID for text-to-speech.")


class CreateAvatarRealtimeAudio(BaseModel):
    """Create a stream with a pre-existing audio asset."""

    model_config = {"extra": "forbid"}

    type: Literal["audio"] = Field(..., description="Audio source type: pre-existing audio file.")
    avatar_id: str = Field(..., description="HeyGen photo avatar or motion avatar look ID.")
    audio: AssetInput = Field(..., description="Audio file input (URL, asset ID, or base64).")


class CreateAvatarRealtimeTextStream(BaseModel):
    """Create a stream that accepts text deltas pushed over time via the ingest endpoint.

    Clients POST additional text deltas to /v3/avatar-realtime/{stream_id}/text as they
    become available (e.g. as an upstream LLM streams tokens). The session must be
    seeded with a non-empty initial `text` so the avatar has something to start
    speaking immediately — otherwise the emitter would idle out before any audio
    is produced.
    """

    model_config = {"extra": "forbid"}

    type: Literal["text_stream"] = Field(..., description="Audio source type: streaming text-to-speech.")
    avatar_id: str = Field(..., description="HeyGen photo avatar or motion avatar look ID.")
    voice_id: str = Field(..., description="Voice ID for text-to-speech.")
    text: str = Field(
        ..., min_length=1, description="Initial text seed for the avatar to start speaking. Further text is appended via the ingest endpoint."
    )


CreateAvatarRealtimeRequest = Annotated[
    Union[CreateAvatarRealtimeTTS, CreateAvatarRealtimeAudio, CreateAvatarRealtimeTextStream],
    Field(discriminator="type"),
]


class CreateAvatarRealtimeRequestBody(RootModel[CreateAvatarRealtimeRequest]):
    """Discriminated union for POST /v3/avatar-realtime request body."""

    pass


class CreateAvatarRealtimeResponse(BaseModel):
    """Response data for POST /v3/avatar-realtime."""

    stream_id: str = Field(..., description="Unique streaming session identifier. Use with GET /v3/avatar-realtime/{stream_id} to poll status.")


class AvatarRealtimeStatusResponse(BaseModel):
    """Response data for GET /v3/avatar-realtime/{stream_id}."""

    stream_id: str = Field(..., description="Streaming session identifier.")
    status: Literal["pending", "streaming", "completed", "error"] = Field(
        ...,
        description=(
            "Session status: 'pending' (workflow in progress), 'streaming' (HLS URL available), "
            "'completed' (workflow finished — `end_reason` describes how), or 'error' (workflow failed)."
        ),
    )
    hls_url: Optional[str] = Field(None, description="HLS streaming session URL. Present only when status is 'streaming'.")
    error_message: Optional[str] = Field(None, description="Error description. Present only when status is 'error'.")
    end_reason: Optional[str] = Field(
        None,
        description=(
            "How a 'completed' session terminated. 'final_marker' — producer sent `final: true`. "
            "'idle_timeout' — producer went silent and the emitter finalized. Only present for text_stream "
            "sessions and only when status is 'completed'."
        ),
    )


class AppendTextDeltaRequest(BaseModel):
    """Append one text delta to a streaming session created with type='text_stream'."""

    model_config = {"extra": "forbid"}

    delta: str = Field(
        ...,
        description=(
            "Text fragment to append. May be a single token or a coalesced batch of tokens. "
            "Must be non-empty unless `final: true` (which allows an empty delta to close the stream)."
        ),
    )
    final: bool = Field(
        False, description="If true, this is the last delta — input is closed after this request. Further POSTs to this stream return 410."
    )

    @model_validator(mode="after")
    def validate_delta_nonempty(self) -> "AppendTextDeltaRequest":
        if not self.delta and not self.final:
            raise ValueError("delta must be non-empty unless final=true")
        return self


class AppendTextDeltaResponse(BaseModel):
    """Response data for POST /v3/avatar-realtime/{stream_id}/text."""

    ok: bool = Field(True, description="Always true on success.")
    buffered_bytes: int = Field(..., description="Total bytes of text buffered for this session so far.")


class CancelAvatarRealtimeResponse(BaseModel):
    """Response data for POST /v3/avatar-realtime/{stream_id}/cancel."""

    stream_id: str = Field(..., description="Streaming session identifier.")
    cancelled: bool = Field(
        ...,
        description=(
            "True if cancellation was initiated by this request, false if the session was "
            "already terminal (completed, failed, or previously cancelled)."
        ),
    )


class WordEvent(BaseModel):
    """One spoken word and its time bounds in the streamed audio.

    Punctuation (periods, commas, etc.) is emitted as its own event with its
    own time bounds — clients that don't care can filter them out. Times are
    in seconds, matching OpenAI Whisper and ElevenLabs alignment APIs.
    """

    word: str = Field(..., description="The spoken token. May be a word, partial word, or a punctuation mark.")
    start: float = Field(..., description="Word start time in seconds, measured from the beginning of the streamed audio.")
    end: float = Field(..., description="Word end time in seconds, measured from the beginning of the streamed audio.")


class WordBatch(BaseModel):
    """One SSE `data:` payload — a batch of words that share a ~1s window."""

    words: List[WordEvent] = Field(..., description="Words in this batch, ordered by start time.")


class WordsEndEvent(BaseModel):
    """Payload of the terminal `event: end` frame on the SSE word stream."""

    reason: Literal["final_marker", "idle_timeout", "error", "completed"] = Field(
        ..., description="Why the word stream ended. Matches the polling endpoint's `end_reason` where applicable."
    )
