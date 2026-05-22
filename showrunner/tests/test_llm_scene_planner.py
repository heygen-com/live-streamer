"""Tests for the multi-turn LLM scene planner."""

import json

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.llm_scene_planner import (
    FailoverScenePlanner,
    LLMScenePlanner,
    STABLE_SYSTEM_PROMPT,
    ScenePlannerContext,
    ScenePlannerError,
    build_user_turn_content,
    parse_scene_request,
)
from showrunner.memory import PromptMemory
from showrunner.segment_plan import compile_segment


class FakeSceneClient:
    """In-process stand-in for AnthropicSceneClient — captures every call
    so tests can assert on the full multi-turn shape the planner sends.
    """

    def __init__(self, responses):
        # Accepts a single response, an exception, or a list of either.
        if isinstance(responses, list):
            self._responses = list(responses)
        else:
            self._responses = [responses]
        self.calls: list[tuple[str, list[dict]]] = []
        self.closed = False

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append((system, list(messages)))
        if not self._responses:
            raise RuntimeError("FakeSceneClient ran out of responses")
        head = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(head, Exception):
            raise head
        return head

    async def aclose(self) -> None:
        self.closed = True


def _page(url: str = "https://example.com/article") -> PageSnapshot:
    return PageSnapshot(
        url=url,
        title="Example Article",
        visible_text="This article mentions Browser automation and safe operators.",
        viewport_text="Current viewport has Browser automation headline and a pricing table.",
        viewport_elements=(
            {"role": "heading", "text": "Browser automation headline", "selector": "text=Browser automation headline", "region": "top-left"},
            {"role": "button", "text": "Accept all", "selector": "role=button:Accept all", "region": "bottom-center"},
        ),
        visible_buttons=("Subscribe", "Accept all"),
    )


def test_stable_system_prompt_contains_invariant_rules() -> None:
    # The system prompt holds the rules. It's the same on every call so
    # the prompt cache can read it cheaply.
    assert "Return exactly ONE JSON object" in STABLE_SYSTEM_PROMPT
    assert "Do not ask to solve CAPTCHA" in STABLE_SYSTEM_PROMPT
    assert "authored_shots" in STABLE_SYSTEM_PROMPT
    assert "Exploration mandate" in STABLE_SYSTEM_PROMPT
    assert "20-25 seconds" in STABLE_SYSTEM_PROMPT
    assert "155 words per minute" in STABLE_SYSTEM_PROMPT
    assert "90 spoken words" in STABLE_SYSTEM_PROMPT
    assert "Do not highlight sidebar" in STABLE_SYSTEM_PROMPT


def test_build_user_turn_content_carries_page_and_memory() -> None:
    blocks = build_user_turn_content(
        ScenePlannerContext(
            page=_page(),
            chat_summary="viewer asked about blockers",
            memory=PromptMemory(
                current_state="currently browsing",
                recent_summary="recently discussed browser agents",
                long_summary="long memory",
                durable_rules="do not bypass CAPTCHA",
            ),
        )
    )
    text_block = next(b for b in blocks if b["type"] == "text")
    text = text_block["text"]
    # Per-turn payload (varies per scene) — page snapshot, chat signal, memory
    assert "Browser automation" in text
    assert "Current viewport has Browser automation headline" in text
    assert "current_viewport" in text
    assert "visible_elements" in text
    assert "top-left" in text
    assert "viewer asked about blockers" in text
    assert "do not bypass CAPTCHA" in text
    # Should NOT duplicate the stable rules
    assert "Do not ask to solve CAPTCHA" not in text


def test_build_user_turn_content_includes_image_block_when_screenshot_set() -> None:
    blocks = build_user_turn_content(
        ScenePlannerContext(
            page=_page(),
            page_screenshot=b"\x89PNG\r\nfake-image-bytes" * 10,
        )
    )
    assert blocks[0]["type"] == "image"
    assert blocks[0]["source"]["media_type"] == "image/jpeg"
    assert blocks[-1]["type"] == "text"


def test_build_user_turn_content_text_only_when_no_screenshot() -> None:
    blocks = build_user_turn_content(ScenePlannerContext(page=_page()))
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"


def test_parse_scene_request_accepts_minimal_json() -> None:
    request = parse_scene_request(
        json.dumps({"topic": "current article", "highlight": "Browser automation"}),
        page=_page("https://playwright.dev/docs/locators"),
        fallback_url="https://docs.github.com",
    )
    assert request.url == "https://playwright.dev/docs/locators"
    assert request.fallback_url == "https://docs.github.com"
    assert request.highlight == "Browser automation"


def test_parse_scene_request_requires_type_target_and_value_pair() -> None:
    with pytest.raises(ScenePlannerError, match="provided together"):
        parse_scene_request(
            json.dumps({"topic": "form", "desired_type_target": "css=input"}),
            page=_page(),
        )


def test_parse_scene_request_preserves_blocked_page_when_model_picks_fallback() -> None:
    blocked_page = PageSnapshot(
        url="https://example.com/article",
        title="Just a moment",
        visible_text="Verify you are human before continuing.",
    )
    request = parse_scene_request(
        json.dumps({
            "url": "https://docs.github.com",
            "topic": "blocked article",
            "fallback_url": "https://docs.github.com",
        }),
        page=blocked_page,
    )
    assert request.url == "https://example.com/article"
    assert request.fallback_url == "https://docs.github.com"


@pytest.mark.asyncio
async def test_llm_scene_planner_downgrades_yellow_site_to_read_only() -> None:
    client = FakeSceneClient(
        json.dumps({
            "url": "https://example.com/article",
            "topic": "unknown article",
            "highlight": "Browser automation",
            "desired_click": "role=button:Subscribe",
        })
    )
    planner = LLMScenePlanner(client=client)
    result = await planner.plan_next_scene(ScenePlannerContext(page=_page()))
    payloads = [json.loads(marker.payload) for marker in compile_segment(result.plan).markers]
    assert [p["op"] for p in payloads] == ["navigate", "highlight"]


@pytest.mark.asyncio
async def test_llm_scene_planner_switches_source_for_red_url() -> None:
    client = FakeSceneClient(
        json.dumps({
            "url": "https://example.com/login",
            "topic": "private page",
            "fallback_url": "https://docs.github.com",
        })
    )
    planner = LLMScenePlanner(client=client)
    result = await planner.plan_next_scene(
        ScenePlannerContext(page=_page(), fallback_url="https://docs.github.com")
    )
    compiled = compile_segment(result.plan)
    payloads = [json.loads(marker.payload) for marker in compiled.markers]
    assert "I will not fight the page" in compiled.spoken_text
    assert payloads[0]["target"] == "https://docs.github.com"


@pytest.mark.asyncio
async def test_llm_scene_planner_appends_to_history_across_scenes() -> None:
    """The whole point of multi-turn: Claude sees its own prior outputs."""
    client = FakeSceneClient([
        json.dumps({"url": "https://github.com/trending", "topic": "trending"}),
        json.dumps({"url": "https://wikipedia.org/wiki/Software", "topic": "software"}),
        json.dumps({"url": "https://arxiv.org/list/cs.AI/recent", "topic": "arxiv"}),
    ])
    planner = LLMScenePlanner(client=client)

    ctx = ScenePlannerContext(page=_page())
    await planner.plan_next_scene(ctx)
    await planner.plan_next_scene(ctx)
    await planner.plan_next_scene(ctx)

    # 3 scenes → 6 history entries (3 user + 3 assistant)
    assert len(planner.history) == 6
    # Roles alternate user/assistant
    assert [m["role"] for m in planner.history] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    # On scene 3, the client received the full history of the first two
    system_for_scene_3, messages_for_scene_3 = client.calls[2]
    assert system_for_scene_3 == STABLE_SYSTEM_PROMPT
    # 2 prior turns × 2 + 1 new user turn = 5 messages
    assert len(messages_for_scene_3) == 5
    # The prior assistant turns are the previous scenes' raw JSON
    prior_assistants = [m for m in messages_for_scene_3 if m["role"] == "assistant"]
    assert "trending" in prior_assistants[0]["content"]
    assert "software" in prior_assistants[1]["content"]


@pytest.mark.asyncio
async def test_llm_scene_planner_does_not_append_history_on_planner_error() -> None:
    """If parse fails, the failed turn should NOT pollute history."""
    client = FakeSceneClient([
        "not valid json{{{",  # first call returns garbage
        json.dumps({"url": "https://github.com/trending", "topic": "trending"}),
    ])
    planner = LLMScenePlanner(client=client)

    ctx = ScenePlannerContext(page=_page())
    with pytest.raises(ScenePlannerError):
        await planner.plan_next_scene(ctx)
    # History stayed empty
    assert planner.history == []

    # Second call succeeds and starts fresh
    await planner.plan_next_scene(ctx)
    assert len(planner.history) == 2


@pytest.mark.asyncio
async def test_failover_scene_planner_uses_fallback_on_planner_error() -> None:
    primary_client = FakeSceneClient(ScenePlannerError("primary overloaded"))
    fallback_client = FakeSceneClient(json.dumps({"topic": "fallback scene"}))
    planner = FailoverScenePlanner(
        primary=LLMScenePlanner(client=primary_client),
        fallback=LLMScenePlanner(client=fallback_client),
    )
    result = await planner.plan_next_scene(ScenePlannerContext(page=_page()))
    assert result.used_fallback is True
    assert result.fallback_reason == "primary overloaded"
    assert result.plan.title == "Browse fallback scene"


@pytest.mark.asyncio
async def test_llm_scene_planner_closes_client() -> None:
    client = FakeSceneClient(json.dumps({"topic": "article"}))
    planner = LLMScenePlanner(client=client)
    await planner.aclose()
    assert client.closed is True
