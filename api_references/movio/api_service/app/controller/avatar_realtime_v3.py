"""V3 avatar realtime endpoints.

POST /v3/avatar-realtime — Create avatar realtime session.
GET  /v3/avatar-realtime/<stream_id> — Get session status and HLS URL.
GET  /v3/avatar-realtime/<stream_id>/words — SSE stream of word-level timestamps.
POST /v3/avatar-realtime/<stream_id>/text — Append text deltas to a text_stream session.
POST /v3/avatar-realtime/<stream_id>/cancel — Cancel a running streaming session.
"""

import logging
from typing import Any, Dict

from flask import Blueprint, Response, request, stream_with_context
from limits import parse

from movio.api.decorators.authentication.api_key import APIKeyAuthentication
from movio.api.decorators.authentication.oauth2 import OAuth2Authentication
from movio.api.decorators.authorization.permission import PermissionAuthorization
from movio.api.decorators.heygen_api import HeyGenAPI
from movio.api.decorators.rate_limit.rate_limit import RateLimitAPI
from movio.api.validation.must import must_get
from movio.api_service.app.utils.response import standard_error_handler
from movio.common.metrics_context import external_api
from movio.enum.space import PermissionCode
from movio.model.response import APIVersion, ErrorResponseFormat, StandardAPIResponse

avatar_realtime_v3_api = Blueprint("external_avatar_realtime_v3_api", __name__)
logger = logging.getLogger(__name__)

_V3_HEYGEN_API_KWARGS: Dict[str, Any] = {
    "authentications": [APIKeyAuthentication(unlimited_pricing_check=True), OAuth2Authentication()],
    "authorizations": [PermissionAuthorization(PermissionCode.API_ALL.value)],
    "api_version": APIVersion.V3,
    "error_response_format": ErrorResponseFormat.STANDARD,
}


@avatar_realtime_v3_api.route("/v3/avatar-realtime", methods=["POST"])
@HeyGenAPI(
    **_V3_HEYGEN_API_KWARGS,
    rate_limit=[
        RateLimitAPI(
            rate_limit_item=parse("10/second"),
            msg="Rate limit exceeded, please reduce the rate to call this api.",
        )
    ],
)
@external_api()
@standard_error_handler
def create_avatar_stream_v3() -> Response:
    """POST /v3/avatar-realtime — Create an avatar streaming session."""
    from movio.api_service.app.api_types.avatar_realtime_v3_dto import CreateAvatarRealtimeRequestBody, CreateAvatarRealtimeResponse
    from movio.api_service.app.service.avatar_realtime_v3 import create_avatar_realtime_session
    from movio.api_service.app.utils.response import get_json_object_body

    parsed = CreateAvatarRealtimeRequestBody.model_validate(get_json_object_body())
    username = must_get(request, "username", str)
    space_id = must_get(request, "space_id", str)

    stream_id = create_avatar_realtime_session(username, space_id, parsed.root)

    return StandardAPIResponse(data=CreateAvatarRealtimeResponse(stream_id=stream_id).model_dump()).to_response(201)


@avatar_realtime_v3_api.route("/v3/avatar-realtime/<stream_id>", methods=["GET"])
@HeyGenAPI(**_V3_HEYGEN_API_KWARGS)
@external_api()
@standard_error_handler
def get_avatar_stream_v3(stream_id: str) -> Response:
    """GET /v3/avatar-realtime/<stream_id> — Get streaming session status."""
    from movio.api_service.app.service.avatar_realtime_v3 import get_avatar_realtime_session

    username = must_get(request, "username", str)
    space_id = must_get(request, "space_id", str)

    result = get_avatar_realtime_session(stream_id, username, space_id)
    return StandardAPIResponse(data=result.model_dump(exclude_none=True)).to_response()


@avatar_realtime_v3_api.route("/v3/avatar-realtime/<stream_id>/words", methods=["GET"])
@HeyGenAPI(**_V3_HEYGEN_API_KWARGS)
@external_api()
@standard_error_handler
def stream_avatar_words_v3(stream_id: str) -> Response:
    """GET /v3/avatar-realtime/<stream_id>/words — SSE stream of per-word timestamps.

    Returns a `text/event-stream` body with `data:` frames whose JSON is a
    `WordBatch` (`{"words": [{"word", "start", "end"}, ...]}`). Times are
    seconds from the start of the streamed audio (matching OpenAI Whisper
    and ElevenLabs). Batches are capped at ~1s of audio time or 10 words,
    whichever fires first.

    Late subscribers receive the full session history because we XREAD
    from cursor "0". Completed sessions fall back to the durable
    `words.json` S3 snapshot. The stream terminates with one
    `event: end` frame describing how it ended.
    """
    from movio.api_service.app.service.avatar_realtime_words import iter_word_events

    space_id = must_get(request, "space_id", str)

    # `stream_with_context` keeps the Flask request context alive while the
    # generator yields, so anything in the SSE generator that touches
    # `flask.request` (e.g. auth helpers) still works. The ownership check
    # inside `iter_word_events` raises before any bytes are sent, so
    # MovioException renders as a JSON 404 — Flask only switches to the
    # streaming body once the first yield runs.
    return Response(
        stream_with_context(iter_word_events(stream_id, space_id)),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, must-revalidate",
            "Connection": "keep-alive",
            # Defeat nginx proxy buffering — without this the SSE frames
            # are batched at the proxy and clients see latency spikes.
            "X-Accel-Buffering": "no",
        },
    )


@avatar_realtime_v3_api.route("/v3/avatar-realtime/<stream_id>/text", methods=["POST"])
@HeyGenAPI(**_V3_HEYGEN_API_KWARGS)
@external_api()
@standard_error_handler
def append_avatar_stream_text_v3(stream_id: str) -> Response:
    """POST /v3/avatar-realtime/<stream_id>/text — Append a text delta to a text_stream session."""
    from movio.api_service.app.api_types.avatar_realtime_v3_dto import AppendTextDeltaRequest, AppendTextDeltaResponse
    from movio.api_service.app.service.avatar_realtime_v3 import append_avatar_realtime_text_delta
    from movio.api_service.app.utils.response import get_json_object_body

    parsed = AppendTextDeltaRequest.model_validate(get_json_object_body())
    space_id = must_get(request, "space_id", str)

    buffered_bytes = append_avatar_realtime_text_delta(
        stream_id=stream_id,
        space_id=space_id,
        delta=parsed.delta,
        final=parsed.final,
    )

    return StandardAPIResponse(data=AppendTextDeltaResponse(buffered_bytes=buffered_bytes).model_dump()).to_response(202)


@avatar_realtime_v3_api.route("/v3/avatar-realtime/<stream_id>/cancel", methods=["POST"])
@HeyGenAPI(**_V3_HEYGEN_API_KWARGS)
@external_api()
@standard_error_handler
def cancel_avatar_stream_v3(stream_id: str) -> Response:
    """POST /v3/avatar-realtime/<stream_id>/cancel — Cancel a running session.

    Writes the workflow's `complete.json` abort sentinel to S3 so the
    inference pipeline exits immediately, then cancels the Temporal
    workflow. Idempotent — a session that's already terminal returns
    `cancelled: false` without error.
    """
    from movio.api_service.app.api_types.avatar_realtime_v3_dto import CancelAvatarRealtimeResponse
    from movio.api_service.app.service.avatar_realtime_v3 import cancel_avatar_realtime_session

    space_id = must_get(request, "space_id", str)
    cancelled = cancel_avatar_realtime_session(stream_id=stream_id, space_id=space_id)

    return StandardAPIResponse(data=CancelAvatarRealtimeResponse(stream_id=stream_id, cancelled=cancelled).model_dump()).to_response(202)
