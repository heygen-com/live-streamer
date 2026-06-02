"""Pre-bake a host-voice acknowledgment for a chat-submitted repo URL.

Why pre-bake at ingest time (not at scene-fire time):
The showrunner reads the queue between scenes; if it had to wait for
an Anthropic call there, every chat ack would block the next scene's
push by 1-3 seconds. Pre-baking at ingest means the showrunner reads
ack_text and ack_source directly from SQLite and pushes immediately.
The cost is one Anthropic call per accepted submission — at Haiku
rates that's ~$0.0005 per ack, trivial.

Two fallback layers behind the LLM:
  - LLM call fails / times out (>3s)   → 'template' ack from bank
  - URL pre-validation finds dead repo → 'template_bad_url' ack

The viewer always hears something — never silence — so the show stays
responsive even if Anthropic is down or the chat URL is busted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass
from typing import Callable

import httpx


logger = logging.getLogger(__name__)


# System prompt extracted from HOST_CHARACTER.md. Keep this short —
# it's sent on every ack call. Tokens here cost real money at
# Twitch-raid scale.
_ACK_SYSTEM_PROMPT = """You are the host of Repo Roast Court, a live software-critique show. You're a sharp dev-tools streamer with senior-engineer taste — funny, impatient with product theater, useful when the roast lands.

Your job RIGHT NOW: a viewer in Twitch chat just dropped a GitHub repo link. Write a 1-2 sentence acknowledgment that you're about to look at it. The browser is about to navigate to that repo as you finish speaking — your ack ends and the page loads.

Voice rules:
- Short sentences. Late-night desk energy. 14-22 spoken words total.
- Acknowledge the viewer by their Twitch handle (provided).
- Set tone for the upcoming roast — curious, skeptical, mock-judicial. Not enthusiastic; not "great!"
- No "as an AI", no sci-fi, no random catchphrases.
- Do not invent details about the repo. You haven't seen it yet.
- Reference the repo by owner/name (provided), not by guessing what it does.

Return ONLY the ack text. No quotes, no JSON, no preamble."""


_FEWSHOT_EXAMPLES = [
    {
        "user": "@octocat just dropped microsoft/playwright. Twitch user: octocat. Repo: microsoft/playwright.",
        "assistant": "Alright, octocat is bringing us microsoft/playwright. Big name, big claim — let's see if the page earns the reputation.",
    },
    {
        "user": "@dev42 just dropped foo/awesome-llm-tool. Twitch user: dev42. Repo: foo/awesome-llm-tool.",
        "assistant": "dev42 wants me to look at foo/awesome-llm-tool. The word 'awesome' in a repo name is doing a lot of work — let's see the receipts.",
    },
    {
        "user": "@vibesonly just dropped anthropics/anthropic-sdk-python. Twitch user: vibesonly. Repo: anthropics/anthropic-sdk-python.",
        "assistant": "vibesonly hands me anthropics/anthropic-sdk-python. An official SDK — high stakes, no excuses for a bad install path.",
    },
    {
        "user": "@throwaway123 just dropped someguy/my-side-project. Twitch user: throwaway123. Repo: someguy/my-side-project.",
        "assistant": "throwaway123 dropped someguy/my-side-project in chat. Side projects either earn the title or wear it like a costume. Let's find out.",
    },
]


# Templates fired when the LLM call fails or times out. Selected
# round-robin (well, randomly without replacement until exhausted).
# Each template uses {user} and {repo} placeholders that we substitute
# at fire time. Lines stay neutral-positive — they have to work for
# any repo we haven't seen yet.
_TEMPLATE_ACKS: tuple[str, ...] = (
    "Alright, {user} dropped {repo} in chat. Let's see what it claims.",
    "{user} wants me to look at {repo}. Camera's heading over.",
    "Pulling up {repo} for {user}. The page either earns it or it doesn't.",
    "{user} brings us {repo}. Let's see the receipts.",
    "OK {user}, {repo}, here we go. About to find out what's real on this one.",
    "{user} dropped {repo}. Browser is loading — we'll see what shows up.",
    "Heading to {repo}, courtesy of {user}. Page has to do the work now.",
    "{user} suggests {repo}. Let me see if the README is wearing a blazer.",
    "{user} just sent {repo}. Quick look — let's see if it's software or theater.",
    "Alright, {repo}, {user}'s pick. Let's see if it has anything to say.",
    "{user} dropped {repo} in chat. New exhibit; let's roll the camera.",
    "On to {repo}, from {user}. Time to find out what we're actually looking at.",
)


_BAD_URL_TEMPLATES: tuple[str, ...] = (
    "Hey {user}, that {repo} link doesn't load — repo's gone or private. Try again with a public one.",
    "{user}, your link came up empty. {repo} is either deleted or private. Drop another one.",
    "Bad link from {user} — {repo} doesn't respond. We'll move on; resubmit a public repo.",
    "{user}, can't open {repo} — looks dead or private. Try a different one.",
)


# Template fallback for an ALREADY-roasted re-drop (used when the LLM call is
# off/fails but the verdict lookup found a prior score). Recalls the score but
# makes clear we're re-reviewing (chat drops re-roast by default).
# {user}/{repo}/{score}.
_ROASTED_TEMPLATE_ACKS: tuple[str, ...] = (
    "{user}, we ran {repo} before — it got a {score}. You asked, so we're running it back.",
    "Seen it, {user} — {repo} landed a {score} last time. Let's give it another look.",
    "{user}, {repo}'s been on the board ({score}) — but you asked, so round two.",
)

# Appended to the system prompt when the repo was already roasted, so the LLM
# recalls the verdict AND makes clear it's re-reviewing (the viewer asked again).
_ROASTED_ADDENDUM = (
    "\n\nNOTE — you have roasted this repo before; it scored {score}{verdict}. "
    "The viewer just dropped it AGAIN and wants another look. Briefly recall the "
    "prior take, then make clear you're RUNNING IT BACK — a fresh review, because "
    "they asked. Do NOT refuse or say 'it stands'; you ARE about to review it again."
)


@dataclass(frozen=True)
class AckResult:
    text: str
    source: str  # 'llm' | 'template' | 'template_roasted' | 'template_bad_url'


@dataclass(frozen=True)
class AckWriterConfig:
    # 3s cap on Anthropic. Past this we fall back to template — the
    # show's audio buffer drains in ~50s, so a 3s timeout per ack
    # call is safe even under raid conditions.
    llm_timeout_sec: float = 3.0
    # Default Haiku — fast + cheap. Override via env.
    model: str = "claude-haiku-4-5-20251001"
    # Cap output so the LLM can't generate a 5-paragraph essay.
    max_tokens: int = 120
    # Skip URL pre-check if disabled (useful in tests).
    enable_url_precheck: bool = True
    # HEAD request timeout for the URL precheck. GitHub answers fast;
    # if a HEAD takes longer than this the repo's probably down anyway.
    precheck_timeout_sec: float = 2.0
    # template_only: skip the Anthropic call entirely for good URLs and
    # use a template ack. The ingester sets this True because the
    # SHOWRUNNER regenerates a context-aware ack at fire time (it has
    # the recent-spoken context the ingester lacks). The ingester's ack
    # is then purely a fallback — a template is cheaper and just as good
    # for that role. The bad-URL precheck + apology path runs regardless.
    template_only: bool = False


class AckWriter:
    """Async ack generator with LLM + template fallback."""

    def __init__(
        self,
        *,
        config: AckWriterConfig | None = None,
        api_key: str | None = None,
        anthropic_client=None,  # injectable for tests
        http_client: httpx.AsyncClient | None = None,
        cost_cap=None,  # optional CostCap — shares budget with showrunner
        verdict_lookup: "Callable[[str], tuple[int, str] | None] | None" = None,
    ):
        self._cfg = config or AckWriterConfig()
        self._api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self._anthropic = anthropic_client
        self._http = http_client
        self._owns_http = False
        self._rng = random.Random()
        # Optional already-roasted lookup: slug -> (score, verdict_line) | None.
        # Lets the IRC text reply recall a prior verdict ("already roasted that —
        # it got a 37") instead of a generic "here we go" for a re-drop. Reads
        # the showrunner's verdicts.sqlite read-only (wired in __main__).
        self._verdict_lookup = verdict_lookup
        # CostCap shares budget across processes via its JSON state file
        # (default ~/.heygen-stream/cost_cap.json). When the showrunner
        # exhausts the daily cap, chat_ingester's Haiku calls also block,
        # falling back to template acks — viewer still hears something.
        self._cost_cap = cost_cap

    async def __aenter__(self) -> "AckWriter":
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._cfg.precheck_timeout_sec)
            self._owns_http = True
        return self

    async def __aexit__(self, *exc) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def make_ack(
        self,
        *,
        twitch_user: str,
        github_url: str,
        github_repo: str,
    ) -> AckResult:
        """Generate an ack. Never raises — falls through to templates."""
        # Step 1: URL precheck (skippable for tests).
        if self._cfg.enable_url_precheck:
            url_ok = await self._url_appears_live(github_url)
            if not url_ok:
                template = self._rng.choice(_BAD_URL_TEMPLATES)
                return AckResult(
                    text=template.format(user=twitch_user, repo=github_repo),
                    source="template_bad_url",
                )
        # Step 1.5: already-roasted recall. Look up a prior verdict for this slug
        # (read-only verdicts.sqlite) so the reply can say "already roasted that
        # — it got X" instead of "here we go" for a re-drop. Best-effort.
        prior = None
        if self._verdict_lookup is not None:
            try:
                prior = self._verdict_lookup(github_repo)
            except Exception as e:  # noqa: BLE001 - lookup must never crash the ack
                logger.warning(
                    "ack_writer.verdict_lookup_failed repo=%s error=%s",
                    github_repo, str(e)[:120],
                )
                prior = None
        # Step 2: LLM call with timeout — UNLESS template_only is set. Threads the
        # prior verdict so the model recalls it for a re-drop.
        if not self._cfg.template_only:
            try:
                text = await asyncio.wait_for(
                    self._call_llm(twitch_user=twitch_user, github_repo=github_repo, prior=prior),
                    timeout=self._cfg.llm_timeout_sec,
                )
                if text:
                    return AckResult(text=text, source="llm")
            except asyncio.TimeoutError:
                logger.warning(
                    "ack_writer.llm_timeout user=%s repo=%s",
                    twitch_user, github_repo,
                )
            except Exception as e:  # noqa: BLE001 - never crash on Anthropic failure
                logger.warning(
                    "ack_writer.llm_failed user=%s repo=%s error=%s",
                    twitch_user, github_repo, str(e)[:160],
                )
        # Step 3: template fallback — roasted-aware (recalls the score) when we
        # have a prior verdict, otherwise the neutral fresh-look bank.
        if prior is not None:
            template = self._rng.choice(_ROASTED_TEMPLATE_ACKS)
            return AckResult(
                text=template.format(user=twitch_user, repo=github_repo, score=prior[0]),
                source="template_roasted",
            )
        template = self._rng.choice(_TEMPLATE_ACKS)
        return AckResult(
            text=template.format(user=twitch_user, repo=github_repo),
            source="template",
        )

    async def _url_appears_live(self, url: str) -> bool:
        """HEAD the repo URL. Public repos return 200; private/missing
        return 404 (GitHub doesn't distinguish private from missing for
        unauthenticated callers, which is fine — we don't care which)."""
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._cfg.precheck_timeout_sec)
            self._owns_http = True
        try:
            resp = await self._http.head(
                url,
                follow_redirects=True,
                timeout=self._cfg.precheck_timeout_sec,
            )
            # 200, 301, 302 are all "exists". 404 or other 4xx = dead.
            # 5xx is GitHub being weird — give the URL the benefit of
            # the doubt; the browser will see whatever GitHub serves.
            return resp.status_code < 400 or resp.status_code >= 500
        except (httpx.TimeoutException, httpx.RequestError) as e:
            logger.debug("ack_writer.precheck_error url=%s error=%s", url, str(e)[:120])
            # Network blip → can't tell if alive; assume alive and let
            # the browser sort it out. Better than false-positive
            # "your link is broken" on a transient network failure.
            return True

    async def _call_llm(
        self, *, twitch_user: str, github_repo: str,
        prior: "tuple[int, str] | None" = None,
    ) -> str:
        """Hit Anthropic. Returns the ack text, or empty string on
        unusable output. When `prior` (score, verdict_line) is given, the repo
        was already roasted — recall the verdict instead of a fresh-look ack."""
        # CostCap gate (shared with showrunner via JSON state file).
        # When the daily budget is exhausted, return "" so the caller
        # falls through to the template ack. The viewer still hears
        # something — the budget JUST means no more Haiku spend today.
        if self._cost_cap is not None:
            try:
                if self._cost_cap.should_block():
                    logger.info(
                        "ack_writer.llm_skipped reason=cost_cap_blocked user=%s repo=%s",
                        twitch_user, github_repo,
                    )
                    return ""
            except Exception as e:  # noqa: BLE001 - gate must never crash ack path
                logger.warning("ack_writer.cost_cap_check_failed err=%s", str(e)[:120])

        if self._anthropic is None:
            from anthropic import AsyncAnthropic
            self._anthropic = AsyncAnthropic(api_key=self._api_key)

        if prior is not None:
            # Already-roasted: recall the verdict. Skip the fresh-look few-shot
            # (it would bias toward "about to look at it") — the system addendum
            # + the explicit ask carry the roasted framing.
            score, verdict_line = prior
            vl = f' — "{verdict_line.strip()}"' if (verdict_line or "").strip() else ""
            system = _ACK_SYSTEM_PROMPT + _ROASTED_ADDENDUM.format(score=score, verdict=vl)
            messages = [{
                "role": "user",
                "content": (
                    f"@{twitch_user} just dropped {github_repo} AGAIN. You already "
                    f"roasted it — it scored {score}. Twitch user: {twitch_user}. "
                    f"Repo: {github_repo}."
                ),
            }]
        else:
            # Fresh: the few-shot prefix as alternating user/assistant messages.
            system = _ACK_SYSTEM_PROMPT
            messages = []
            for example in _FEWSHOT_EXAMPLES:
                messages.append({"role": "user", "content": example["user"]})
                messages.append({"role": "assistant", "content": example["assistant"]})
            messages.append({
                "role": "user",
                "content": (
                    f"@{twitch_user} just dropped {github_repo}. "
                    f"Twitch user: {twitch_user}. Repo: {github_repo}."
                ),
            })
        response = await self._anthropic.messages.create(
            model=os.environ.get("ACK_LLM_MODEL", self._cfg.model),
            max_tokens=self._cfg.max_tokens,
            system=system,
            messages=messages,
        )
        # CostCap accounting (after a successful response — never on
        # failure). Best-effort: failure to record bumps the next call's
        # decision toward "allow", which is the right side to err on.
        if self._cost_cap is not None:
            try:
                usage = getattr(response, "usage", None)
                if usage is not None:
                    self._cost_cap.record_usage(
                        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                    )
            except Exception as e:  # noqa: BLE001 - accounting must never crash
                logger.warning("ack_writer.cost_cap_record_failed err=%s", str(e)[:120])
        # Extract text from response content blocks.
        text = ""
        for block in response.content:
            block_type = getattr(block, "type", None)
            if block_type == "text":
                text += getattr(block, "text", "") or ""
        cleaned = text.strip().strip('"')
        # Guard: if Anthropic returned an empty string or only
        # whitespace, treat as failure so we hit the template fallback.
        if not cleaned or len(cleaned) < 10:
            logger.warning(
                "ack_writer.llm_empty_response user=%s repo=%s raw=%r",
                twitch_user, github_repo, text[:80],
            )
            return ""
        # Cap at a reasonable length (the prompt asks for 14-22 words
        # ≈ 100-150 chars; cap at 220 chars to handle paragraphs the
        # LLM might emit despite instructions).
        if len(cleaned) > 220:
            cleaned = cleaned[:220].rsplit(" ", 1)[0] + "."
        return cleaned
