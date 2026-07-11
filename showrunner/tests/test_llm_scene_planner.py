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
    parse_scout_result,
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
            {"index": 1, "role": "heading", "text": "Browser automation headline", "selector": "text=Browser automation headline", "region": "top-left"},
            {"index": 2, "role": "button", "text": "Accept all", "selector": "role=button:Accept all", "region": "bottom-center"},
        ),
        scroll_state={"pages_above": 0, "pages_below": 2.5, "vertical_percent": 0, "can_scroll_down": True},
        visible_buttons=("Subscribe", "Accept all"),
    )


def test_stable_system_prompt_contains_invariant_rules() -> None:
    # The system prompt holds the rules. It's the same on every call so
    # the prompt cache can read it cheaply.
    assert "Return exactly ONE JSON object" in STABLE_SYSTEM_PROMPT
    assert "Do not ask to solve CAPTCHA" in STABLE_SYSTEM_PROMPT
    assert "authored_shots" in STABLE_SYSTEM_PROMPT
    assert "Exploration mandate" in STABLE_SYSTEM_PROMPT
    assert "16-26 seconds" in STABLE_SYSTEM_PROMPT
    # rate hint is built from DEFAULT_WORDS_PER_SECOND (calibrated 2026-06-03 to
    # the measured real output ~2.2 w/s); assert via the constant, not a literal.
    from showrunner.segment_plan import DEFAULT_WORDS_PER_SECOND
    assert f"{DEFAULT_WORDS_PER_SECOND:.1f} words per second" in STABLE_SYSTEM_PROMPT
    assert "42-60 spoken words" in STABLE_SYSTEM_PROMPT
    assert "Use 2 authored_shots for verdict scenes" in STABLE_SYSTEM_PROMPT
    assert "3-shot fragment roughly 14-16 words" in STABLE_SYSTEM_PROMPT
    assert "Count words before replying" in STABLE_SYSTEM_PROMPT
    assert "26 seconds" in STABLE_SYSTEM_PROMPT
    assert "Do not highlight sidebar" in STABLE_SYSTEM_PROMPT
    assert "Act like the browser is a camera" in STABLE_SYSTEM_PROMPT
    assert "Screenshot pixels are useful" not in STABLE_SYSTEM_PROMPT
    assert "prefer a visible click cue" in STABLE_SYSTEM_PROMPT
    # Post-3e rewrite: the handoff rule moved into the new
    # "Choosing the right action" section (rule E), worded as
    # "Page-changing cues ... are HANDOFFS."
    assert "are HANDOFFS" in STABLE_SYSTEM_PROMPT
    assert "Choosing the right action" in STABLE_SYSTEM_PROMPT
    assert "Do not set positive lead_ms" in STABLE_SYSTEM_PROMPT
    # 2026-06-03: persona/voice is now sourced ONCE from SHOW_VOICE (no
    # hand-copied, drifted persona block in the reactive prompt anymore), so
    # the fallback sounds IDENTICAL to the episode author.
    assert "SHOW VOICE — who the host is" in STABLE_SYSTEM_PROMPT
    # 2026-06-04: persona is now first-person identity (not a third-person "the
    # host is a razor-tongued woman..." sketch). Pin the first-person identity
    # marker instead, which the reactive fallback must still inherit verbatim.
    assert "I host Repo Roast" in STABLE_SYSTEM_PROMPT
    assert "EXPLAIN WHAT YOU UNDERSTOOD" in STABLE_SYSTEM_PROMPT  # explain-don't-recite reaches the fallback too
    # The retired persona must NOT linger here — it was contradicting SHOW_VOICE
    # in the same call.
    assert "amused prosecutor" not in STABLE_SYSTEM_PROMPT
    assert "late-night desk" not in STABLE_SYSTEM_PROMPT
    assert "bouncer" not in STABLE_SYSTEM_PROMPT.lower()
    assert "Avoid Hugging Face model pages" in STABLE_SYSTEM_PROMPT
    assert "one useful repair note" in STABLE_SYSTEM_PROMPT
    # 3e: the old "Targetless authored cues are rejected" phrasing
    # was folded into the new selector-shape rule (rule E in
    # "Choosing the right action") which is stricter and clearer.
    assert "Bare phrases like" in STABLE_SYSTEM_PROMPT
    assert "are rejected" in STABLE_SYSTEM_PROMPT
    assert "GitHub repo review discipline" in STABLE_SYSTEM_PROMPT
    assert "README content" in STABLE_SYSTEM_PROMPT
    # Metadata-skip rule was removed 2026-05-28. The new prompt now says
    # metadata IS FAIR GAME for the roast but README substance leads.
    assert "METADATA" in STABLE_SYSTEM_PROMPT and "FAIR GAME" in STABLE_SYSTEM_PROMPT
    assert "README substance" in STABLE_SYSTEM_PROMPT
    # 3d rewording of the visible-link rule replaced "use a visible
    # `click` cue" with stronger language; assert the post-3d phrasing
    # plus the new lock + README + selector-shape invariants.
    assert "you MUST use a `click` cue with `element:N`" in STABLE_SYSTEM_PROMPT
    assert "HOST LOCK" in STABLE_SYSTEM_PROMPT
    assert "README ON REPO ROOT" in STABLE_SYSTEM_PROMPT
    assert "SELECTOR SHAPE" in STABLE_SYSTEM_PROMPT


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
    assert "scroll_state" in text
    assert "screenshot_provided" in text
    assert "visible_element_count" in text
    assert "text inside images/screenshots is not necessarily selectable" in text
    assert "pages_below" in text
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


def test_parse_scene_request_tolerates_trailing_hallucinated_json() -> None:
    """Live regression (2026-05-26 09:28). Claude closed a valid scene
    JSON object at char 814 of an 879-char response, then continued
    generating `,"fallback_url":"..."}` as if the object were still
    open. Strict json.loads rejected with "Extra data at char 814",
    the planner counted a failure, and scene 2 fell through to
    safe_fallback (generic scroll content) instead of a real roast.

    _loads_object now uses JSONDecoder.raw_decode, which parses the
    longest valid prefix and ignores anything after. This test pins
    that tolerance against the exact pattern from the trace.
    """
    real_response = (
        '{"url":"https://github.com/affaan-m/ECC",'
        '"topic":"ECC About blurb and dot-folder museum",'
        '"source_label":"GitHub repo",'
        '"authored_shots":[{"narration":"About blurb.",'
        '"cue":{"op":"highlight","target":"text=foo"},'
        '"anchor":"blurb"}],"fallback_url":"https://example.com"}'
        ',"fallback_url":"https://github.com/affaan-m/ECC#readme-ov-file"}'
    )
    request = parse_scene_request(
        real_response,
        page=_page("https://github.com/affaan-m/ECC"),
        fallback_url="https://github.com/affaan-m/ECC",
    )
    assert request.url == "https://github.com/affaan-m/ECC"
    assert request.topic == "ECC About blurb and dot-folder museum"
    # The first complete object wins; the dangling extra fields are dropped.


def test_parse_scout_result_accepts_minimal_json() -> None:
    result = parse_scout_result(
        json.dumps({"url": "https://github.com/trending", "topic": "GitHub trending"}),
        page=_page("https://example.com/article"),
        fallback_url="https://docs.github.com",
    )

    assert result.url == "https://github.com/trending"
    assert result.topic == "GitHub trending"
    assert result.fallback_url == "https://docs.github.com"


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
async def test_llm_scene_planner_trims_raw_history_to_recent_turns() -> None:
    client = FakeSceneClient([
        json.dumps({"url": "https://github.com/trending", "topic": "scene one"}),
        json.dumps({"url": "https://wikipedia.org/wiki/Software", "topic": "scene two"}),
        json.dumps({"url": "https://arxiv.org/list/cs.AI/recent", "topic": "scene three"}),
    ])
    planner = LLMScenePlanner(client=client, max_history_messages=4)

    ctx = ScenePlannerContext(page=_page())
    await planner.plan_next_scene(ctx)
    await planner.plan_next_scene(ctx)
    await planner.plan_next_scene(ctx)

    assert len(planner.history) == 4
    assistant_messages = [m["content"] for m in planner.history if m["role"] == "assistant"]
    assert "scene one" not in "\n".join(assistant_messages)
    assert "scene two" in assistant_messages[0]
    assert "scene three" in assistant_messages[1]


@pytest.mark.asyncio
async def test_llm_scene_planner_scouts_without_appending_scene_history() -> None:
    client = FakeSceneClient(json.dumps({"url": "https://github.com/trending", "topic": "GitHub trending"}))
    planner = LLMScenePlanner(client=client)

    result = await planner.scout_next_page(ScenePlannerContext(page=_page()))

    assert result.url == "https://github.com/trending"
    assert result.topic == "GitHub trending"
    assert planner.history == []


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
async def test_llm_scene_planner_rejects_overlong_segment_before_history_append() -> None:
    long_narration = " ".join(["word"] * 120)
    client = FakeSceneClient([
        json.dumps({
            "url": "https://github.com/trending",
            "topic": "too long",
            "authored_shots": [
                {
                    "narration": long_narration,
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "word",
                }
            ],
        }),
        json.dumps({
            "url": "https://github.com/trending",
            "topic": "still too long",
            "authored_shots": [
                {
                    "narration": long_narration,
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "word",
                }
            ],
        }),
    ])
    planner = LLMScenePlanner(client=client)

    with pytest.raises(ScenePlannerError, match="repair attempt failed"):
        await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/trending")))
    # Diff C: one initial attempt + one repair attempt = 2 LLM calls total.
    # Previously the planner allowed up to 3 attempts; that was the dominant
    # latency sink (~18 s per pushed scene). Now we go straight to the
    # safe_fallback after one repair.
    assert len(client.calls) == 2
    assert planner.history == []


@pytest.mark.asyncio
async def test_llm_scene_planner_repairs_one_overlong_segment() -> None:
    long_narration = " ".join(["word"] * 90)
    repaired = json.dumps({
        "url": "https://github.com/trending",
        "topic": "short repair",
        "authored_shots": [
            {
                "narration": (
                    "This README makes a bold promise, and the structure is not terrible. "
                    "I see stars, headings, and just enough confidence to make me suspicious. "
                    "The repair note is simple: move the install command higher and prove the demo works before the victory lap."
                ),
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "bold promise",
            }
        ],
    })
    client = FakeSceneClient([
        json.dumps({
            "url": "https://github.com/trending",
            "topic": "too long",
            "authored_shots": [
                {
                    "narration": long_narration,
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "word",
                }
            ],
        }),
        repaired,
    ])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/trending")))

    assert result.raw_response == repaired
    assert len(client.calls) == 2
    assert "42-48 spoken words" in client.calls[1][1][-1]["content"][0]["text"]
    assert len(planner.history) == 2
    assert planner.history[-1]["content"] == repaired


@pytest.mark.asyncio
async def test_llm_scene_planner_repairs_too_wordy_segment_before_push() -> None:
    # 56 words total: 27 + 29. Under the 22.0s length ceiling
    # (56/2.5 = 22.4s overflows so trim slightly to 21.6s = 54w)
    # ... wait we want OVER the 55-word wordy cap. 56 words = 22.4s,
    # which is OVER the 22.0s length ceiling — that hits "too long"
    # first. Need a count > 55 AND speech-sec ≤ 22.0.
    # 56 words / 2.5wps = 22.4s — over the 22.0s ceiling. So the
    # length gate triggers before the wordy gate. To isolate the
    # wordy gate, exactly 56 words isn't feasible inside the new
    # band: words / 2.5 > 22 once words > 55, by definition.
    # The wordy gate is now effectively redundant with the length
    # gate at the current thresholds. We test the LENGTH path here
    # since that's what fires first in practice.
    too_wordy_shot_1 = (
        "This repo opens with a confident automation promise that wraps a thin "
        "product, so the page deserves careful evidence-driven reading before any "
        "typography joke lands here."
    )
    too_wordy_shot_2 = (
        "I see the headline and the call to action, so my repair note is boring "
        "but real: show one working demo before the victory parade today, clearly, "
        "and concretely with receipts, not just confident vibes."
    )
    repaired = json.dumps({
        "url": "https://github.com/trending",
        "topic": "budget repair",
        "authored_shots": [
            {
                "narration": (
                    "This repo opens with a confident automation promise, and the page gives us enough visible structure to start asking for receipts."
                ),
                "cue": {"op": "point", "target": "element:1"},
                "anchor": "confident automation promise",
            },
            {
                "narration": (
                    "The joke is simple: typography is not telemetry. Repair note: show one working demo before the victory parade on stream right now."
                ),
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "typography is not telemetry",
            },
        ],
    })
    client = FakeSceneClient([
        json.dumps({
            "url": "https://github.com/trending",
            "topic": "too wordy",
            "authored_shots": [
                {
                    "narration": too_wordy_shot_1,
                    "cue": {"op": "point", "target": "element:1"},
                    "anchor": "confident automation promise",
                },
                {
                    "narration": too_wordy_shot_2,
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "headline and the call",
                },
            ],
        }),
        repaired,
    ])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/trending")))

    assert result.raw_response == repaired
    assert len(client.calls) == 2
    # 3e: at the widened 22.0s / 55-word thresholds, any over-cap
    # word count automatically overflows the length gate too, and
    # compile_segment checks length BEFORE the word count gate.
    # So the repair message that fires here is "too long," not
    # "too wordy" — both kick the LLM down the same length-repair
    # branch with the same `42-48 spoken words` target.
    repair_text = client.calls[1][1][-1]["content"][0]["text"]
    assert "too long" in repair_text or "too wordy" in repair_text
    assert "42-48 spoken words" in repair_text
    assert len(planner.history) == 2


@pytest.mark.asyncio
async def test_llm_scene_planner_accepts_metadata_mentions() -> None:
    """The metadata-skip gate was REMOVED 2026-05-28 (operator decision):
    stars, commits, issues, releases, sponsor buttons are now fair game
    for the roast. A scene that mentions them MUST be accepted without
    repair (previously got rejected and forced a second LLM call)."""
    scene = json.dumps({
        "url": "https://github.com/example/repo",
        "topic": "metadata receipts",
        "authored_shots": [
            {
                "narration": (
                    "Stars sit at twelve thousand and the last commit landed four months ago, "
                    "which is its own kind of receipt about the maintenance posture here."
                ),
                "cue": {"op": "point", "target": "element:1"},
                "anchor": "twelve thousand",
            },
            {
                "narration": (
                    "Twenty-eight open issues, none labeled, and that tells the audience "
                    "exactly how active the triage queue actually runs in practice today."
                ),
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "Twenty-eight",
            },
        ],
    })
    client = FakeSceneClient([scene])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/example/repo")))

    # Scene is accepted on first call — no repair, no fallback.
    assert result.raw_response == scene
    assert len(client.calls) == 1
    assert result.used_fallback is False


@pytest.mark.asyncio
async def test_llm_scene_planner_repairs_page_handoff_scene_error() -> None:
    bad = json.dumps({
        "url": "https://github.com/trending",
        "topic": "bad handoff",
        "authored_shots": [
            {
                "narration": "I am opening GitHub Trending now.",
                "cue": {"op": "navigate", "target": "https://github.com/trending"},
                "anchor": "GitHub Trending",
            },
            {
                "narration": "Now I am highlighting the first repo after navigation.",
                "cue": {"op": "highlight", "target": "repo"},
                "anchor": "first repo",
            },
        ],
    })
    repaired = json.dumps({
        "url": "https://github.com/trending",
        "topic": "fixed handoff",
        "authored_shots": [
            {
                "narration": "This page has enough generic artifact smoke to point at, but the actual repository receipts are elsewhere, and I refuse to grade vapor.",
                "cue": {"op": "point", "target": "text=Browser automation headline"},
                "anchor": "generic artifact smoke",
            },
            {
                "narration": "Repair note: I am opening Trending as a clean handoff, then the next scene can judge visible repos instead of hallucinating winners.",
                "cue": {"op": "navigate", "target": "https://github.com/trending"},
                "anchor": "opening Trending",
            },
        ],
    })
    client = FakeSceneClient([bad, repaired])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://example.com/article")))

    assert result.raw_response == repaired
    assert len(client.calls) == 2
    assert "changes the page" in client.calls[1][1][-1]["content"][0]["text"]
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


@pytest.mark.asyncio
async def test_scene_attempt_count_is_one_on_first_response_success() -> None:
    """Diff C observability: when the first LLM response is already valid,
    scene_attempt_count must be 1 and repair_reasons must be empty.

    This is the happy path that should be most common after Diff C makes
    the repo-anchor schema authoritative — the LLM can't author obviously
    invalid scenes if it's picking from an enumerated list.
    """
    valid = json.dumps({
        "url": "https://github.com/example/repo",
        "topic": "first try ok",
        "authored_shots": [
            {
                "narration": "This README claims a quickstart, and the receipt is right there in the install section above the philosophy paragraph today.",
                "cue": {"op": "point", "target": "element:1"},
                "anchor": "this README claims",
            },
            {
                "narration": "Polish note: move the install command above the philosophy and the page doubles its perceived clarity for new visitors right now today.",
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "Polish note",
            },
        ],
    })
    client = FakeSceneClient([valid])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/example/repo")))

    assert result.scene_attempt_count == 1
    assert result.repair_reasons == ()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_scene_attempt_count_is_two_when_one_repair_succeeds() -> None:
    """Diff C observability: when the first response is invalid but the
    one repair attempt succeeds, scene_attempt_count must be 2 and
    repair_reasons must contain the validator message from the first
    failed attempt."""
    bad = json.dumps({
        "url": "https://github.com/example/repo",
        "topic": "too long",
        "authored_shots": [
            {
                "narration": " ".join(["word"] * 90),
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "word",
            }
        ],
    })
    repaired = json.dumps({
        "url": "https://github.com/example/repo",
        "topic": "repaired length",
        "authored_shots": [
            {
                "narration": "This README claims a quickstart and the receipt is right there in the install path today; refreshingly direct for once.",
                "cue": {"op": "point", "target": "element:1"},
                "anchor": "this README claims",
            },
            {
                "narration": "Polish note: keep the install command above the philosophy so new visitors don't bounce on the first scroll, and the page works.",
                "cue": {"op": "scroll", "value": "down"},
                "anchor": "Polish note",
            },
        ],
    })
    client = FakeSceneClient([bad, repaired])
    planner = LLMScenePlanner(client=client)

    result = await planner.plan_next_scene(ScenePlannerContext(page=_page("https://github.com/example/repo")))

    assert result.scene_attempt_count == 2
    assert len(result.repair_reasons) == 1
    assert "too long" in result.repair_reasons[0].lower()
    assert len(client.calls) == 2


# ─── README-first gate (Roast Mode) ───────────────────────────────────


def _tree_click_plan() -> "SegmentPlan":
    from showrunner.segment_plan import SegmentPlan, SegmentCue
    from showrunner.cues import BrowserCue
    return SegmentPlan(
        title="Open docs/superpowers",
        narration="Into the docs/superpowers folder to see what's hiding in there.",
        cues=(
            SegmentCue(
                anchor="docs/superpowers",
                cue=BrowserCue(op="click", target='css=a[href$="/foo/bar/tree/main/docs/superpowers"]'),
            ),
        ),
    )


def test_readme_first_gate_blocks_tree_click_before_overview() -> None:
    from showrunner.llm_scene_planner import _check_readme_first_gate
    from showrunner.show_state import RepoRoastState
    state = RepoRoastState(current_repo="foo/bar", readme_overview_done=False)
    with pytest.raises(ScenePlannerError, match="file_tree_click_blocked_before_readme"):
        _check_readme_first_gate(_tree_click_plan(), state, _page("https://github.com/foo/bar"))


def test_readme_first_gate_allows_tree_click_after_overview() -> None:
    from showrunner.llm_scene_planner import _check_readme_first_gate
    from showrunner.show_state import RepoRoastState
    state = RepoRoastState(current_repo="foo/bar", readme_overview_done=True)
    # Should not raise once the README overview is covered.
    _check_readme_first_gate(_tree_click_plan(), state, _page("https://github.com/foo/bar"))


def test_readme_first_gate_allows_install_file_in_install_phase() -> None:
    from showrunner.llm_scene_planner import _check_readme_first_gate
    from showrunner.show_state import RepoRoastState
    from showrunner.segment_plan import SegmentPlan, SegmentCue
    from showrunner.cues import BrowserCue
    state = RepoRoastState(current_repo="foo/bar", readme_overview_done=False, phase="install")
    plan = SegmentPlan(
        title="Peek install.sh",
        narration="The install script — let me see how many steps this really is.",
        cues=(
            SegmentCue(
                anchor="install",
                cue=BrowserCue(op="click", target='css=a[href$="/foo/bar/blob/main/install.sh"]'),
            ),
        ),
    )
    # install/package file during the install phase is the allowed exception.
    _check_readme_first_gate(plan, state, _page("https://github.com/foo/bar"))


def test_readme_first_gate_noop_without_show_state() -> None:
    from showrunner.llm_scene_planner import _check_readme_first_gate
    # Older call sites pass show_state=None — gate must be a no-op.
    _check_readme_first_gate(_tree_click_plan(), None, _page("https://github.com/foo/bar"))


def test_web_search_tool_kwargs_off_by_default_and_author_only() -> None:
    """Web search is OFF by default (body byte-identical to before), and the
    tool is only built when web_search_max_uses > 0 — set ONLY on the author
    client, never the reactive planner (run_autonomous_loop wires it)."""
    from showrunner.llm_scene_planner import AnthropicSceneClient
    c = AnthropicSceneClient(api_key="x", model="m")
    assert c.web_search_max_uses == 0
    assert c._web_search_tool_kwargs() == {}                 # off → no tools kwarg
    c.web_search_max_uses = 3
    kw = c._web_search_tool_kwargs()
    assert kw["tools"][0]["type"] == "web_search_20250305"
    assert kw["tools"][0]["max_uses"] == 3
