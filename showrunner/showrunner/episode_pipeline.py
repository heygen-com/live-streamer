"""Glue: a repo URL -> grounded SegmentPlans, via the Episode v2 engine.

capture (1 navigation) -> author (1 LLM call) -> ground (0 calls). The loop
injects this as its `episode_producer`; it is the only place the three
engine modules are chained.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .episode_author import Verdict, author_episode
from .episode_capture import capture_repo
from .episode_grounder import ground_episode
from .segment_plan import SegmentPlan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProducedEpisode:
    segments: list[SegmentPlan]
    verdict: Verdict
    repo_url: str


async def produce_episode(
    url: str,
    *,
    hidden_executor,
    client,
    memory: str = "",
) -> ProducedEpisode | None:
    """One repo URL -> a fully grounded episode. ~1 LLM call.

    Returns None for a non-repo page (Landmine #5) so the caller falls back
    to reactive WITHOUT burning an author call. Raises whatever
    capture/author/ground raise; the caller (`_compile_next_episode`)
    catches and falls back to reactive.
    """
    bundle = await capture_repo(hidden_executor, url)
    if not bundle.is_repo:
        # Landmine #5: github.com/trending (and other non-repo pages) have no
        # README/anchors — authoring them wastes an LLM call and yields no
        # groundable cues. Skip before the author call; None -> reactive.
        logger.info("episode.skip_non_repo url=%s", url)
        return None
    plan = await author_episode(client, bundle=bundle, memory=memory)
    segments = ground_episode(plan, bundle)
    logger.info(
        "episode.produced url=%s scenes=%s verdict=%s",
        url, len(segments), plan.verdict.score,
    )
    return ProducedEpisode(segments=segments, verdict=plan.verdict, repo_url=url)
