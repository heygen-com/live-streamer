"""Glue: a repo URL -> grounded SegmentPlans, via the Episode v2 engine.

capture (1 navigation) -> author (1 LLM call) -> ground (0 calls). The loop
injects this as its `episode_producer`; it is the only place the three
engine modules are chained.

Two consumer shapes are exported:

- `produce_episode(...)`  — one-shot: awaits the full author response, then
  grounds and returns a `ProducedEpisode`. Simpler; used by tests and any
  caller that wants the full episode in one await.
- `produce_episode_stream(...)` — streaming: yields each `SegmentPlan` as
  the LLM emits its scene, then a final `Verdict`. Used by the streaming
  loop path to cut time-to-first-spoken-word from ~46s to ~12-15s. The
  pipeline still captures ONCE and authors ONCE — only the consumption
  shape differs.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .episode_author import Scene, Verdict, author_episode, author_episode_stream
from .episode_capture import capture_repo
from .episode_grounder import _ground_scene, _log_backward_jumps, _log_density, ground_episode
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


async def produce_episode_stream(
    url: str,
    *,
    hidden_executor,
    client,
    memory: str = "",
) -> AsyncIterator["SegmentPlan | Verdict"]:
    """Streaming counterpart to `produce_episode`.

    Captures once, then opens the author stream and grounds each scene as
    soon as the LLM emits it. Yields each successfully grounded `SegmentPlan`
    (the loop appends them to its scene deque so the pusher can serve scene 1
    while scenes 2..N are still in flight). The final `Verdict` is yielded
    last so the loop can record the EpisodeSummary + persist on the finale.

    Non-repo pages (Landmine #5) yield NOTHING — the caller treats that as
    "no episode produced" and falls back to reactive. The `client` must be a
    streaming-capable SceneTextClient (has `complete_stream`).

    Yields nothing when the stream produces no scenes (e.g., a parse failure
    early). The caller falls back to reactive in that case too.
    """
    bundle = await capture_repo(hidden_executor, url)
    if not bundle.is_repo:
        logger.info("episode.stream_skip_non_repo url=%s", url)
        return

    scenes_in = 0
    scenes_out = 0
    verdict_score: int | None = None
    async for item in author_episode_stream(client, bundle=bundle, memory=memory):
        if isinstance(item, Scene):
            scenes_in += 1
            # Ground this scene immediately so the loop can push it now.
            # Reuses the per-scene grounder helpers (_log_density /
            # _log_backward_jumps) so the streaming path emits the same
            # observability signals as the one-shot path.
            seg = _ground_scene(item, bundle)
            if seg is None:
                continue
            _log_density(item, seg)
            _log_backward_jumps(seg, bundle)
            scenes_out += 1
            yield seg
        elif isinstance(item, Verdict):
            verdict_score = item.score
            yield item

    logger.info(
        "episode.stream_produced url=%s scenes_in=%s scenes_out=%s verdict=%s",
        url, scenes_in, scenes_out, verdict_score,
    )
