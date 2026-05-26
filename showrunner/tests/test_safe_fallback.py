import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.llm_scene_planner import LLMScenePlanner, ScenePlannerContext
from showrunner.safe_fallback import ViewportSafeFallbackSceneClient
from showrunner.segment_plan import compile_segment


def _context() -> ScenePlannerContext:
    return ScenePlannerContext(
        page=PageSnapshot(
            url="https://github.com/trending",
            title="Trending repositories on GitHub today",
            visible_text="Trending repositories on GitHub today.",
            viewport_text="Trending repositories on GitHub today.",
        ),
        fallback_url="https://docs.github.com",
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
    assert [cue.cue.op for cue in result.plan.cues] == ["wait", "scroll"]
    assert 17 <= compiled.estimated_speech_sec <= 20
