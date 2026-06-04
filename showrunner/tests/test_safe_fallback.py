import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.llm_scene_planner import LLMScenePlanner, ScenePlannerContext
from showrunner.safe_fallback import ViewportSafeFallbackSceneClient
from showrunner.segment_plan import compile_segment


def _context(*, recent_spoken_texts: tuple[str, ...] = ()) -> ScenePlannerContext:
    return ScenePlannerContext(
        page=PageSnapshot(
            url="https://github.com/trending",
            title="Trending repositories on GitHub today",
            visible_text="Trending repositories on GitHub today.",
            viewport_text="Trending repositories on GitHub today.",
        ),
        fallback_url="https://docs.github.com",
        recent_spoken_texts=recent_spoken_texts,
    )


@pytest.mark.asyncio
async def test_safe_fallback_scout_stays_on_current_page() -> None:
    client = ViewportSafeFallbackSceneClient()
    planner = LLMScenePlanner(client=client)

    result = await planner.scout_next_page(_context())

    assert result.url == "https://github.com/trending"
    assert result.source_label == "safe_fallback"


@pytest.mark.asyncio
async def test_safe_fallback_scene_is_generic_and_valid() -> None:
    planner = LLMScenePlanner(client=ViewportSafeFallbackSceneClient())

    result = await planner.plan_next_scene(_context())
    compiled = compile_segment(result.plan)

    assert result.request.source_label == "safe_fallback"
    assert "Realtime Path" not in compiled.spoken_text
    assert "planner" not in compiled.spoken_text.lower()
    assert "fallback" not in compiled.spoken_text.lower()
    assert [marker.type for marker in compiled.markers] == ["CUE", "CUE"]
    assert [cue.cue.op for cue in result.plan.cues] == ["wander", "scroll"]
    # upper bound nudged 22→24 after the speech rate was recalibrated 2.5→2.2 w/s
    # (2026-06-03): same fixed fallback text now estimates a bit longer.
    assert 16.0 <= compiled.estimated_speech_sec <= 24.0


@pytest.mark.asyncio
async def test_safe_fallback_picks_fresh_variant_when_first_was_used() -> None:
    """Mentor's accountability rule: a second fallback call after the
    first must not return the same paragraph. The internal variant
    rotation picks an unused (LRU) variant on the second call.
    """
    client = ViewportSafeFallbackSceneClient()
    planner = LLMScenePlanner(client=client)

    first = await planner.plan_next_scene(_context())
    first_narration = first.plan.narration

    # The autonomous loop would feed this back as recent_spoken_texts
    # on the next call. Simulate that.
    second = await planner.plan_next_scene(
        _context(recent_spoken_texts=(first_narration,))
    )
    second_narration = second.plan.narration

    assert first_narration != second_narration, (
        "second fallback call must pick a different variant"
    )


@pytest.mark.asyncio
async def test_safe_fallback_rotates_across_consecutive_calls() -> None:
    """Three consecutive fallback fires (the live-run bug) must produce
    three distinct narrations."""
    client = ViewportSafeFallbackSceneClient()
    planner = LLMScenePlanner(client=client)

    history: list[str] = []
    for _ in range(3):
        result = await planner.plan_next_scene(
            _context(recent_spoken_texts=tuple(reversed(history)))
        )
        history.append(result.plan.narration)

    assert len(set(history)) == 3, (
        "three consecutive fallback fires must produce three distinct paragraphs; "
        f"got {len(set(history))} unique"
    )


@pytest.mark.asyncio
async def test_safe_fallback_client_logs_emergency_when_all_variants_repeat(caplog) -> None:
    """Direct client-level test for the emergency-LRU path.

    Tests the safe_fallback client at its responsibility boundary:
    when all variants would overlap the recent history (synthetic
    exhaustion), the client emits its absolute LRU variant and logs
    `safe_fallback.emergency_lru_pick` so the repetition is observable
    rather than silent. The outer planner's anti-repeat re-check
    is a separate concern handled by `_build_valid_scene` — when it
    rejects, the loop counts a planner failure and stops on the
    consecutive-failure alarm. That is the intended behavior for a
    genuinely stuck show.
    """
    import json
    import logging

    from showrunner.safe_fallback import _VARIANTS

    client = ViewportSafeFallbackSceneClient()
    all_variant_text = " ".join(a + " " + b for a, b in _VARIANTS)
    user_payload = json.dumps(
        {
            "current_page": {"url": "https://github.com/trending", "title": "x"},
            "recent_spoken_texts": [all_variant_text] * 4,
        }
    )

    with caplog.at_level(logging.WARNING, logger="showrunner.safe_fallback"):
        raw = await client.complete(
            system="not the scout system",  # forces the scene-authoring path
            messages=[{"role": "user", "content": user_payload}],
        )

    # The client still returns a scene (the LRU variant) — emergency
    # never goes silent on the show.
    parsed = json.loads(raw)
    assert parsed["source_label"] == "safe_fallback"
    assert parsed["authored_shots"], "client must still emit a scene under emergency"

    # And the warning was logged.
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "emergency_lru_pick" in record.getMessage()
        for record in caplog.records
    ), f"expected emergency_lru_pick warning; got records: {messages}"
