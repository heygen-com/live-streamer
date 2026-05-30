"""Tests for the chat_reactor module — the LLM-driven mid-episode
chat reaction author."""

from __future__ import annotations

import json
from typing import Any

import pytest

from showrunner import chat_reactor
from showrunner.chat_reactor import (
    _build_user_payload,
    _has_transitional_close,
    _trim_to_speech_cap,
    author_chat_reaction,
)


class _FakeClient:
    """Records calls and returns a canned response.

    Mirrors the SceneTextClient shape (`async complete(*, system,
    messages) -> str`)."""

    def __init__(self, response: str) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response


class _RaisingClient:
    """Always raises on complete() — verifies the author returns None
    on any LLM transport failure rather than propagating."""

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        raise RuntimeError("simulated network failure")


@pytest.mark.asyncio
async def test_author_returns_none_for_empty_messages() -> None:
    """No messages → no LLM call → None. Defensive early-return."""
    client = _FakeClient(response='{"narration": "should never see this"}')
    out = await author_chat_reaction(client, messages=())
    assert out is None
    assert client.calls == []  # no LLM call burned


@pytest.mark.asyncio
async def test_author_returns_narration_on_well_formed_json() -> None:
    client = _FakeClient(response='{"narration": "[snarky] alright chat is hyped, anyway"}')
    out = await author_chat_reaction(
        client,
        messages=("yo this is fire", "lets goooo"),
        current_repo_url="https://github.com/foo/bar",
    )
    assert out == "[snarky] alright chat is hyped, anyway"


@pytest.mark.asyncio
async def test_author_returns_none_when_llm_says_NONE() -> None:
    """The skip path: if chat is too neutral / off-topic, the LLM
    returns just NONE (not JSON), and the author returns None so
    the caller skips this batch."""
    client = _FakeClient(response="NONE")
    out = await author_chat_reaction(client, messages=("hi", "hello"))
    assert out is None


@pytest.mark.asyncio
async def test_author_returns_none_when_llm_raises() -> None:
    """Network blip or quota error → None, no exception propagation.
    The worker treats None as "no reaction this cycle"."""
    out = await author_chat_reaction(_RaisingClient(), messages=("foo",))
    assert out is None


@pytest.mark.asyncio
async def test_author_returns_none_on_malformed_json() -> None:
    """LLM returned garbage instead of JSON. The author logs a warning
    and returns None — don't crash the worker."""
    client = _FakeClient(response="this is not valid json at all {{{")
    out = await author_chat_reaction(client, messages=("foo",))
    assert out is None


@pytest.mark.asyncio
async def test_author_strips_code_fence_before_parsing() -> None:
    """Models occasionally wrap JSON in ```json fences despite the
    explicit instruction. The author strips the fence and tries to
    parse the inner content."""
    client = _FakeClient(
        response='```json\n{"narration": "[deadpan] noted, anyway"}\n```'
    )
    out = await author_chat_reaction(client, messages=("test",))
    assert out == "[deadpan] noted, anyway"


@pytest.mark.asyncio
async def test_author_returns_none_when_narration_field_empty() -> None:
    """Valid JSON shape but empty narration string. Treat as skip."""
    client = _FakeClient(response='{"narration": ""}')
    out = await author_chat_reaction(client, messages=("test",))
    assert out is None


@pytest.mark.asyncio
async def test_author_returns_none_when_response_not_dict() -> None:
    """Valid JSON but a list/string at the top level. Skip."""
    client = _FakeClient(response='["not", "a", "dict"]')
    out = await author_chat_reaction(client, messages=("test",))
    assert out is None


@pytest.mark.asyncio
async def test_author_truncates_overlong_narration_to_speech_cap() -> None:
    """The 18s reaction cap — narration that overruns gets sentences
    dropped from the END until it fits."""
    # ~120 spoken words → ~48s of speech, well over the 18s cap.
    long_narration = (
        "First sentence is long enough to count for real here. " * 12
        + "And a final transitional anyway."
    )
    client = _FakeClient(response=json.dumps({"narration": long_narration}))
    out = await author_chat_reaction(client, messages=("test",))
    assert out is not None
    # Result must be under the 18s reaction cap.
    from showrunner.segment_plan import estimate_speech_seconds
    assert estimate_speech_seconds(out) <= chat_reactor._MAX_REACTION_SPEECH_SEC


@pytest.mark.asyncio
async def test_author_passes_bridge_context_into_user_payload() -> None:
    """The LLM must see the bridge context (last-spoken + next-queued
    narration) so the reaction lands between the two known lines, not
    as a cold interjection.

    2026-05-29 v2: replaced the old last_scene_title / excerpt fields
    with explicit `last_spoken_narration` + `next_queued_narration` so
    the LLM has the exact text on both sides of the gap."""
    client = _FakeClient(response='{"narration": "ok anyway"}')
    await author_chat_reaction(
        client,
        messages=("hello",),
        current_repo_url="https://github.com/astral-sh/ruff",
        current_repo_about="An extremely fast Python linter.",
        last_spoken_narration="That's the install — one line, honestly impressive.",
        next_queued_narration="Now look at the README — half of it is a flex.",
        show_memory="Prior repo: foo/bar score 38",
    )
    assert len(client.calls) == 1
    user_msg = client.calls[0]["messages"][0]
    assert user_msg["role"] == "user"
    payload = json.loads(user_msg["content"])
    assert payload["messages"] == ["hello"]
    assert payload["current_repo_url"] == "https://github.com/astral-sh/ruff"
    assert payload["current_repo_about"] == "An extremely fast Python linter."
    assert "one line, honestly impressive" in payload["last_spoken_narration"]
    assert "half of it is a flex" in payload["next_queued_narration"]
    assert "foo/bar" in payload["show_memory"]


@pytest.mark.asyncio
async def test_author_system_prompt_includes_show_voice() -> None:
    """The reaction must inherit the bouncer persona — same SHOW_VOICE
    block the episode author uses. Without it the reactions would read
    in customer-service voice instead of in-character."""
    from showrunner.show_voice import SHOW_VOICE
    client = _FakeClient(response='{"narration": "x anyway"}')
    await author_chat_reaction(client, messages=("hi",))
    assert SHOW_VOICE in client.calls[0]["system"]


@pytest.mark.asyncio
async def test_author_system_prompt_contains_hard_safety_rules() -> None:
    """Defense in depth — even if the per-call payload omits the
    safety rails, the system prompt always carries them."""
    client = _FakeClient(response='{"narration": "x anyway"}')
    await author_chat_reaction(client, messages=("hi",))
    system = client.calls[0]["system"].lower()
    assert "never quote a viewer verbatim" in system or "paraphrase" in system
    assert "@handles" in system or "@handle" in system
    # Length cap mentioned.
    assert "18 second" in system or "≤18" in system


def test_has_transitional_close_matches_common_phrases() -> None:
    """The LLM is asked to end with a bridge phrase. Loose match —
    used only for telemetry, never to reject a reaction."""
    assert _has_transitional_close("[snarky] noted, anyway.")
    assert _has_transitional_close("alright back to it!")
    assert _has_transitional_close("moving on")
    assert _has_transitional_close("ok where were we?")
    # No transitional phrase → False (but the reaction is still kept).
    assert not _has_transitional_close("So that's my take. Final answer.")


def test_trim_to_speech_cap_is_noop_under_cap() -> None:
    """A short narration that already fits shouldn't be modified."""
    short = "Quick aside, anyway."
    assert _trim_to_speech_cap(short) == short


def test_trim_to_speech_cap_drops_trailing_sentences_when_over() -> None:
    """When over the cap, drop full sentences from the tail until under."""
    over = (
        "Sentence one is here for sure. "
        + "Sentence two is also long enough to count. " * 10
        + "Sentence three is short."
    )
    out = _trim_to_speech_cap(over)
    from showrunner.segment_plan import estimate_speech_seconds
    assert estimate_speech_seconds(out) <= chat_reactor._MAX_REACTION_SPEECH_SEC
    # Must preserve at least one sentence.
    assert len(out) > 0


def test_build_user_payload_uses_sentinel_for_empty_bridge_context() -> None:
    """When neither last_spoken_narration nor next_queued_narration is
    supplied (cold start / empty deque), the payload still carries
    those keys with sentinel strings so the LLM knows it's at a
    boundary instead of seeing missing fields."""
    payload = _build_user_payload(messages=("a",))
    assert payload["messages"] == ["a"]
    assert "fresh start" in payload["last_spoken_narration"]
    assert "next scene is still being authored" in payload["next_queued_narration"]
    assert "current_repo_url" not in payload


def test_build_user_payload_caps_show_memory_length() -> None:
    """Show memory can be long — cap to 400 chars so we don't double
    the LLM cost per reaction."""
    long_memory = "x" * 2000
    payload = _build_user_payload(messages=("a",), show_memory=long_memory)
    assert len(payload["show_memory"]) == 400
