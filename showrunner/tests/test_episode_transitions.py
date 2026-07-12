"""Plan §7+§8 Task 8: author_transition dispatches to one of 4 prompt
builders by TransitionKind. Each returns 1-2 Scenes with page-changing
cue_intents. On any author/parse failure → template fallback."""

import json

import pytest

from showrunner.episode_transitions import (
    TransitionContext,
    TransitionKind,
    author_transition,
)
from showrunner.show_ledger import EpisodeSummary
from showrunner.trending_map import TrendingEntry, TrendingMap


class _StubClient:
    """Minimal SceneTextClient double — only `complete` is used by transitions."""

    def __init__(self, response: str):
        self._response = response
        self.calls: list[dict] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response


def _direct_ack_ctx() -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.DIRECT_ACK,
        submitter=None,
        target_repo_slug="astral-sh/ruff",
        target_repo_url="https://github.com/astral-sh/ruff",
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=None,
        memory="",
    )


def _google_ack_ctx() -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.GOOGLE_ACK,
        submitter="alex",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=None,
        memory="",
    )


def _callback_ctx(submitters=("ari",)) -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter=submitters[0],
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=EpisodeSummary(
            repo="vercel/next.js", score=28, verdict_line="Investor theater. 28 out of 100.",
            beats=("claim", "install", "verdict"), submitter="ari",
        ),
        collapsed_submitters=tuple(submitters),
        trending_map=None,
        memory="",
    )


def _trending_browse_ctx() -> TransitionContext:
    entries = (
        TrendingEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="kuzu-db / kuzu", description="Graph DB",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),
        TrendingEntry(
            repo_slug="astral-sh/ruff", repo_url="https://github.com/astral-sh/ruff",
            headline_text="astral-sh / ruff", description="Fast Python linter",
            selector='css=a[href$="/astral-sh/ruff"]', rank=2, language="Rust",
        ),
    )
    return TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None,
        target_repo_slug=None,
        target_repo_url=None,
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=TrendingMap(entries=entries, period="today"),
        memory="",
    )


def test_callback_template_recalls_prior_verdict_via_line_no_double_score() -> None:
    """2026-06-01 TTS fix: a single-repo CALLBACK recalls the prior verdict via
    the verdict LINE (which speaks the number naturally) — it must NOT prefix the
    raw "{repo}: {digit}" label, which double-pronounced the score
    ("Streamrank: 32. Thirty-two…")."""
    from showrunner.episode_transitions import _template_scene
    ctx = TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter="kit",
        target_repo_slug=None, target_repo_url=None,
        prior_summary=EpisodeSummary(
            repo="codecrafters-io/build-your-own-x", score=52,
            verdict_line="Fifty-two — the list earned it; the maintenance did not.",
        ),
        collapsed_submitters=("kit",),
        trending_map=None, memory="",
    )
    scene = _template_scene(ctx)
    text = scene.narration
    assert "build your own x" in text.lower()   # humanized, no slash
    assert "/" not in text                        # never the slug form
    assert "Fifty-two" in text                    # the number comes from the LINE
    assert "x: 52" not in text.lower()            # NO raw "{repo}: {digit}" label
    assert "Score stands" in text


def test_callback_template_multi_repo_recalls_each_no_collapse() -> None:
    """2026-06-01: re-dropping several already-roasted repos names EACH by repo +
    prior score (digits read fine via TTS), and dedupes the submitter handle —
    no more 'heyular, heyular' and no silent collapse to one."""
    from showrunner.episode_transitions import _template_scene
    ctx = TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter="heyular",
        target_repo_slug=None, target_repo_url=None,
        prior_summary=None,
        collapsed_submitters=("heyular", "heyular"),   # same viewer, two drops
        trending_map=None, memory="",
        collapsed_recall=(
            ("example-org/streamrank", 32, ""),
            ("heygen-com/hyperframes", 41, ""),
        ),
    )
    text = _template_scene(ctx).narration
    assert text.lower().count("heyular") == 1        # handle deduped
    assert "streamrank" in text.lower() and "hyperframes" in text.lower()  # BOTH named
    assert "32" in text and "41" in text             # each prior score
    assert ":" not in text                            # no on-screen-label syntax


@pytest.mark.asyncio
async def test_trending_browse_payload_includes_structured_prior_summary() -> None:
    """Issue 3 (2026-05-31): the browse transition must receive the STRUCTURED
    prior verdict so its first sentence can bridge from it, not infer it from
    memory prose. Assert the author payload (user message) carries prior_summary
    with repo/score/verdict_line."""
    ctx = _trending_browse_ctx()
    ctx = TransitionContext(
        kind=ctx.kind, submitter=ctx.submitter,
        target_repo_slug=ctx.target_repo_slug, target_repo_url=ctx.target_repo_url,
        prior_summary=EpisodeSummary(
            repo="codecrafters-io/build-your-own-x", score=54,
            verdict_line="Solid bones, skeleton README.",
        ),
        collapsed_submitters=ctx.collapsed_submitters,
        trending_map=ctx.trending_map, memory="",
    )
    client = _StubClient(json.dumps({"scenes": [
        {"beat": "browse", "narration": "Back to the board.", "cue_intents": []},
        {"beat": "pick", "narration": "kuzu it is.",
         "cue_intents": [{"kind": "item", "text": "kuzu-db / kuzu", "anchor": "kuzu"}]},
    ]}))
    await author_transition(client, ctx)

    user_msg = client.calls[0]["messages"][-1]["content"]
    payload = json.loads(user_msg)
    assert payload["prior_summary"]["repo"] == "codecrafters-io/build-your-own-x"
    assert payload["prior_summary"]["score"] == 54
    assert payload["prior_summary"]["verdict_line"] == "Solid bones, skeleton README."


@pytest.mark.asyncio
async def test_direct_ack_returns_one_scene() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "ack",
            "narration": "We're going to ruff. The receipts decide this one.",
            "cue_intents": [
                {"kind": "section", "text": "ruff", "anchor": "going to ruff"},
            ],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].cue_intents[0].kind == "section"
    # System prompt must mention the kind so the LLM picks the right voice.
    assert any("DIRECT_ACK" in c["system"] for c in client.calls)


@pytest.mark.asyncio
async def test_google_ack_returns_one_scene_naming_submitter() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "ack",
            "narration": "alex dropped vercel slash next dot js. Let the search engine do the navigating.",
            "cue_intents": [
                {"kind": "item", "text": "next.js", "anchor": "navigating"},
            ],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _google_ack_ctx())
    assert len(scenes) == 1
    assert "alex" in scenes[0].narration.lower()


@pytest.mark.asyncio
async def test_callback_scene_names_the_prior_submitter() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "callback",
            "narration": "ari, we already did this one. 28 out of 100. Moving on.",
            "cue_intents": [],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _callback_ctx())
    assert len(scenes) == 1
    assert "ari" in scenes[0].narration.lower()


@pytest.mark.asyncio
async def test_trending_browse_returns_two_scenes_browse_then_pick() -> None:
    raw = json.dumps({
        "scenes": [
            {"beat": "browse", "narration": "Chat is quiet. Let's see what's hot.",
             "cue_intents": [{"kind": "section", "text": "trending", "anchor": "what's hot"}]},
            {"beat": "pick", "narration": "kuzu-db / kuzu — graph DB. Worth a look.",
             "cue_intents": [{"kind": "item", "text": "kuzu-db / kuzu", "anchor": "worth a look"}]},
        ],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _trending_browse_ctx())
    assert len(scenes) == 2


@pytest.mark.asyncio
async def test_unparseable_response_falls_back_to_template() -> None:
    """If the LLM returns garbage, author_transition must return a templated
    scene rather than raising, so the page transition still fires."""
    client = _StubClient("not json at all { broken")
    scenes = await author_transition(client, _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_client_raises_falls_back_to_template() -> None:
    class _Boom:
        async def complete(self, **_kw):
            raise RuntimeError("API down")

    scenes = await author_transition(_Boom(), _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_trending_browse_logs_warning_on_banned_canned_opener(caplog) -> None:
    """Live in the 08:01 run: the LLM opened 6 of 9 trending transitions
    with 'GitHub trending today is basically a support group for...'.
    The prompt now bans these openers; the soft-warn here gives us
    observability — if the LLM ignores the prompt, this warning fires
    so a future audit can grep `episode.transition_banned_opener`."""
    raw = json.dumps({
        "scenes": [
            {"beat": "browse",
             "narration": "GitHub trending today is basically a support group for prompt files. Let's see what's hot.",
             "cue_intents": [{"kind": "section", "text": "trending", "anchor": "what's hot"}]},
            {"beat": "pick", "narration": "kuzu-db / kuzu — graph DB. Worth a look.",
             "cue_intents": [{"kind": "item", "text": "kuzu-db / kuzu", "anchor": "worth a look"}]},
        ],
    })
    client = _StubClient(raw)
    import logging
    with caplog.at_level(logging.WARNING):
        scenes = await author_transition(client, _trending_browse_ctx())
    # The scene still flows through — the gate is observational, not a reject.
    assert len(scenes) == 2
    # The warning fired so an operator audit can spot the regression.
    assert any("episode.transition_banned_opener" in r.message for r in caplog.records), (
        f"banned opener warning missing; got: {[r.message for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_trending_browse_accepts_fresh_opener_no_warning(caplog) -> None:
    """Counterpart to the test above: a varied opener doesn't trip the
    banned-phrases warning."""
    raw = json.dumps({
        "scenes": [
            {"beat": "browse",
             "narration": "Microsoft dropping a file-converter at rank eight — that's the only repo here with a corporate parent. The rest are shell scripts.",
             "cue_intents": [{"kind": "item", "text": "microsoft / markitdown", "anchor": "rank eight"}]},
            {"beat": "pick", "narration": "Picking markitdown. The promise: converts everything to Markdown. Receipts incoming.",
             "cue_intents": [{"kind": "item", "text": "microsoft / markitdown", "anchor": "Picking markitdown"}]},
        ],
    })
    client = _StubClient(raw)
    import logging
    with caplog.at_level(logging.WARNING):
        scenes = await author_transition(client, _trending_browse_ctx())
    assert len(scenes) == 2
    assert not any("transition_banned_opener" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_trending_browse_with_one_scene_falls_back_to_template() -> None:
    """The contract is 2 scenes for TRENDING_BROWSE — 1 scene is a parse
    failure and triggers template fallback."""
    raw = json.dumps({
        "scenes": [{"beat": "pick", "narration": "Just one scene.", "cue_intents": []}],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _trending_browse_ctx())
    # Template fallback is 1 scene; this confirms the parse rejected it.
    assert len(scenes) == 1
    assert "quiet" in scenes[0].narration.lower() or "hot" in scenes[0].narration.lower()


# ─── §7+§8 fix-up: parser robustness to markdown / fenced JSON ─────────


@pytest.mark.asyncio
async def test_parser_accepts_json_in_code_fence() -> None:
    """The LLM sometimes wraps JSON in ```json``` despite instructions —
    _loads_object strips fences. This locks in that behavior for the
    transition path (same helper as episode_author)."""
    raw = (
        "```json\n"
        + json.dumps({
            "scenes": [{
                "beat": "ack",
                "narration": "Fenced narration, still parseable.",
                "cue_intents": [],
            }],
        })
        + "\n```"
    )
    client = _StubClient(raw)
    scenes = await author_transition(client, _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].narration == "Fenced narration, still parseable."


@pytest.mark.asyncio
async def test_parser_falls_back_to_template_on_markdown_prose() -> None:
    """The actual 2026-05-28 production failure: LLM returned markdown
    headers + prose instead of JSON. Must fall back to template, never
    raise."""
    raw = (
        "**SCENE 1 — BROWSE (18-22s)**\n\n"
        "---\n\n"
        "github.com/trending. The daily confessional. Every repo up here "
        "convinced itself it was the one.\n\n"
        "**SCENE 2 — PICK (16-20s)**\n\n"
        "Rank one: MoneyPrinterTurbo. Already exhausted."
    )
    client = _StubClient(raw)
    scenes = await author_transition(client, _trending_browse_ctx())
    # Template fallback for TRENDING_BROWSE produces 1 scene (the canned
    # "Chat is quiet…" line). The contract: never raise; never return ().
    assert len(scenes) == 1
    assert scenes[0].narration.strip() != ""


def test_transition_system_prompt_demands_json_no_markdown() -> None:
    """Regression: the system prompt must contain explicit JSON-only
    output rules. Without this, the LLM defaults to markdown (verified
    live 2026-05-28: 4 parse_failed events in one run before the fix)."""
    from showrunner.episode_transitions import _TRANSITION_OUTPUT_FORMAT
    assert "JSON object" in _TRANSITION_OUTPUT_FORMAT
    assert "no markdown" in _TRANSITION_OUTPUT_FORMAT.lower()
    assert "no code fences" in _TRANSITION_OUTPUT_FORMAT.lower()
    # The prompt must mention the markdown anti-pattern that actually
    # bit us, so future readers know why this exists.
    assert "**SCENE" in _TRANSITION_OUTPUT_FORMAT


def test_trending_browse_prompt_centers_on_the_pick():
    """Issue 3 (2026-05-31): the browse scene must set up the CHOSEN repo, not
    hype a different one then pick another. Pin the centering instruction so it
    can't silently regress."""
    from showrunner.episode_transitions import _SYSTEM_HEADERS, TransitionKind
    prompt = _SYSTEM_HEADERS[TransitionKind.TRENDING_BROWSE]
    assert "CENTER ON THE PICK" in prompt
    assert "pick scene OPENS by naming the chosen repo" in prompt


def test_trending_browse_prompt_bridges_from_prior_verdict():
    """Finding 6 (2026-05-31): transitions were too abrupt after a verdict.
    The browse scene's first sentence must bridge from the previous repo/verdict
    back to trending before picking the next repo. Pin the rule."""
    from showrunner.episode_transitions import _SYSTEM_HEADERS, TransitionKind
    prompt = _SYSTEM_HEADERS[TransitionKind.TRENDING_BROWSE]
    assert "BRIDGE FROM THE LAST VERDICT" in prompt
    assert "FIRST sentence MUST bridge" in prompt
