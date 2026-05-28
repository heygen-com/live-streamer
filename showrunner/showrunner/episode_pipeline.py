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
from .episode_capture import capture_repo, capture_trending
from .episode_grounder import _ground_scene, _log_backward_jumps, _log_density, ground_episode
from .episode_transitions import TransitionContext, TransitionKind, author_transition
from .segment_plan import SegmentPlan
from .trending_map import TrendingEntry, TrendingMap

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
    # Same hard cap as the streaming path — episodes >2 min get truncated.
    # The verdict-titled segment is the avatar's spoken verdict line and
    # must survive the cap: drop non-verdict segments from the middle and
    # keep the verdict at the end.
    if len(segments) > EPISODE_MAX_ROAST_SCENES:
        original_len = len(segments)
        verdict_seg = next(
            (s for s in segments if (s.title or "").lower() == "verdict"),
            None,
        )
        if verdict_seg is not None:
            non_verdict = [s for s in segments if s is not verdict_seg]
            kept = non_verdict[: EPISODE_MAX_ROAST_SCENES - 1]
            segments = kept + [verdict_seg]
        else:
            segments = segments[:EPISODE_MAX_ROAST_SCENES]
        logger.warning(
            "episode.scenes_capped url=%s authored=%s kept=%s verdict_preserved=%s",
            url, original_len, len(segments), verdict_seg is not None,
        )
    logger.info(
        "episode.produced url=%s scenes=%s verdict=%s",
        url, len(segments), plan.verdict.score,
    )
    return ProducedEpisode(segments=segments, verdict=plan.verdict, repo_url=url)


# Operator hard cap 2026-05-28: an episode runs 50s-120s of audio. With
# each scene bounded 16-26s by the speech validator, 5 scenes × ~22s ≈
# 110s — the upper edge. Any scenes the LLM streams beyond this cap are
# dropped before reaching the deque. The verdict scene (beat="verdict")
# is one of these 5. The trailing Verdict OBJECT (carrying the spoken
# score line) is always passed through regardless.
EPISODE_MAX_ROAST_SCENES = 5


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

    Caps roast scenes at `EPISODE_MAX_ROAST_SCENES` so episodes don't
    exceed the operator's 2-minute hard ceiling. The cap drops only the
    scenes themselves; the verdict object (with the spoken score) is
    always yielded so the loop can record the EpisodeSummary.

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
    scenes_capped = 0
    verdict_score: int | None = None
    async for item in author_episode_stream(client, bundle=bundle, memory=memory):
        if isinstance(item, Scene):
            scenes_in += 1
            # The verdict-beat Scene IS the avatar's spoken verdict line —
            # never cap it. Capping a verdict-beat scene drops the spoken
            # score from the show even though the Verdict OBJECT below
            # still records it to the ledger. The audience hears the
            # episode end mid-sentence on the activity scene.
            is_verdict_beat = (item.beat or "").lower() == "verdict"
            if not is_verdict_beat and scenes_out >= EPISODE_MAX_ROAST_SCENES:
                scenes_capped += 1
                logger.info(
                    "episode.stream_scene_capped url=%s beat=%s scenes_out=%s",
                    url, item.beat, scenes_out,
                )
                continue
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

    if scenes_capped:
        logger.warning(
            "episode.stream_scenes_capped url=%s scenes_in=%s scenes_out=%s capped=%s",
            url, scenes_in, scenes_out, scenes_capped,
        )
    logger.info(
        "episode.stream_produced url=%s scenes_in=%s scenes_out=%s verdict=%s",
        url, scenes_in, scenes_out, verdict_score,
    )


# ─── §7+§8 Task 9: trending pick pipeline ──────────────────────────────


def _pick_entry_from_scene(scenes, tm: TrendingMap) -> TrendingEntry | None:
    """Find the trending entry the pick-scene's narration/cue_intents refer to.
    Falls back to None if no match; caller picks rank 1 as deterministic fallback.
    """
    if not scenes or not tm.entries:
        return None
    pick = scenes[-1]  # by contract, the pick scene is the LAST scene
    cue_texts = {ci.text.lower() for ci in pick.cue_intents}
    narration_lower = pick.narration.lower()
    for entry in tm.entries:
        if entry.headline_text.lower() in cue_texts:
            return entry
        if entry.repo_slug.lower() in cue_texts:
            return entry
        if entry.repo_slug.lower() in narration_lower:
            return entry
    return None


async def produce_trending_pick(
    executor,
    client,
    memory: str,
) -> tuple[TrendingEntry, Scene, Scene] | None:
    """Capture /trending → author BROWSE+PICK in ONE LLM call →
    return (chosen_entry, browse_scene, pick_scene).

    The TRENDING_BROWSE transition prompt instructs the LLM to emit TWO
    scenes (browse + pick). The caller uses `browse_scene` for the
    navigate-to-/trending segment and `pick_scene` for the click-on-card
    segment. Single LLM call — verified 2026-05-28 that calling
    author_transition both here AND from the compile site produced
    duplicate "pick" scenes in the deque (one labelled pick from each
    call) AND wasted ~15s of compile time on the redundant call.

    Returns None when the trending map is empty after capture or the
    author returned no usable scenes (template fallback would have a
    single scene but no entry naming; we don't pick blind from a
    template).
    """
    bundle = await capture_trending(executor)
    if not bundle.map.entries:
        logger.info("episode.trending_pick_empty_map")
        return None
    ctx = TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None,
        target_repo_slug=None,
        target_repo_url=None,
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=bundle.map,
        memory=memory,
    )
    scenes = await author_transition(client, ctx)
    if not scenes:
        return None
    entry = _pick_entry_from_scene(scenes, bundle.map)
    if entry is None:
        entry = bundle.map.entries[0]  # rank-1 deterministic fallback
        logger.info(
            "episode.trending_pick_fallback_rank1 slug=%s reason=no_match",
            entry.repo_slug,
        )
    # Per the TRENDING_BROWSE prompt the LLM produces 2 scenes: scenes[0]
    # = browse (lands the avatar on /trending), scenes[-1] = pick (names
    # the chosen card). When the template fallback fires we get 1 scene
    # — reuse it for both browse and pick (the navigate cue runs first,
    # the click cue runs second; the narration is canned but the page
    # transitions happen correctly).
    browse_scene = scenes[0]
    pick_scene = scenes[-1]
    logger.info(
        "episode.trending_pick slug=%s rank=%s",
        entry.repo_slug, entry.rank,
    )
    return entry, browse_scene, pick_scene
