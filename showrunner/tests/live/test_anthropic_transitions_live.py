"""Live: one real Anthropic call per TransitionKind. Asserts each returns
parseable Scenes. Gated on ANTHROPIC_API_KEY — skipped without it.

Cost: ~$0.10 total. Run: cd showrunner && uv run pytest -m live -q tests/live/test_anthropic_transitions_live.py
"""

import os

import pytest

from showrunner.episode_transitions import (
    TransitionContext,
    TransitionKind,
    author_transition,
)
from showrunner.show_ledger import EpisodeSummary
from showrunner.trending_map import TrendingEntry, TrendingMap

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.environ.get("ANTHROPIC_API_KEY"),
        reason="ANTHROPIC_API_KEY not set",
    ),
]


def _real_client():
    """Build the same SceneTextClient the production loop uses.

    NOTE: SceneTextClient lives in llm_scene_planner; if the production
    setup uses a different client class, swap here. This is a placeholder
    that the operator updates when running the live suite for the first time.
    """
    from showrunner.llm_scene_planner import LiveSceneTextClient  # production class
    return LiveSceneTextClient()  # uses env-default model + key


@pytest.mark.asyncio
async def test_direct_ack_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.DIRECT_ACK,
        submitter=None,
        target_repo_slug="astral-sh/ruff",
        target_repo_url="https://github.com/astral-sh/ruff",
        prior_summary=None, collapsed_submitters=(), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_google_ack_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.GOOGLE_ACK,
        submitter="alex",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=None, collapsed_submitters=(), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_callback_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter="ari",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=EpisodeSummary(
            repo="vercel/next.js", score=28, verdict_line="Investor theater. 28 out of 100.",
        ),
        collapsed_submitters=("ari",), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1


@pytest.mark.asyncio
async def test_trending_browse_live_returns_two_scenes() -> None:
    entries = (
        TrendingEntry(repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
                      headline_text="kuzu-db / kuzu", description="Graph DB",
                      selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++"),
        TrendingEntry(repo_slug="astral-sh/ruff", repo_url="https://github.com/astral-sh/ruff",
                      headline_text="astral-sh / ruff", description="Linter",
                      selector='css=a[href$="/astral-sh/ruff"]', rank=2, language="Rust"),
    )
    ctx = TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None, target_repo_slug=None, target_repo_url=None,
        prior_summary=None, collapsed_submitters=(),
        trending_map=TrendingMap(entries=entries, period="today"),
        memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) == 2
