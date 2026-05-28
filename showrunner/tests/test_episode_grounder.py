from showrunner.episode_grounder import _count_overlapping, _shortest_unique_span


def test_count_overlapping_counts_all_occurrences() -> None:
    assert _count_overlapping("aaaa", "aa") == 3
    assert _count_overlapping("the install the install", "install") == 2
    assert _count_overlapping("nope", "x") == 0


def test_shortest_unique_span_returns_text_when_already_unique() -> None:
    ctx = "Run pip install bar to get started. Then import bar."
    assert _shortest_unique_span("pip install bar", ctx) == "pip install bar"


def test_shortest_unique_span_lengthens_until_unique() -> None:
    # "install" appears twice; lengthen until the span is unique.
    ctx = "First install the deps. Later install bar from pip and run."
    span = _shortest_unique_span("install", ctx)
    assert span is not None
    assert _count_overlapping(ctx.lower(), span.lower()) == 1
    assert span.lower().startswith("install")


def test_shortest_unique_span_none_when_text_absent() -> None:
    assert _shortest_unique_span("nonexistent phrase", "some other text") is None


def test_shortest_unique_span_respects_max_words() -> None:
    ctx = "a " * 50
    assert _shortest_unique_span("a", ctx, max_words=3) is None  # never unique within 3 words


# ─── Task 4: _ground_intent ─────────────────────────────────────────────────

from showrunner.browser_director import PageSnapshot, RepoAnchor, RepoMap  # noqa: E402
from showrunner.episode_author import CueIntent  # noqa: E402
from showrunner.episode_capture import EvidenceBundle, OutlineEntry  # noqa: E402
from showrunner.episode_grounder import _ground_intent  # noqa: E402


def _bundle(readme: str, outline=(), anchors=()) -> EvidenceBundle:
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        repo_map=RepoMap(owner="foo", name="bar", anchors=tuple(anchors)),
    )
    return EvidenceBundle(repo_url="https://github.com/foo/bar", snapshot=snap, readme_text=readme, outline=tuple(outline))


def test_ground_section_intent_emits_scroll_to_anchor_with_selector() -> None:
    anchors = (RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),)
    bundle = _bundle("Installation\npip install bar", anchors=anchors)
    intent = CueIntent(kind="section", text="Installation", anchor="install section")
    cue = _ground_intent(intent, narration="Let's open the install section now.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "scroll_to_anchor"
    assert cue.cue.target == "readme-heading-01"     # Landmine #2: target = anchor id
    assert cue.cue.value == "css=#installation"       # Landmine #2: value = live selector
    assert cue.anchor == "install section"


def test_ground_section_intent_prefers_outline_css_id_over_weak_repoanchor() -> None:
    """Real-DOM finding: GitHub <h2>s have no id (it's on a sibling anchor), so
    the scout's RepoAnchor heading selector is a weak `text=`. The OUTLINE
    resolves the robust `css=#id`. A section intent must prefer the outline."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="Installation",
                     selector="css=#user-content-installation",
                     section_id="css=#user-content-installation", y_offset=2400),
    )
    weak_anchors = (RepoAnchor(id="readme-heading-01", kind="readme_heading",
                               label="Installation", selector="text=Installation"),)
    bundle = _bundle("Installation\npip install bar", outline=outline, anchors=weak_anchors)
    intent = CueIntent(kind="section", text="Installation", anchor="install section")
    cue = _ground_intent(intent, narration="Let's open the install section now.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "scroll_to_anchor"
    assert cue.cue.value == "css=#user-content-installation"   # outline's robust css=#id
    assert cue.cue.value != "text=Installation"                # NOT the scout's weak selector


def test_ground_quote_intent_prefers_unique_text_span_highlight() -> None:
    bundle = _bundle("The hero claim is an agentic framework for everything.")
    intent = CueIntent(kind="quote", text="agentic framework", anchor="agentic framework")
    cue = _ground_intent(intent, narration="The pitch says agentic framework, sure.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "highlight"
    assert cue.cue.target == "text=agentic framework"


def test_ground_item_intent_prefers_outline_css_selector() -> None:
    outline = (OutlineEntry(order=0, kind="link", text="Live demo", selector="css=a[href='https://bar.example']", y_offset=2400),)
    bundle = _bundle("See the Live demo for details.", outline=outline)
    intent = CueIntent(kind="link", text="Live demo", anchor="Live demo")
    cue = _ground_intent(intent, narration="There's a Live demo linked right here.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == "css=a[href='https://bar.example']"  # captured selector wins over text=


def test_ground_item_degrades_to_section_heading_when_not_unique() -> None:
    # "install" is not uniquely spannable (every span repeats); degrade to
    # pointing at its section heading. (Fixture corrected: the original
    # readme allowed the unique span "install the", which would correctly
    # ground at step 2 — this readme has no unique <=12-word span at all.)
    anchors = (RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),)
    outline = (OutlineEntry(order=0, kind="code", text="install", selector="text=install", section_id="css=#installation", y_offset=2400),)
    bundle = _bundle("install install install install install", outline=outline, anchors=anchors)
    intent = CueIntent(kind="item", text="install", anchor="install")
    cue = _ground_intent(intent, narration="The install steps are a mess here.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == "css=#installation"  # degraded to the section heading selector


def test_ground_intent_skips_when_anchor_not_in_narration() -> None:
    bundle = _bundle("agentic framework")
    intent = CueIntent(kind="quote", text="agentic framework", anchor="totally absent phrase")
    assert _ground_intent(intent, narration="nothing matches", bundle=bundle) is None


def test_ground_intent_skips_when_ungroundable() -> None:
    bundle = _bundle("some unrelated readme text")
    intent = CueIntent(kind="quote", text="missing quote", anchor="missing quote")
    # anchor "missing quote" not in narration -> None; even if it were, no span.
    assert _ground_intent(intent, narration="we mention missing quote here", bundle=bundle) is None


# ─── 2026-05-28 grounder drop telemetry (under_grounded debugging) ────


def test_ground_intent_logs_anchor_drop_with_reason(caplog) -> None:
    """The anchor-not-in-narration case must log ONE line so the next
    `under_grounded` audit can grep `cue_intent_dropped` and see
    exactly which intents the LLM emitted that didn't tie back to its
    own narration text. Without this, the 0-cue scene from Lum1104
    (Understand-Anything claim) was completely opaque."""
    import logging
    bundle = _bundle("readme body")
    intent = CueIntent(kind="quote", text="some quote", anchor="absent phrase")
    with caplog.at_level(logging.INFO, logger="showrunner.episode_grounder"):
        result = _ground_intent(intent, narration="narration has no match", bundle=bundle)
    assert result is None
    msgs = [r.getMessage() for r in caplog.records]
    assert any("cue_intent_dropped" in m and "anchor_not_in_narration" in m for m in msgs), (
        f"missing drop telemetry; messages: {msgs}"
    )


def test_ground_intent_logs_no_visible_match_drop_with_reason(caplog) -> None:
    """When the LLM paraphrases instead of quoting (text is not anywhere
    on the page — not the readme, not the visible_text, not an outline
    item), every fallback layer fails. The drop reason must be loud."""
    import logging
    bundle = _bundle("README has very different content")
    intent = CueIntent(
        kind="quote",
        text="paraphrased made-up phrase the readme never says",
        anchor="paraphrased",
    )
    with caplog.at_level(logging.INFO, logger="showrunner.episode_grounder"):
        _ground_intent(intent, narration="we mention paraphrased here", bundle=bundle)
    msgs = [r.getMessage() for r in caplog.records]
    assert any("cue_intent_dropped" in m for m in msgs), msgs
    # The reason field should distinguish "no_visible_match" from "anchor_not_in_narration"
    drop_msgs = [m for m in msgs if "cue_intent_dropped" in m]
    assert any("no_visible_match" in m or "section_not_in_outline" in m for m in drop_msgs)


# ─── Task 5: _ground_scene ──────────────────────────────────────────────────

from showrunner.episode_author import Scene  # noqa: E402
from showrunner.episode_grounder import _ground_scene  # noqa: E402
from showrunner.segment_plan import compile_segment  # noqa: E402


def test_ground_scene_builds_compilable_segment_plan() -> None:
    bundle = _bundle("The hero claim is an agentic framework. Install is pip install bar.")
    scene = Scene(
        beat="claim",
        narration="The pitch says agentic framework. Install is pip install bar, fine.",
        cue_intents=(
            CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),
            CueIntent(kind="quote", text="pip install bar", anchor="pip install bar"),
        ),
    )
    plan = _ground_scene(scene, bundle)
    assert plan is not None
    assert plan.source == "episode"
    assert [c.cue.op for c in plan.cues] == ["highlight", "highlight"]
    # the result actually compiles (anchors are substrings, under the cap)
    compile_segment(plan)


def test_ground_scene_drops_stale_anchor_cues_after_trim() -> None:
    # A very long narration forces a trim; a cue anchored only to the trimmed
    # tail must be dropped so compile_segment doesn't raise.
    tail_sentence = " The tail mentions trailing receipt here at the very end."
    body = "x " * 5 + "trailing receipt"
    long_narration = ("This opening sentence is padded out. " * 12) + tail_sentence
    bundle = _bundle(body)
    scene = Scene(
        beat="x",
        narration=long_narration,
        cue_intents=(CueIntent(kind="item", text="trailing receipt", anchor="trailing receipt"),),
    )
    plan = _ground_scene(scene, bundle)
    assert plan is not None
    # narration was trimmed under the cap, and the now-stale cue was dropped
    from showrunner.segment_plan import estimate_speech_seconds, MAX_SEGMENT_SPEECH_SEC
    assert estimate_speech_seconds(plan.narration) <= MAX_SEGMENT_SPEECH_SEC
    compile_segment(plan)  # does not raise


def test_ground_scene_returns_none_for_empty_narration() -> None:
    assert _ground_scene(Scene(beat="x", narration="   ", cue_intents=()), _bundle("y")) is None


def test_ground_scene_rejects_unsafe_narration() -> None:
    # Reuse the director's narration safety net (e.g. "let me sign in").
    bundle = _bundle("y")
    scene = Scene(beat="x", narration="Let me sign in and enter the password to continue.", cue_intents=())
    assert _ground_scene(scene, bundle) is None


# ─── Task 6: ground_episode ─────────────────────────────────────────────────

import logging  # noqa: E402

from showrunner.episode_author import EpisodePlan, Verdict  # noqa: E402
from showrunner.episode_grounder import ground_episode  # noqa: E402


def test_ground_episode_grounds_all_scenes_in_order() -> None:
    bundle = _bundle("agentic framework. pip install bar. Live demo here.")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="The pitch says agentic framework, sure.",
                  cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),)),
            Scene(beat="install", narration="Install is pip install bar, copy-paste clean.",
                  cue_intents=(CueIntent(kind="quote", text="pip install bar", anchor="pip install bar"),)),
        ),
        verdict=Verdict(score=33, line="Needs receipts."),
    )
    segs = ground_episode(plan, bundle)
    assert [s.title for s in segs] == ["claim", "install"]
    assert all(s.source == "episode" for s in segs)
    assert segs[0].cues[0].cue.target == "text=agentic framework"


def test_ground_episode_skips_unusable_scene_keeps_rest() -> None:
    bundle = _bundle("agentic framework")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="empty", narration="   ", cue_intents=()),  # dropped
            Scene(beat="claim", narration="The pitch says agentic framework.",
                  cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),)),
        ),
        verdict=Verdict(score=10, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert [s.title for s in segs] == ["claim"]


def test_ground_episode_logs_under_grounded(caplog) -> None:
    bundle = _bundle("only one groundable thing: agentic framework")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="We mention agentic framework but also two absent receipts here.",
                  cue_intents=(
                      CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),
                      CueIntent(kind="quote", text="absent one", anchor="absent receipts"),
                      CueIntent(kind="quote", text="absent two", anchor="absent receipts"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    with caplog.at_level(logging.WARNING):
        ground_episode(plan, bundle)
    assert any("episode.under_grounded" in r.message or "under_grounded" in str(r.args) for r in caplog.records)


def test_ground_episode_logs_backward_jump(caplog) -> None:
    # cue 2 targets a y far ABOVE cue 1 -> backward jump logged (not reordered).
    outline = (
        OutlineEntry(order=0, kind="heading", text="Top heading", selector="css=#top", y_offset=200),
        OutlineEntry(order=1, kind="heading", text="Bottom heading", selector="css=#bottom", y_offset=5000),
    )
    bundle = _bundle("Top heading ... Bottom heading", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="First the Bottom heading, then back to the Top heading.",
                  cue_intents=(
                      CueIntent(kind="item", text="Bottom heading", anchor="Bottom heading"),
                      CueIntent(kind="item", text="Top heading", anchor="Top heading"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    with caplog.at_level(logging.INFO):
        ground_episode(plan, bundle)
    assert any("episode.backward_jump" in r.message or "backward_jump" in str(r.args) for r in caplog.records)


def test_ground_episode_drops_large_backward_jumps() -> None:
    """Cues that jump >800px upward from the previous cue are filtered out
    by the grounder before the runtime sees them (README top-to-bottom rule
    enforcement, operator feedback 2026-05-28). Small backward drifts are
    still allowed (so natural in-paragraph variation isn't penalized)."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="Top heading", selector="css=#top", y_offset=200),
        OutlineEntry(order=1, kind="heading", text="Mid heading", selector="css=#mid", y_offset=900),
        OutlineEntry(order=2, kind="heading", text="Bottom heading", selector="css=#bottom", y_offset=5000),
    )
    bundle = _bundle("Top heading ... Mid heading ... Bottom heading", outline=outline)
    # Scene mentions: bottom (5000), then top (200) — 4800px backward, MUST be dropped.
    # Also mentions mid (900) — that's 4100px backward from bottom, also dropped.
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="x",
                narration="First the Bottom heading, then back to Top heading, then to Mid heading.",
                cue_intents=(
                    CueIntent(kind="item", text="Bottom heading", anchor="Bottom heading"),
                    CueIntent(kind="item", text="Top heading", anchor="Top heading"),
                    CueIntent(kind="item", text="Mid heading", anchor="Mid heading"),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert len(segs) == 1
    # Only the first cue (bottom) survives — the two backward jumps are dropped.
    seg = segs[0]
    targets = [(c.cue.op, c.cue.target or c.cue.value) for c in seg.cues]
    assert targets == [("point", "css=#bottom")], (
        f"expected only bottom heading to survive; got {targets}"
    )


def test_ground_episode_keeps_small_backward_drifts() -> None:
    """A backward drift <800px (typical within-paragraph variation) is
    preserved — only egregious cross-section jumps are dropped."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="Heading A", selector="css=#a", y_offset=200),
        OutlineEntry(order=1, kind="paragraph", text="aside", selector="css=#b", y_offset=600),
        OutlineEntry(order=2, kind="heading", text="Heading A", selector="css=#a", y_offset=200),  # back to A: 400px backward, under threshold
    )
    bundle = _bundle("Heading A and aside and Heading A again", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="x",
                narration="Heading A and then aside and then Heading A again.",
                cue_intents=(
                    CueIntent(kind="item", text="Heading A", anchor="Heading A and"),
                    CueIntent(kind="item", text="aside", anchor="aside"),
                    CueIntent(kind="item", text="Heading A", anchor="Heading A again"),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert len(segs) == 1
    # All three cues should survive — the 400px backward drift is under the 800px drop threshold.
    assert len(segs[0].cues) == 3
