import json

import httpx
import pytest

from showrunner.commit_queue import CommitQueue
from showrunner.producer_client import ProducerClient, ProducerClientError
from showrunner.segment_plan import compile_segment, parse_segment_plan


def _planned_segment():
    compiled = compile_segment(
        parse_segment_plan(
            json.dumps({
                "title": "Pricing scan",
                "narration": "I am opening the pricing page now. Watch the limits column.",
                "cues": [{"anchor": "pricing page", "op": "click", "target": "Pricing nav"}],
            })
        )
    )
    return CommitQueue().plan(compiled, segment_id="seg-1")


@pytest.mark.asyncio
async def test_append_segment_enables_direct_mode_then_posts_clean_script_and_sidecar_markers():
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(
            200,
            json={
                "accepted": True,
                "runway_sec": 18.5,
                "runway_before_sec": 9.5,
                "queue_depth_sentences": 2,
                "sentences_enqueued": 0,
                "session_id": "stream-1",
                "buffered_bytes": 1234,
            },
        )

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        result = await client.append_segment(_planned_segment())

    assert result.accepted is True
    assert result.runway_sec == 18.5
    assert result.buffered_bytes == 1234
    body = json.loads(requests[1].content)
    assert requests[0].url.path == "/producer/direct_mode"
    assert requests[1].url.path == "/producer/push_segment"
    assert body["segment_id"] == "seg-1"
    assert body["max_runway_sec"] == 30.0   # (C) 2026-06-01: runway pulled toward live
    assert body["script"] == "I am opening the pricing page now. Watch the limits column."
    assert "[CUE:" not in body["script"]
    assert body["markers"][0]["type"] == "CUE"
    assert body["markers"][0]["char_offset"] == body["script"].index("pricing page")


@pytest.mark.asyncio
async def test_append_segment_strips_voice_tags_from_script_before_sending_to_heygen():
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(
            200,
            json={
                "accepted": True,
                "runway_sec": 8.0,
                "queue_depth_sentences": 0,
                "sentences_enqueued": 0,
                "session_id": "stream-1",
                "buffered_bytes": 100,
            },
        )

    compiled = compile_segment(
        parse_segment_plan(
            json.dumps({
                "title": "Tagged",
                "narration": "Okay, [sighs] now we look at pricing.",
                "cues": [{"anchor": "pricing", "op": "highlight", "target": "pricing"}],
            })
        )
    )
    segment = CommitQueue().plan(compiled, segment_id="seg-tagged")

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        await client.append_segment(segment)

    # 2026-05-28 (revert): voice-control tags are now PASSED THROUGH to
    # HeyGen so its TTS can interpret them as prosody hints. The earlier
    # stripping was defensive against a voice-id-specific issue where
    # HeyGen pronounced "[sighs]" as a word; testing again on production
    # with the current voice. Captions are kept clean by the orchestrator's
    # /producer/words SSE proxy which strips bracket-only word events
    # before forwarding to clients.
    #
    # The script we send INCLUDES the brackets (compiled.spoken_text);
    # marker char_offsets are still measured against word_tracking_text
    # (the stripped form). They no longer align with the sent script if
    # HeyGen emits brackets as word events — observable as
    # marker_alignment_drift_ms in the word_tracker.
    body = json.loads(requests[1].content)
    assert body["script"] == "Okay, [sighs] now we look at pricing."
    assert "[sighs]" in body["script"]
    # Marker offsets are computed against alignment_text (stripped) so
    # they're INDEPENDENT of whether the script has brackets:
    assert body["markers"][0]["char_offset"] == compiled.word_tracking_text.index("pricing")


@pytest.mark.asyncio
async def test_append_segment_raises_on_rejection():
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(503, text="no streaming session")

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProducerClientError, match="HTTP 503"):
            await client.append_segment(_planned_segment())


@pytest.mark.asyncio
async def test_append_segment_returns_deferred_result_for_runway_threshold_rejection():
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(
            409,
            json={
                "accepted": False,
                "reason": "runway_above_direct_push_threshold",
                "runway_sec": 25.2,
                "queue_depth_sentences": 0,
                "sentences_enqueued": 0,
                "session_id": "stream-1",
            },
        )

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        result = await client.append_segment(_planned_segment())

    assert result.accepted is False
    assert result.reason == "runway_above_direct_push_threshold"
    assert result.runway_sec == 25.2


@pytest.mark.asyncio
async def test_append_segment_returns_deferred_result_for_player_clock_not_ready():
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(
            409,
            json={
                "accepted": False,
                "reason": "player_clock_not_ready",
                "runway_sec": 12.0,
                "queue_depth_sentences": 0,
                "sentences_enqueued": 0,
                "session_id": "stream-1",
            },
        )

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        result = await client.append_segment(_planned_segment())

    assert result.accepted is False
    assert result.reason == "player_clock_not_ready"
    assert result.runway_sec == 12.0


@pytest.mark.asyncio
async def test_runway_returns_json_object():
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/producer/direct_mode":
            return httpx.Response(200, json={"accepted": True, "external_producer_mode": True})
        return httpx.Response(200, json={"runway_sec": 12.0, "queue_depth_sentences": 1})

    async with ProducerClient(base_url="http://orchestrator", transport=httpx.MockTransport(handler)) as client:
        assert await client.runway() == {"runway_sec": 12.0, "queue_depth_sentences": 1}
        assert await client.runway() == {"runway_sec": 12.0, "queue_depth_sentences": 1}

    assert [request.url.path for request in requests] == [
        "/producer/direct_mode",
        "/producer/runway",
        "/producer/runway",
    ]
