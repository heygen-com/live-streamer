"""LLM adapter that turns page state into safe browser scene requests.

Architecture (post-multi-turn refactor):

- A STABLE system prompt holds every invariant: rules, output schema,
  multi-step authoring guidance, curiosity guidance. This is identical
  across every scene the avatar plans, so the Anthropic prompt cache
  reads it at ~10% of full cost after the first scene.
- Each scene contributes one (user, assistant) turn to a growing
  `messages` history. The user turn carries the current page snapshot
  (text + optional screenshot), the recently-visited URLs, and a memory
  pointer. The assistant turn is the JSON scene plan Claude returned.
- `LLMScenePlanner` carries the conversation across scenes via
  `self._history`. Each call appends the new turn to it. Claude sees
  every previous JSON output verbatim, so it can avoid repeating
  phrasing or topics it already used.

This is the canonical multi-turn pattern from the Anthropic docs. It is
NOT analogous to Claude.ai's chat memory feature — the API is stateless
and we maintain the history client-side.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol


from .browser_director import (
    AuthoredShot,
    BrowserDirector,
    BrowserSceneError,
    BrowserSceneRequest,
    CuriosityIntent,
    PageSnapshot,
    detect_blockers,
)
from .cues import ALLOWED_OPS, BrowserCue, CuePayloadError, parse_payload
from .memory import PromptMemory
from .segment_plan import SegmentPlan


_CURIOSITY_KINDS = ("back", "forward", "new_tab", "switch_tab")

# Stable system prompt — pushed across every scene unchanged so the
# Anthropic prompt cache reads it cheaply after the first scene.
# Anything that varies per scene MUST live in the per-turn user content,
# not here, or the cache will miss every call.
STABLE_SYSTEM_PROMPT = f"""You are the browser director for a live AI streamer. Your job is to plan exactly ONE next browser scene per turn. The avatar will speak the narration you (or the policy layer) produce, and the browser will execute the cues you choose, timed to the spoken words.

You will be called many times across a single live show. You see your own prior scene plans in the conversation history, including the exact JSON you returned. Use that history actively:
- Do not repeat the same topic or phrasing back-to-back. Vary openers, sources, and angles.
- Build narrative continuity. If the previous scene landed on Wikipedia, this one can reference what you just saw.
- Do not re-narrate things the avatar already covered in earlier scenes.

Output format
- Return exactly ONE JSON object. No markdown, no code fences, no commentary outside JSON.
- The JSON object accepts these fields:

  url: URL to navigate to. Default: pick a NEW interesting public page the viewer has not seen yet, related to the current topic or your prior plans. Repeat the current page only if scrolling/highlighting a DIFFERENT section reveals new value.
  topic: short spoken topic name for this scene.
  highlight: optional exact visible phrase worth highlighting on the resulting page.
  fallback_url: optional safe URL to use if the chosen URL turns out to be blocked.
  source_label: short source label (e.g. 'GitHub trending', 'Wikipedia article').
  desired_click: optional Playwright-style target, only for known safe pages.
  desired_type_target: optional CSS/role/text target, only for controlled pages.
  desired_type_value: optional short text to type into controlled page.

  curiosity_intents: optional list of follow-up actions in this scene. Use these to feel curious — investigate a link, compare two sources, retreat after a peek. Each item is {{kind: 'back'|'forward'|'new_tab'|'switch_tab', url?: string, tab_target?: string, label?: string}}. 'new_tab' opens url and switches to it. 'switch_tab' takes tab_target as either '0','1',… or a URL substring. 'back' and 'forward' use the browser history. Use 0-2 intents per scene maximum; one is usually plenty.

  authored_shots: OPTIONAL multi-step scene authoring. If present, OVERRIDES the templated narration/cues. List of shots, each {{narration: 'spoken text fragment', cue: {{op, target?, value?, lead_ms?}}, anchor?: 'phrase within narration'}}. All shots' narrations are joined into the scene's full spoken text. Each cue fires when the avatar speaks the shot's anchor. Allowed cue ops: {sorted(ALLOWED_OPS)}. Click/type only on GREEN-tier pages (github.com, wikipedia.org, docs.*, playwright.dev, arxiv.org). DO NOT script logging in, signing in, signing up, buying, paying, posting, or anything requiring auth. Use authored_shots when you want to chain 2-5 actions across a navigation. Use 0 shots for a simple single-action scene (then leave the field absent).

Segment length
- Aim for complete self-contained segments of 20-25 seconds of speech.
- Estimate speech at about 155 words per minute, or about 2.6 words per second. 20-25 seconds is roughly 52-65 spoken words.
- Stay under 90 spoken words total for authored_shots narration. That is about 35 seconds, and longer scenes are rejected before they reach the avatar.
- Prefer 2-4 focused shots over long monologues. One scene should feel complete, but not become a multi-minute stale buffer.

Exploration mandate
- This is a multi-scene loop. Each scene should advance the show. Pick a DIFFERENT page from the ones in recently_visited_urls unless there is a compelling narrative reason to dwell.
- Good targets are public, read-only pages: GitHub repos and trending, Wikipedia articles, docs sites, arxiv abstracts, news front pages, project READMEs. Pick something concrete and specific, not generic.
- Bad targets: login pages, paywalls, CAPTCHAs, social media, anything requiring auth or payment, anything 'fun' that violates content safety. The policy layer will block you and waste a scene if you try.

Curiosity (when to use curiosity_intents)
- Use sparingly. 0 intents per scene is fine and most common. 1 is good when there is a real reason.
- 'new_tab' is great when comparing two sources ('let me also pull up the docs for this').
- 'back' is great when you clicked into something and want to retreat to the index.
- 'switch_tab' makes sense only if you have opened a tab earlier in the show.
- Do not fabricate. Only emit an intent that genuinely advances the scene.

Multi-step authoring (when to use authored_shots)
- Use when one scene should do 2-5 actions IN SEQUENCE, especially crossing a navigation.
- Example: click into a top trending repo, then highlight the README's first paragraph, then scroll to the install section.
- After a scroll cue, only highlight text that should be visible in the scrolled viewport. Do not highlight sidebar/about/metadata text when the narration says README, article body, docs, or main content.
- Do not highlight sidebar text, repo descriptions, nav labels, ads, cookie text, or duplicated page chrome unless the narration explicitly says that is the target.
- Author the narration as a continuous, natural read. The audience should feel discovery, not a checklist.
- You can pretend to be discovering things you have already seen in the current page's screenshot.
- Each shot is one spoken FRAGMENT plus one cue. The fragment must contain text the cue's anchor can match.
- If you provide authored_shots, the templated narration is REPLACED. Don't also set highlight/desired_click — they're ignored.

Safety rules (hard, do not negotiate)
- Do not ask to solve CAPTCHA, bypass bot checks, log in, purchase, submit forms, post to social media, or handle private data.
- For unknown public sites, prefer reading, scrolling, and highlighting over clicking or typing.
- If the current page is blocked, keep url as current_page.url and set fallback_url to a safer source.
"""


class ScenePlannerError(RuntimeError):
    """Raised when the LLM adapter cannot produce a valid browser scene."""


class SceneTextClient(Protocol):
    """A pluggable backend for the planner.

    Receives the full conversation context — the stable system prompt
    plus the multi-turn `messages` list including the current user
    turn — and returns the assistant text response. The planner owns
    history; the client is stateless.
    """

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class ScenePlannerContext:
    page: PageSnapshot
    memory: PromptMemory | None = None
    fallback_url: str | None = None
    chat_summary: str | None = None
    show_goal: str = "Make the browser feel like a live operator while staying safe and truthful."
    recently_visited_urls: tuple[str, ...] = ()
    page_screenshot: bytes | None = None  # JPEG/PNG bytes for vision-enabled planning
    screenshot_mime: str = "image/jpeg"


@dataclass(frozen=True)
class ScenePlannerResult:
    request: BrowserSceneRequest
    plan: SegmentPlan
    raw_response: str
    used_fallback: bool = False
    fallback_reason: str | None = None


class LLMScenePlanner:
    """Holds the conversation across scenes.

    Each call to `plan_next_scene` appends one `(user, assistant)` pair
    to the history. Subsequent calls send the FULL history so the model
    can reference its own prior outputs verbatim.
    """

    def __init__(self, *, client: SceneTextClient, director: BrowserDirector | None = None):
        self._client = client
        self._director = director or BrowserDirector()
        self._history: list[dict[str, Any]] = []

    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
        user_content = build_user_turn_content(context)
        user_message: dict[str, Any] = {"role": "user", "content": user_content}
        outgoing_messages = [*self._history, user_message]
        raw = await self._client.complete(system=STABLE_SYSTEM_PROMPT, messages=outgoing_messages)
        request = parse_scene_request(raw, page=context.page, fallback_url=context.fallback_url)
        try:
            plan = self._director.build_scene(request)
        except BrowserSceneError as e:
            raise ScenePlannerError(f"director rejected authored scene: {e}") from e
        # Append to history only AFTER parse + director both succeed.
        # On any error, history stays untouched so a retry sees the same
        # context as the failed attempt did.
        self._history.append(user_message)
        self._history.append({"role": "assistant", "content": raw})
        return ScenePlannerResult(request=request, plan=plan, raw_response=raw)

    async def aclose(self) -> None:
        await self._client.aclose()


class FailoverScenePlanner:
    """Routes to a primary planner; falls back to a secondary on errors.

    History stays on the primary. If the primary throws, we run the
    fallback on the same context but never let the fallback pollute
    the primary's history (the fallback is generally a deterministic
    stub).
    """

    def __init__(self, *, primary: LLMScenePlanner, fallback: LLMScenePlanner):
        self._primary = primary
        self._fallback = fallback

    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
        try:
            return await self._primary.plan_next_scene(context)
        except ScenePlannerError as e:
            result = await self._fallback.plan_next_scene(context)
            return ScenePlannerResult(
                request=result.request,
                plan=result.plan,
                raw_response=result.raw_response,
                used_fallback=True,
                fallback_reason=str(e),
            )

    async def aclose(self) -> None:
        await asyncio.gather(self._primary.aclose(), self._fallback.aclose())


@dataclass
class AnthropicSceneClient:
    """Anthropic Claude client using the official SDK.

    Adds `cache_control: ephemeral` on the system prompt so subsequent
    calls within the 5-minute cache window read the system at ~10% cost.

    Cost shape after the first call (Sonnet 4.6, conversation warm):
    - System: cache_read (~0.1x)
    - History (prior turns): cache_read (~0.1x)
    - New user turn + screenshot: full price
    - Assistant response: full price
    """

    api_key: str
    model: str
    base_url: str = "https://api.anthropic.com"
    max_tokens: int = 900
    timeout_sec: float = 30.0
    max_retries: int = 2

    @classmethod
    def from_env(cls) -> "AnthropicSceneClient":
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ScenePlannerError("ANTHROPIC_API_KEY is required for AnthropicSceneClient")
        return cls(
            api_key=api_key,
            model=os.environ.get("SHOWRUNNER_LLM_MODEL", "claude-sonnet-4-6"),
            base_url=os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
            max_tokens=int(os.environ.get("SHOWRUNNER_LLM_MAX_TOKENS", "900")),
            timeout_sec=float(os.environ.get("SHOWRUNNER_LLM_TIMEOUT_SEC", "30")),
            max_retries=int(os.environ.get("SHOWRUNNER_LLM_MAX_RETRIES", "2")),
        )

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        try:
            import anthropic
        except Exception as e:  # pragma: no cover - import-time
            raise ScenePlannerError(
                f"anthropic SDK not installed; add 'anthropic' to deps and reinstall: {e}"
            ) from e

        client = anthropic.AsyncAnthropic(
            api_key=self.api_key,
            base_url=self.base_url.rstrip("/"),
            max_retries=self.max_retries,
            timeout=self.timeout_sec,
        )
        try:
            try:
                response = await client.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    temperature=0.2,
                    system=[
                        {
                            "type": "text",
                            "text": system,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    messages=messages,
                )
            except anthropic.APIStatusError as e:
                raise ScenePlannerError(
                    f"Anthropic scene request failed with HTTP {e.status_code}: {e.message[:300]}"
                ) from e
            except anthropic.APIConnectionError as e:
                raise ScenePlannerError(f"Anthropic scene request failed: {type(e).__name__}: {e}") from e
        finally:
            await client.close()

        text_parts: list[str] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
        text = "".join(text_parts).strip()
        if not text:
            raise ScenePlannerError("Anthropic response contained no text")
        return text

    async def aclose(self) -> None:
        return None


def build_user_turn_content(context: ScenePlannerContext) -> list[dict[str, Any]]:
    """Build the per-turn user message content blocks.

    Volatile content goes here — the things that change every scene.
    The stable parts (rules, schema, exploration mandate) live in the
    system prompt so the prefix cache stays warm.

    Always returns a list of content blocks, even for text-only turns,
    so the Anthropic API receives a consistent shape and the prompt
    cache prefix-match works reliably.
    """
    memory_rendered = context.memory.render() if context.memory is not None else "No memory snapshot provided."
    text = _render_user_turn_text(context, memory_rendered)
    blocks: list[dict[str, Any]] = []
    if context.page_screenshot:
        encoded = base64.b64encode(context.page_screenshot).decode("ascii")
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": context.screenshot_mime,
                    "data": encoded,
                },
            }
        )
    blocks.append({"type": "text", "text": text})
    return blocks


def _render_user_turn_text(context: ScenePlannerContext, memory_rendered: str) -> str:
    """The text portion of the per-turn user message."""
    payload = {
        "show_goal": context.show_goal,
        "current_page": {
            "url": context.page.url,
            "title": context.page.title,
            "visible_text": context.page.visible_text,
            "visible_buttons": list(context.page.visible_buttons),
        },
        "current_viewport": {
            "visible_text": context.page.viewport_text,
            "visible_elements": list(context.page.viewport_elements),
            "instruction": (
                "Treat this as the highest-confidence text currently on screen. "
                "If you scroll, highlight only text that should be visible after that scroll."
            ),
        },
        "recently_visited_urls": list(context.recently_visited_urls),
        "fallback_url": context.fallback_url,
        "chat_summary": context.chat_summary or "No chat signal.",
        "memory": memory_rendered,
    }
    header = (
        "Plan the next scene now. Use the system instructions for the rules and output schema. "
        "Return ONE JSON object only. Here is the current state of the show:\n"
    )
    return header + json.dumps(payload, ensure_ascii=False, indent=2)


def parse_scene_request(raw: str, *, page: PageSnapshot, fallback_url: str | None = None) -> BrowserSceneRequest:
    data = _loads_object(raw)
    url = _string(data, "url", default=page.url)
    topic = _string(data, "topic")
    highlight = _optional_string(data, "highlight")
    desired_click = _optional_string(data, "desired_click")
    desired_type_target = _optional_string(data, "desired_type_target")
    desired_type_value = _optional_string(data, "desired_type_value")
    parsed_fallback = _optional_string(data, "fallback_url") or fallback_url
    if parsed_fallback is not None and url == parsed_fallback and detect_blockers(page):
        url = page.url
    source_label = _string(data, "source_label", default="llm_scene")

    if bool(desired_type_target) != bool(desired_type_value):
        raise ScenePlannerError("desired_type_target and desired_type_value must be provided together")

    intents = _parse_curiosity_intents(data.get("curiosity_intents"))
    shots = _parse_authored_shots(data.get("authored_shots"))

    return BrowserSceneRequest(
        url=url,
        topic=topic,
        highlight=highlight,
        fallback_url=parsed_fallback,
        source_label=source_label,
        snapshot=page,
        desired_click=desired_click,
        desired_type_target=desired_type_target,
        desired_type_value=desired_type_value,
        curiosity_intents=intents,
        authored_shots=shots,
    )


def _parse_curiosity_intents(raw: Any) -> tuple[CuriosityIntent, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScenePlannerError("scene response field 'curiosity_intents' must be a list when present")
    out: list[CuriosityIntent] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ScenePlannerError(f"curiosity_intents[{idx}] must be an object")
        kind_raw = item.get("kind")
        if not isinstance(kind_raw, str) or kind_raw.strip() not in _CURIOSITY_KINDS:
            raise ScenePlannerError(
                f"curiosity_intents[{idx}].kind must be one of {_CURIOSITY_KINDS}, got {kind_raw!r}"
            )
        kind = kind_raw.strip()
        out.append(
            CuriosityIntent(
                kind=kind,
                url=_optional_curiosity_string(item, "url"),
                tab_target=_optional_curiosity_string(item, "tab_target"),
                label=_optional_curiosity_string(item, "label"),
            )
        )
    return tuple(out)


def _parse_authored_shots(raw: Any) -> tuple[AuthoredShot, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScenePlannerError("scene response field 'authored_shots' must be a list when present")
    out: list[AuthoredShot] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ScenePlannerError(f"authored_shots[{idx}] must be an object")
        narration = item.get("narration")
        if not isinstance(narration, str) or not narration.strip():
            raise ScenePlannerError(f"authored_shots[{idx}].narration must be a non-empty string")
        cue_raw = item.get("cue")
        if not isinstance(cue_raw, dict):
            raise ScenePlannerError(f"authored_shots[{idx}].cue must be an object")
        try:
            cue = parse_payload(json.dumps(cue_raw))
        except CuePayloadError as e:
            raise ScenePlannerError(f"authored_shots[{idx}].cue is invalid: {e}") from e
        anchor_raw = item.get("anchor")
        anchor = anchor_raw.strip() if isinstance(anchor_raw, str) and anchor_raw.strip() else None
        occurrence_raw = item.get("occurrence", 1)
        if isinstance(occurrence_raw, bool) or not isinstance(occurrence_raw, int) or occurrence_raw < 1:
            raise ScenePlannerError(f"authored_shots[{idx}].occurrence must be a positive integer")
        out.append(AuthoredShot(narration=narration.strip(), cue=cue, anchor=anchor, occurrence=occurrence_raw))
    return tuple(out)


def _optional_curiosity_string(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ScenePlannerError(f"curiosity_intents field '{key}' must be a string when present")
    value = value.strip()
    return value or None


def _loads_object(raw: str) -> dict[str, Any]:
    stripped = raw.strip()
    if stripped.startswith("```"):
        # Tolerant trim: strip fenced code blocks if the model accidentally wraps JSON.
        stripped = stripped.strip("`").strip()
        if stripped.startswith("json"):
            stripped = stripped[4:].strip()
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as e:
        raise ScenePlannerError(f"scene response must be valid JSON: {e.msg}") from e
    if not isinstance(data, dict):
        raise ScenePlannerError("scene response must be a JSON object")
    return data


def _string(data: Mapping[str, Any], key: str, *, default: str | None = None) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ScenePlannerError(f"scene response requires non-empty string field '{key}'")
    return value.strip()


def _optional_string(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ScenePlannerError(f"scene response field '{key}' must be a string when present")
    value = value.strip()
    return value or None
