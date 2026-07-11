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
import random
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from .episode_author import Scene, Verdict, author_episode, author_episode_stream
from .episode_capture import capture_repo, capture_trending
from .episode_grounder import (
    _filter_backward_jumps,
    _filter_forward_section_jumps,
    _ground_scene,
    _log_backward_jumps,
    _log_density,
    _scene_target_url,
    _section_ranks,
    ground_episode,
)
from .episode_transitions import TransitionContext, TransitionKind, author_transition
from .cues import BrowserCue
from .segment_plan import SegmentCue, SegmentPlan
from .trending_map import TrendingEntry, TrendingMap

logger = logging.getLogger(__name__)


# ── Code-finale "open the file" bridge (2026-06-03) ──────────────────────────
# The README walk has a synthetic transition-IN beat (autonomous_loop's
# `reading_beat`) but the move into the deferred CODE files had NONE — the host
# jumped from the README straight into describing a blob "as if we'd always been
# on that page" (operator feedback). This is the symmetric bridge: a short spoken
# beat that acknowledges leaving the README AND visibly scrolls UP to the file
# tree ("let's go look at the files"), played right before the first deferred
# code scene's blob-navigate. Mirrors `reading_beat`: a pre-built no-grounding
# SegmentPlan, murmur rotated (per-repo) so it never becomes a catchphrase.
#
# GitHub's repo-root file-tree table. `table[aria-labelledby="folders-and-files"]`
# is the stable hook, VERIFIED against live GitHub 2026-06-04 (the old
# `react-directory-show-tree-table` does NOT match current GitHub and timed out).
# scroll_to_anchor CENTERS it (block:'center', smooth) — no y=0 overshoot.
_FILE_TREE_SELECTOR = (
    'table[aria-labelledby="folders-and-files"], [aria-labelledby="folders-and-files"], '
    '.react-directory-filename-column, tr.react-directory-row'
)


def _file_tree_row_selector(blob_url: str | None) -> str | None:
    """A selector for the file/folder ROW in the repo-root file tree that opens
    `blob_url` — so the cursor lands ON the file before it opens (verified DOM
    2026-06-04: the VISIBLE desktop link is in the large-screen name cell; the
    small-screen cell is a hidden duplicate, hence the cell-scoped selector).

    Top-level file → its own /blob/ row. Nested file (skills/x/y.md) → the
    top-level ANCESTOR FOLDER's /tree/ row (the tree only shows the top level;
    the actual file is reached by the scene's navigate). None when unparseable."""
    import re as _re
    m = _re.search(r"/blob/([^/]+)/(.+?)(?:[?#]|$)", blob_url or "")
    if not m:
        return None
    branch, path = m.group(1), m.group(2)
    segs = [s for s in path.split("/") if s]
    if not segs:
        return None
    suffix = f"/blob/{branch}/{segs[0]}" if len(segs) == 1 else f"/tree/{branch}/{segs[0]}"
    return f'td.react-directory-row-name-cell-large-screen a.Link--primary[href$="{suffix}"]'


# (murmur, scroll_anchor, point_anchor) — scroll_anchor scrolls to the file tree;
# point_anchor lands the cursor ON the file/folder row. Both are words IN the
# murmur. Short (~16-18 words): a bridge, not a beat.
_CODE_BRIDGE_MURMURS: tuple[tuple[str, str, str], ...] = (
    ("[mischievously] Okay, README's done. [pause] Let me scroll up to the files and crack open the actual code.", "scroll", "code"),
    ("[deadpan] Enough of the marketing. [pause] Let me pull up the file tree and open the real source.", "tree", "source"),
    ("[curious] Right, the pitch is over. [pause] Let me get into the files and see what the code's really doing.", "files", "doing"),
)


def _code_finale_bridge_plan(repo_url: str, file_blob_url: str | None = None) -> SegmentPlan:
    """The synthetic 'now let's open the code' bridge played before the first
    deferred code scene. Speaks the transition, scrolls UP to the file tree, AND
    points the cursor at the file/folder being opened — so opening it reads as a
    deliberate, human move, not a teleport.

    2026-06-04: murmur picked at RANDOM (was `sum(ord(repo_url)) % 3` — a
    non-uniform hash that landed on index 2, "Right, the pitch is over.", on 4 of
    5 fires in the corpus). The per-repo determinism only ever mattered for a test
    that pins the scene TITLE, not the murmur text, so random.choice is safe and
    spreads the pool. `repo_url` kept in the signature for the row-selector path."""
    murmur, scroll_anchor, point_anchor = random.choice(_CODE_BRIDGE_MURMURS)
    cues = [
        SegmentCue(
            anchor=scroll_anchor,
            # CENTER the file tree (scroll_to_anchor uses block:'center', smooth) —
            # so opening a file reads as "she went to the files", without the y=0
            # overshoot the scroll-to-top caused. Selector in cue.value.
            cue=BrowserCue(
                op="scroll_to_anchor", target="file-tree",
                value=_FILE_TREE_SELECTOR, lead_ms=0,
            ),
        ),
    ]
    # Land the cursor ON the file/folder being opened (best-effort — degrades to
    # just the scroll if the row isn't in the visible tree). Travel-led so the
    # cursor arrives on the row as she says the word, then the code scene's
    # navigate opens it.
    row_selector = _file_tree_row_selector(file_blob_url)
    if row_selector and point_anchor in murmur:
        cues.append(SegmentCue(
            anchor=point_anchor,
            cue=BrowserCue(op="point", target=row_selector, lead_ms=-900),
        ))
    return SegmentPlan(
        title="code_bridge", narration=murmur, cues=tuple(cues), source="code_bridge",
    )


@dataclass(frozen=True)
class ProducedEpisode:
    segments: list[SegmentPlan]
    verdict: Verdict
    repo_url: str


def _make_source_selector(client):
    """Adapt the author's LLM `client` into a `select(system, user) -> str` used
    by capture to let the model pick the core source files from the filtered
    tree (2026-06-01). Prefers `complete`; falls back to draining
    `complete_stream`; returns None if neither exists (capture then uses the
    density/path heuristic). Selection itself is time-boxed + fail-soft inside
    `fetch_source_files`, so a slow/failed call never blocks the episode."""
    complete = getattr(client, "complete", None)
    if callable(complete):
        async def _select(system: str, user: str) -> str:
            return await complete(
                system=system, messages=[{"role": "user", "content": user}],
            )
        return _select
    stream = getattr(client, "complete_stream", None)
    if callable(stream):
        async def _select_stream(system: str, user: str) -> str:
            parts: list[str] = []
            async for delta in stream(
                system=system, messages=[{"role": "user", "content": user}],
            ):
                parts.append(delta)
            return "".join(parts)
        return _select_stream
    return None


async def produce_episode(
    url: str,
    *,
    hidden_executor,
    client,
    memory: str = "",
    chat_messages: tuple[str, ...] | None = None,
    submitter: str | None = None,
    on_blocked: Callable[[str, str], None] | None = None,
) -> ProducedEpisode | None:
    """One repo URL -> a fully grounded episode. ~1 LLM call.

    Returns None for a non-repo page (Landmine #5) so the caller falls back
    to reactive WITHOUT burning an author call. Raises whatever
    capture/author/ground raise; the caller (`_compile_next_episode`)
    catches and falls back to reactive.

    `chat_messages` is an optional tuple of recent chat message texts from
    the showrunner's vibe-buffer flush. Threaded into the author payload;
    author may use as material or ignore.

    `submitter` is the Twitch handle when this episode was triggered by a
    viewer URL drop. The author names them in scene 1's narration so the
    spoken ack is woven into the episode opener.
    """
    bundle = await capture_repo(hidden_executor, url, select=_make_source_selector(client))
    blocked = bundle.blocked_reason
    if blocked:
        # 2026-06-04: a rate-limit / Cloudflare / error page, NOT a repo. Don't
        # author a roast of a block screen; skip (-> reactive) and ALERT so a
        # multi-day run doesn't silently narrate a broken page for hours.
        logger.warning("episode.page_blocked reason=%s url=%s", blocked, url)
        if on_blocked is not None:
            on_blocked(blocked, url)
        return None
    if not bundle.is_repo:
        # Landmine #5: github.com/trending (and other non-repo pages) have no
        # README/anchors — authoring them wastes an LLM call and yields no
        # groundable cues. Skip before the author call; None -> reactive.
        logger.info("episode.skip_non_repo url=%s", url)
        return None
    plan = await author_episode(
        client, bundle=bundle, memory=memory,
        chat_messages=chat_messages, submitter=submitter,
    )
    segments = ground_episode(plan, bundle)
    # Duration cap (was scene-count cap, switched 2026-05-28): drop
    # non-verdict scenes from the middle until total estimated_speech_sec
    # of non-verdict scenes <= EPISODE_MAX_ROAST_DURATION_SEC. The verdict
    # is always preserved at the tail — that scene carries the spoken
    # score and must reach the audience.
    non_verdict_total = sum(
        s.estimated_speech_sec for s in segments if (s.title or "").lower() != "verdict"
    )
    if non_verdict_total > EPISODE_MAX_ROAST_DURATION_SEC:
        original_len = len(segments)
        verdict_seg = next(
            (s for s in segments if (s.title or "").lower() == "verdict"),
            None,
        )
        non_verdict = [s for s in segments if s is not verdict_seg]
        kept: list[SegmentPlan] = []
        running = 0.0
        for s in non_verdict:
            if running + s.estimated_speech_sec > EPISODE_MAX_ROAST_DURATION_SEC:
                break
            kept.append(s)
            running += s.estimated_speech_sec
        segments = kept + ([verdict_seg] if verdict_seg is not None else [])
        logger.warning(
            "episode.scenes_capped url=%s authored=%s kept=%s "
            "non_verdict_sec=%.1f cap_sec=%.0f verdict_preserved=%s",
            url, original_len, len(segments), running,
            EPISODE_MAX_ROAST_DURATION_SEC, verdict_seg is not None,
        )
    logger.info(
        "episode.produced url=%s scenes=%s verdict=%s",
        url, len(segments), plan.verdict.score,
    )
    return ProducedEpisode(segments=segments, verdict=plan.verdict, repo_url=url)


# Operator hard cap 2026-05-28: an episode's NON-VERDICT scenes total
# at most 135s of estimated audio. The verdict scene (beat="verdict")
# is added on top and never counts against this cap — that scene's
# spoken score is the payoff and must always reach air. The LLM is
# told the 60-135s target in the prompt so it self-regulates; this
# runtime cap is the backstop for when it doesn't. Was a scene-count
# cap (5 scenes) — switched to duration because thin repos legitimately
# need fewer scenes, meaty ones legitimately need more, and the
# operator wants the LLM to decide based on repo complexity.
EPISODE_MAX_ROAST_DURATION_SEC = 135.0


async def produce_episode_stream(
    url: str,
    *,
    hidden_executor,
    client,
    memory: str = "",
    chat_messages: tuple[str, ...] | None = None,
    submitter: str | None = None,
    on_blocked: Callable[[str, str], None] | None = None,
) -> AsyncIterator["SegmentPlan | Verdict"]:
    """Streaming counterpart to `produce_episode`.

    Captures once, then opens the author stream and grounds each scene as
    soon as the LLM emits it. Yields each successfully grounded `SegmentPlan`
    (the loop appends them to its scene deque so the pusher can serve scene 1
    while scenes 2..N are still in flight). The final `Verdict` is yielded
    last so the loop can record the EpisodeSummary + persist on the finale.

    Caps non-verdict roast scenes by total estimated duration (default
    EPISODE_MAX_ROAST_DURATION_SEC = 135s) so episodes don't exceed the
    operator's 2-minute hard ceiling. The cap drops only non-verdict
    scenes that would push past the duration limit; the verdict scene
    + Verdict object always get through.

    Non-repo pages (Landmine #5) yield NOTHING — the caller treats that as
    "no episode produced" and falls back to reactive. The `client` must be a
    streaming-capable SceneTextClient (has `complete_stream`).

    Yields nothing when the stream produces no scenes (e.g., a parse failure
    early). The caller falls back to reactive in that case too.
    """
    bundle = await capture_repo(hidden_executor, url, select=_make_source_selector(client))
    blocked = bundle.blocked_reason
    if blocked:
        # 2026-06-04: rate-limit / Cloudflare / error page — skip + alert (see
        # produce_episode). The live path; this is where it matters most.
        logger.warning("episode.page_blocked reason=%s url=%s", blocked, url)
        if on_blocked is not None:
            on_blocked(blocked, url)
        return
    if not bundle.is_repo:
        logger.info("episode.stream_skip_non_repo url=%s", url)
        return

    scenes_in = 0
    scenes_out = 0
    scenes_capped = 0
    cumulative_non_verdict_sec = 0.0
    verdict_score: int | None = None
    # Episode-wide vertical position for top-to-bottom enforcement (2026-06-01).
    # Carried across the streamed scenes so cross-scene back-jumps (re-pointing
    # the hero in a later scene, or after a cutaway returns the page to the top)
    # are dropped — the per-scene reset used to miss these entirely.
    episode_last_y: float | None = None
    # Sequential README walk (2026-06-03): the backstop to the author prompt's
    # walk rule MUST live here on the streaming path (the LIVE path) — it was
    # only wired into the batch ground_episode before, so it never ran in
    # production. Drops cues that jump to an UNREAD section further down; keeps
    # backward revisits. Inert when the outline has no section_ids.
    section_ranks = _section_ranks(bundle)
    episode_max_rank = -1
    logger.info("episode.section_walk_armed sections=%s", len(section_ranks))
    # Content-driven navigation page state (2026-06-01): thread the page the
    # browser is on across the streamed scenes (the episode opens on the repo),
    # exactly as ground_episode does — otherwise every scene grounds as if on the
    # README, so a code scene re-navigates needlessly and a README scene after a
    # code dive never navigates BACK (its cues then fire on the blob).
    current_page = bundle.repo_url or ""
    # CODE IS THE FINALE (2026-06-03): code/doc-file (blob) scenes are DEFERRED
    # and flushed right BEFORE the verdict, so the host always walks the whole
    # README first and only THEN opens files. The author prompt asks for this but
    # it didn't hold (a live run showed code dives mid-README), and the
    # section-walk gate can't catch it (code scenes navigate to a blob, no README
    # section rank). We reorder ONLY source-file scenes; README + demo scenes stay
    # in place, nothing is dropped, narration is untouched.
    deferred_code: list[Scene] = []

    def _process(scene: "Scene") -> "SegmentPlan | None":
        """Ground one scene + apply backward/forward filters + duration cap +
        page advance + counters (nonlocal). Returns the SegmentPlan to yield, or
        None if it grounded empty or got capped. Shared by README scenes, the
        flushed code scenes, and the verdict beat."""
        nonlocal current_page, episode_last_y, episode_max_rank
        nonlocal cumulative_non_verdict_sec, scenes_out, scenes_capped
        # The verdict-beat Scene IS the avatar's spoken verdict line — never cap
        # or section-gate it; it legitimately closes/revisits anywhere.
        is_verdict_beat = (scene.beat or "").lower() == "verdict"
        # Ground first so we know the scene's actual estimated duration (post-trim).
        seg = _ground_scene(scene, bundle, current_page=current_page)
        if seg is None:
            return None
        seg, episode_last_y = _filter_backward_jumps(seg, bundle, last_y=episode_last_y)
        if not is_verdict_beat:
            seg, episode_max_rank = _filter_forward_section_jumps(
                seg, bundle, section_ranks, max_rank=episode_max_rank
            )
        if (
            not is_verdict_beat
            and cumulative_non_verdict_sec + seg.estimated_speech_sec
            > EPISODE_MAX_ROAST_DURATION_SEC
        ):
            scenes_capped += 1
            logger.info(
                "episode.stream_scene_capped url=%s beat=%s would_total_sec=%.1f cap_sec=%.0f",
                url, scene.beat,
                cumulative_non_verdict_sec + seg.estimated_speech_sec,
                EPISODE_MAX_ROAST_DURATION_SEC,
            )
            return None
        # Advance the page ONLY for a scene we actually keep.
        _nav = next((c for c in seg.cues if c.cue.op == "navigate" and c.cue.target), None)
        if _nav is not None:
            current_page = _nav.cue.target or current_page
        _log_density(scene, seg)
        _log_backward_jumps(seg, bundle)
        if not is_verdict_beat:
            cumulative_non_verdict_sec += seg.estimated_speech_sec
        scenes_out += 1
        return seg

    async for item in author_episode_stream(
        client, bundle=bundle, memory=memory,
        chat_messages=chat_messages, submitter=submitter,
    ):
        if isinstance(item, Scene):
            scenes_in += 1
            is_verdict_beat = (item.beat or "").lower() == "verdict"
            # Defer a code/doc-file (blob) scene to the finale. A source-file
            # scene is one whose cues open a captured `source_files` blob
            # (_scene_target_url returns non-None source_text); README + demo
            # (off-host) scenes are NOT deferred. The verdict is never deferred.
            if not is_verdict_beat and _scene_target_url(item, bundle)[1] is not None:
                deferred_code.append(item)
                logger.info(
                    "episode.code_scene_deferred url=%s beat=%s held=%s (code is the finale)",
                    url, item.beat, len(deferred_code),
                )
                continue
            if is_verdict_beat:
                # Flush the deferred code dives FIRST — code is the finale, right
                # before the verdict.
                if deferred_code:
                    logger.info("episode.code_finale_flush url=%s count=%s", url, len(deferred_code))
                    # Speak the "now let's open the code" bridge + scroll to the
                    # file tree BEFORE the first blob-navigate, so opening a file
                    # reads as a deliberate move, not a teleport (2026-06-03).
                    # Point the bridge at the FIRST deferred code file so the
                    # cursor lands on it in the tree before it opens.
                    _first_blob = _scene_target_url(deferred_code[0], bundle)[0] if deferred_code else None
                    yield _code_finale_bridge_plan(bundle.repo_url or url, _first_blob)
                for _cs in deferred_code:
                    _seg = _process(_cs)
                    if _seg is not None:
                        yield _seg
                deferred_code = []
            seg = _process(item)
            if seg is not None:
                yield seg
        elif isinstance(item, Verdict):
            # Safety net: if the stream had no verdict-beat Scene, flush the code
            # dives before the Verdict object so they still air after the README.
            if deferred_code:
                logger.info("episode.code_finale_flush url=%s count=%s (no verdict beat)", url, len(deferred_code))
                _first_blob = _scene_target_url(deferred_code[0], bundle)[0] if deferred_code else None
                yield _code_finale_bridge_plan(bundle.repo_url or url, _first_blob)
            for _cs in deferred_code:
                _seg = _process(_cs)
                if _seg is not None:
                    yield _seg
            deferred_code = []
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
    chat_messages: tuple[str, ...] | None = None,
    trending_map: TrendingMap | None = None,
    prior_summary=None,
) -> tuple[TrendingEntry, Scene, Scene, TrendingMap] | None:
    """Author BROWSE+PICK in ONE LLM call →
    return (chosen_entry, browse_scene, pick_scene, trending_map).

    SOURCE OF TRUTH: when `trending_map` is supplied (the caller's
    already-filtered map — duplicates and low-signal entries removed),
    it is used verbatim and NO recapture happens. This is the correct
    path for the source ladder: the loop preflights /trending, filters it
    against the durable all-roasted set, and passes that filtered map in.
    Recapturing raw /trending here would re-introduce already-roasted
    repos and discard the filtering work (the 2026-05-30 duplicate-pick
    bug). When `trending_map` is None we fall back to capturing /trending
    ourselves (kept for callers/tests that don't preflight).

    The TRENDING_BROWSE transition prompt instructs the LLM to emit TWO
    scenes (browse + pick). The caller uses `browse_scene` for the
    navigate-to-/trending segment and `pick_scene` for the click-on-card
    segment. Single LLM call — verified 2026-05-28 that calling
    author_transition both here AND from the compile site produced
    duplicate "pick" scenes in the deque (one labelled pick from each
    call) AND wasted ~15s of compile time on the redundant call.

    The 4th tuple element is the freshly-captured `TrendingMap` the LLM
    saw (2026-05-28: previously dropped, but the caller needs it to
    ground the scenes' `cue_intents` against entry selectors — otherwise
    every point cue the LLM emitted for "rank three", "Microsoft's
    markitdown", etc. was silently discarded and the cursor never moved
    on /trending while the avatar named entries).

    Returns None when the trending map is empty after capture or the
    author returned no usable scenes (template fallback would have a
    single scene but no entry naming; we don't pick blind from a
    template).
    """
    if trending_map is not None:
        tmap = trending_map
        logger.info(
            "episode.trending_pick_using_supplied_map entries=%s period=%s",
            len(tmap.entries), tmap.period,
        )
    else:
        bundle = await capture_trending(executor)
        tmap = bundle.map
    if not tmap.entries:
        logger.info("episode.trending_pick_empty_map")
        return None
    ctx = TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None,
        target_repo_slug=None,
        target_repo_url=None,
        # Issue 3 (2026-05-31): the just-finished episode's verdict, so the
        # browse scene can bridge from it (header BRIDGE FROM THE LAST VERDICT).
        prior_summary=prior_summary,
        collapsed_submitters=(),
        trending_map=tmap,
        memory=memory,
        chat_messages=chat_messages,
    )
    scenes = await author_transition(client, ctx)
    if not scenes:
        return None
    entry = _pick_entry_from_scene(scenes, tmap)
    if entry is None:
        entry = tmap.entries[0]  # rank-1 deterministic fallback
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
    # Fix 1 (2026-05-31): deterministic bridge — overwrite the browse opening
    # from prior_summary so the avatar can't speak a stale verdict pulled from
    # memory ("Cursor plugins gets a 38" while prior was stable-worldmodel 62).
    if ctx.prior_summary is not None:
        from dataclasses import replace as _dc_replace
        from .episode_transitions import force_prior_bridge
        browse_scene = _dc_replace(
            browse_scene,
            narration=force_prior_bridge(browse_scene.narration, ctx.prior_summary),
        )
    logger.info(
        "episode.trending_pick slug=%s rank=%s",
        entry.repo_slug, entry.rank,
    )
    return entry, browse_scene, pick_scene, tmap
