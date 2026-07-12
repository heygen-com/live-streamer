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


def test_trim_protects_closer_and_its_cue_drops_an_earlier_sentence() -> None:
    """2026-05-31: an over-cap non-verdict scene must keep its CLOSER (the
    punchline payoff) AND the cursor cue anchored in it, dropping an EARLIER
    sentence instead. Previously the tail-trim amputated closers like
    'content ouroboros' and orphaned their cues."""
    from showrunner.segment_plan import estimate_speech_seconds, MAX_SEGMENT_SPEECH_SEC

    early = "This early setup sentence is expendable and carries no cue at all here. "
    filler = "More filler padding to push the speech estimate well past the cap here. " * 10
    closer = "And that is the content ouroboros eating its own tail."
    narration = early + filler + closer
    assert estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC

    bundle = _bundle("the content ouroboros is the punchline payload on the page")
    scene = Scene(
        beat="x", narration=narration,
        cue_intents=(CueIntent(kind="quote", text="content ouroboros", anchor="content ouroboros"),),
    )
    plan = _ground_scene(scene, bundle)
    assert plan is not None
    # Closer (payoff) + its cue survive.
    assert "content ouroboros" in plan.narration.lower()
    assert any("content ouroboros" in (c.anchor or "").lower() for c in plan.cues)
    # An EARLIER sentence was dropped (front-to-back trim).
    assert "expendable and carries no cue" not in plan.narration.lower()
    # Still under the 26s cap.
    assert estimate_speech_seconds(plan.narration) <= MAX_SEGMENT_SPEECH_SEC


def test_trim_run_on_closer_falls_back_to_tail_trim_under_cap() -> None:
    """Edge case: if the protected final sentence ALONE exceeds the cap (a rare
    run-on closer), fall back to tail-trim so the scene never blows 26s."""
    from showrunner.episode_grounder import _trim_narration_to_cap
    from showrunner.segment_plan import estimate_speech_seconds, MAX_SEGMENT_SPEECH_SEC

    run_on_closer = "word " * 200  # one giant sentence, no terminal punctuation mid-way
    narration = "Short setup here. " + run_on_closer.strip() + "."
    assert estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC
    out = _trim_narration_to_cap(narration, cues=())
    assert estimate_speech_seconds(out) <= MAX_SEGMENT_SPEECH_SEC  # never blows the cap


def test_trim_keeps_cue_sentence_over_soft_cap_under_hard_cap() -> None:
    """2026-06-03 (install_maze 56w→2w bug): when the cue-anchored sentence(s)
    exceed the 44-word SOFT cap but are under the 26s HARD cap, the trimmer must
    KEEP them — dropping a cue-anchored sentence orphans its cursor cue and leaves
    the avatar talking over a dead cursor. Better a slightly-long scene than a
    dropped cue."""
    from showrunner.episode_grounder import _trim_narration_to_cap
    from showrunner.segment_plan import SegmentCue, estimate_speech_seconds, MAX_SEGMENT_SPEECH_SEC
    from showrunner.cues import BrowserCue
    # One ~48-word run-on carrying the cue anchor, then a short closer. Over the
    # 44-word soft cap, but ~19s < 26s hard cap.
    long_sentence = (
        "The quick start promises a one-line install but the section actually "
        "buries the real command under three different platform footnotes and a "
        "warning about hugging face cache locations and leftover ffmpeg installs "
        "that flatly contradicts the breezy headline pitch sitting right above it here"
    )
    narration = long_sentence + ". Pick one path only."
    cues = (SegmentCue(anchor="one-line install", cue=BrowserCue(op="point", target="text=quick start")),)
    assert estimate_speech_seconds(narration) <= MAX_SEGMENT_SPEECH_SEC  # under the hard cap
    out = _trim_narration_to_cap(narration, cues=cues)
    # the cue's anchor SURVIVES (cursor still fires), not gutted to the closer
    assert "one-line install" in out.lower()


def test_gate_keeps_deep_monotonic_scroll() -> None:
    """2026-06-03 (ECC naming_chaos): a README walk with FEW stops leaves the
    frontier low, but scrolling DOWN to a section at ~70% of the page is a legit
    monotonic read-down, not an erratic jump. The generous look-ahead (~3/4 of
    the README) must KEEP it — the host said 'there's a whole section…' and the
    camera never moved because the half-README cap dropped the scroll."""
    outline = tuple(
        OutlineEntry(
            order=i, kind="heading", text=f"Section {i}",
            selector=f"css=#s{i}", section_id=f"css=#s{i}", y_offset=100 + i * 400,
        )
        for i in range(25)
    )
    bundle = _bundle("a long readme", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="Open on Section 0, the hero pitch up top.",
                  cue_intents=(CueIntent(kind="item", text="Section 0", anchor="Section 0"),)),
            Scene(beat="naming", narration="Then way down there's Section 18 — the naming mess.",
                  cue_intents=(CueIntent(kind="item", text="Section 18", anchor="Section 18"),)),
        ),
        verdict=Verdict(score=40, line="x"),
    )
    segs = ground_episode(plan, bundle)
    targets = [c.cue.target for s in segs for c in s.cues]
    assert "css=#s0" in targets
    assert "css=#s18" in targets   # deep monotonic scroll KEPT (was dropped at lookahead=12)


def test_ground_scene_returns_none_for_empty_narration() -> None:
    assert _ground_scene(Scene(beat="x", narration="   ", cue_intents=()), _bundle("y")) is None


def test_ground_scene_rejects_unsafe_narration() -> None:
    # Reuse the director's narration safety net (e.g. "let me sign in").
    bundle = _bundle("y")
    scene = Scene(beat="x", narration="Let me sign in and enter the password to continue.", cue_intents=())
    assert _ground_scene(scene, bundle) is None


# ─── visit_link back-cue lifecycle (2026-05-29 regression) ──────────────────


def _bundle_with_visit_link(readme: str, *, link_text: str, link_href: str) -> EvidenceBundle:
    """A repo bundle (repo_url=github.com/foo/bar) with one outline link, for
    content-driven visit tests: a visit_link to an off-host URL navigates there
    at the scene start (the off-host page is the scene's target)."""
    outline = (
        OutlineEntry(
            order=0, kind="link", text=link_text,
            selector=f'css=a[href="{link_href}"]',
            y_offset=500,
        ),
    )
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        repo_map=RepoMap(owner="foo", name="bar"),
    )
    return EvidenceBundle(
        repo_url="https://github.com/foo/bar",
        snapshot=snap,
        readme_text=readme,
        outline=outline,
    )


def test_offhost_visit_navigates_to_url_at_start_no_back() -> None:
    """Content-driven (2026-06-01): a visit to an off-host demo/playground
    NAVIGATES forward to that URL at the scene start — no click, no back. The
    return happens when a later README scene navigates back on its own."""
    from showrunner.episode_grounder import _ground_scene

    narration = (
        "Let's actually open the live demo now and see if it loads or it's another "
        "broken vercel page nobody has touched since the launch tweet went out."
    )
    bundle = _bundle_with_visit_link(
        narration, link_text="live demo", link_href="https://play.ruff.rs/",
    )
    scene = Scene(
        beat="demo", narration=narration,
        cue_intents=(CueIntent(kind="visit_link", text="live demo", anchor="open the live demo",
                               visit_link_url="https://play.ruff.rs/"),),
    )
    # entering on the repo page → the off-host URL differs → navigate there.
    plan = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert plan is not None
    ops = [c.cue.op for c in plan.cues]
    assert "back" not in ops and "click" not in ops
    nav = next(c for c in plan.cues if c.cue.op == "navigate")
    assert nav.cue.target == "https://play.ruff.rs/"
    assert nav.anchor.lower() in plan.narration.lower()   # early anchor in narration


def test_offhost_visit_not_dropped_for_short_dwell() -> None:
    """No dwell-drop anymore: a normal-length scene opening a destination ALWAYS
    navigates (the open is never dropped for being 'short')."""
    from showrunner.episode_grounder import _ground_scene
    narration = "Quick look at the demo page before we score it, then onward."
    bundle = _bundle_with_visit_link(narration, link_text="demo", link_href="https://example.com/demo")
    scene = Scene(beat="demo", narration=narration,
                  cue_intents=(CueIntent(kind="visit_link", text="demo", anchor="look at the demo",
                                         visit_link_url="https://example.com/demo"),))
    plan = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert plan is not None
    assert any(c.cue.op == "navigate" and c.cue.target == "https://example.com/demo" for c in plan.cues)


def test_tiny_scene_skips_navigate_anti_thrash(caplog) -> None:
    """The one anti-thrash rule: a scene too short to stay (~<2s of speech) does
    NOT navigate — we never open a page and leave within ~2s."""
    import logging
    from showrunner.episode_grounder import _ground_scene
    narration = "Demo time."   # ~2 words, well under 2s
    bundle = _bundle_with_visit_link(narration, link_text="demo", link_href="https://example.com/demo")
    scene = Scene(beat="demo", narration=narration,
                  cue_intents=(CueIntent(kind="visit_link", text="demo", anchor="Demo",
                                         visit_link_url="https://example.com/demo"),))
    with caplog.at_level(logging.INFO, logger="showrunner.episode_grounder"):
        plan = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert plan is not None
    assert not any(c.cue.op == "navigate" for c in plan.cues)
    assert any("scene_nav_skipped_thrash" in r.getMessage() for r in caplog.records)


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


def test_ground_episode_keeps_backward_jumps_bouncing_allowed() -> None:
    """2026-06-02: backward jumps are ALLOWED (bouncing OK). The grounder no
    longer drops cursor cues that scroll back up — dropping them silently killed
    legitimate on-page cues and left beats narrating with no cursor. All three
    cues now survive even though the order bounces bottom -> top -> mid."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="Top heading", selector="css=#top", y_offset=200),
        OutlineEntry(order=1, kind="heading", text="Mid heading", selector="css=#mid", y_offset=900),
        OutlineEntry(order=2, kind="heading", text="Bottom heading", selector="css=#bottom", y_offset=5000),
    )
    bundle = _bundle("Top heading ... Mid heading ... Bottom heading", outline=outline)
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
    targets = [(c.cue.op, c.cue.target or c.cue.value) for c in segs[0].cues]
    # All three survive now — the backward jumps are no longer dropped.
    assert targets == [("point", "css=#bottom"), ("point", "css=#top"), ("point", "css=#mid")], (
        f"expected all three cues kept (bouncing allowed); got {targets}"
    )


def test_ground_episode_keeps_small_backward_drifts() -> None:
    """A backward drift within the ~150px callback tolerance (a micro re-anchor)
    is preserved; only meaningful backward jumps are dropped (2026-06-01)."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="Heading A", selector="css=#a", y_offset=200),
        OutlineEntry(order=1, kind="paragraph", text="aside", selector="css=#b", y_offset=600),
        OutlineEntry(order=2, kind="paragraph", text="nearby", selector="css=#c", y_offset=520),  # 80px back: under 150
    )
    bundle = _bundle("Heading A and aside and nearby", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="x",
                narration="Heading A and then aside and then nearby.",
                cue_intents=(
                    CueIntent(kind="item", text="Heading A", anchor="Heading A and"),
                    CueIntent(kind="item", text="aside", anchor="aside"),
                    CueIntent(kind="item", text="nearby", anchor="nearby"),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert len(segs) == 1
    # All three survive — the 80px backward drift is under the 150px tolerance.
    assert len(segs[0].cues) == 3


def test_ground_episode_allows_cross_scene_backward_jump() -> None:
    """2026-06-02: bouncing is allowed, including ACROSS scenes. Scene 2
    re-pointing the hero (top of page) after scene 1 went deep is no longer
    dropped — the cue is kept (better a scroll-up than a beat with no cursor)."""
    outline = (
        OutlineEntry(order=0, kind="heading", text="485 lessons", selector="css=#hero", y_offset=100),
        OutlineEntry(order=1, kind="heading", text="Deep section", selector="css=#deep", y_offset=4000),
    )
    bundle = _bundle("485 lessons ... Deep section", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="Down to the Deep section first.",
                  cue_intents=(CueIntent(kind="item", text="Deep section", anchor="Deep section"),)),
            Scene(beat="recap", narration="Back up to 485 lessons again.",
                  cue_intents=(CueIntent(kind="item", text="485 lessons", anchor="485 lessons"),)),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    # Both cues kept — the cross-scene back-jump is allowed now.
    assert segs[0].cues and segs[0].cues[0].cue.target == "css=#deep"
    assert any(c.cue.target == "css=#hero" for c in segs[1].cues)


_WALK_OUTLINE = (
    OutlineEntry(order=0, kind="heading", text="Intro", selector="css=#intro", section_id="css=#intro", y_offset=100),
    OutlineEntry(order=1, kind="heading", text="Setup", selector="css=#setup", section_id="css=#setup", y_offset=900),
    OutlineEntry(order=2, kind="heading", text="Deep dive", selector="css=#deep", section_id="css=#deep", y_offset=5000),
)

# A long README so an EGREGIOUS forward jump (top → very bottom) actually
# exceeds the per-README look-ahead (max(3, len//2)). With 10 sections the
# look-ahead is 5, so a jump from the Intro (rank 0) to rank ≥ 6 is dropped,
# while skipping a few sections (0 → 4) is kept.
_LONG_WALK_OUTLINE = tuple(
    OutlineEntry(
        order=i, kind="heading", text=f"Section {i}",
        selector=f"css=#s{i}", section_id=f"css=#s{i}", y_offset=100 + i * 600,
    )
    for i in range(10)
)


def test_ground_episode_drops_forward_jump_to_unread_section() -> None:
    """Sequential-walk backstop (2026-06-03): a cue that leaps EGREGIOUSLY far
    down (past ~half the README, beyond the frontier the walk has reached) is
    DROPPED — the camera can't slam to the bottom from the top. The first,
    reached section is kept."""
    bundle = _bundle("intro then a long doc", outline=_LONG_WALK_OUTLINE)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="Starts at Section 0, then slams to Section 9 at the very bottom.",
                  cue_intents=(
                      CueIntent(kind="item", text="Section 0", anchor="Section 0"),
                      CueIntent(kind="item", text="Section 9", anchor="Section 9"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert len(segs) == 1
    targets = [c.cue.target for c in segs[0].cues]
    assert "css=#s0" in targets          # reached section: kept
    assert "css=#s9" not in targets      # egregious leap to the bottom: dropped


def test_ground_episode_keeps_forward_skip_of_boring_sections() -> None:
    """The host legitimately SKIPS boring sections as it walks down — citing
    Section 0 then Section 4 (the camera scrolled past 1-3). That's a normal
    downward walk within the look-ahead, NOT an egregious jump: keep both."""
    bundle = _bundle("intro then a long doc", outline=_LONG_WALK_OUTLINE)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="Section 0, then skip ahead to Section 4.",
                  cue_intents=(
                      CueIntent(kind="item", text="Section 0", anchor="Section 0"),
                      CueIntent(kind="item", text="Section 4", anchor="Section 4"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    targets = [c.cue.target for c in segs[0].cues]
    assert "css=#s0" in targets
    assert "css=#s4" in targets          # skipping a few boring sections is kept


def test_ground_episode_does_not_deadlock_when_first_cue_is_not_rank_zero() -> None:
    """Regression for the 2026-06-03 under-cueing bug: the old gate started the
    frontier at -1 with a +1 look-ahead, so unless the FIRST positioned cue was
    rank 0 the frontier never advanced and EVERY later cue dropped (a live run
    dropped 7 cues, all max_reached=-1). Here the first cue is Section 2 (not 0);
    the walk must still proceed and keep the following in-order cues."""
    bundle = _bundle("intro then a long doc", outline=_LONG_WALK_OUTLINE)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="Open on Section 2, then Section 3, then Section 4 — walking down.",
                  cue_intents=(
                      CueIntent(kind="item", text="Section 2", anchor="Section 2"),
                      CueIntent(kind="item", text="Section 3", anchor="Section 3"),
                      CueIntent(kind="item", text="Section 4", anchor="Section 4"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    targets = [c.cue.target for c in segs[0].cues]
    # NONE dropped — the deadlock would have kept only s2 (or none) and dropped s3, s4.
    assert targets == ["css=#s2", "css=#s3", "css=#s4"]


def test_ground_episode_keeps_sequential_section_walk() -> None:
    """Walking sections IN ORDER (each is the next unread one) keeps every cue."""
    bundle = _bundle("Intro ... Setup ... Deep dive", outline=_WALK_OUTLINE)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="Intro, then Setup, then the Deep dive.",
                  cue_intents=(
                      CueIntent(kind="item", text="Intro", anchor="Intro"),
                      CueIntent(kind="item", text="Setup", anchor="Setup"),
                      CueIntent(kind="item", text="Deep dive", anchor="Deep dive"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    targets = [c.cue.target for c in segs[0].cues]
    assert targets == ["css=#intro", "css=#setup", "css=#deep"]


def test_ground_episode_keeps_backward_revisit_to_read_section() -> None:
    """Once a section has been READ (passed sequentially), revisiting it later
    (a backward callback) is kept — only forward jumps to UNREAD sections drop."""
    bundle = _bundle("Intro ... Setup ... Deep dive", outline=_WALK_OUTLINE)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="Intro, then Setup, then the Deep dive.",
                  cue_intents=(
                      CueIntent(kind="item", text="Intro", anchor="Intro"),
                      CueIntent(kind="item", text="Setup", anchor="Setup"),
                      CueIntent(kind="item", text="Deep dive", anchor="Deep dive"),
                  )),
            Scene(beat="callback", narration="Back up to the Intro — still hollow.",
                  cue_intents=(CueIntent(kind="item", text="Intro", anchor="Intro"),)),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert len(segs) == 2
    assert any(c.cue.target == "css=#intro" for c in segs[1].cues)  # backward revisit kept


# ─── 2026-05-29: verdict score line preserved when trimming to cap ─────


def test_trim_narration_to_cap_preserves_verdict_score_line() -> None:
    """Regression for live run 2026-05-28: crawl4ai's verdict scene was
    30s of audio (over the 26s cap). The trimmer dropped trailing
    sentences and the SCORE LINE was the last sentence → "I'm giving
    this a 48 out of 100" never reached HeyGen → avatar never said the
    score → leaderboard had nothing to record. The score line is the
    ENTIRE POINT of the verdict scene; it must survive the trim."""
    from showrunner.episode_grounder import _trim_narration_to_cap

    # Build a narration > MAX_SEGMENT_SPEECH_SEC (26s) where the LAST
    # sentence carries the score pattern. Same shape as the live failure:
    #   [setup] ... [overlong middle] ... [score line] ... [tagline]
    long_setup = (
        "Here's the honest read on this one for the audience watching "
        "tonight: the tool is real, the community is real, the install "
        "instructions are real, and the quick-start example actually "
        "makes sense once you find it buried in the README somewhere."
    )
    long_middle = (
        "But this README is honestly doing three different jobs at "
        "once — product pitch, investor deck, and sponsorship brochure "
        "all stitched together — and it's somehow bad at all three "
        "simultaneously, which is honestly a kind of achievement in "
        "itself if you stop and think about it for a moment."
    )
    score = "I'm giving this a 48 out of 100."
    tagline = "Functional software, chaotic presentation."
    narration = " ".join([long_setup, long_middle, score, tagline])

    # Pre-condition: the narration overruns the cap (otherwise the trim
    # would no-op and the test would be vacuous).
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds
    assert estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC

    trimmed = _trim_narration_to_cap(narration)

    # The score line MUST be in the trimmed output. Without the fix the
    # tail-trim removes it.
    assert "48 out of 100" in trimmed, (
        f"score line was trimmed; result: {trimmed!r}"
    )
    # The result must still fit under the cap.
    assert estimate_speech_seconds(trimmed) <= MAX_SEGMENT_SPEECH_SEC


def test_trim_narration_to_cap_recognizes_slash_score_format() -> None:
    """Alternative score format: '82/100' instead of '82 out of 100'.
    Both should be detected as the verdict score line and preserved."""
    from showrunner.episode_grounder import _trim_narration_to_cap
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds

    narration = (
        "Setup sentence number one with quite a bit of extra padding here to "
        "push it long enough that the cap actually triggers under test. "
        "Middle sentence with a lot more padding to make the whole thing "
        "overrun and force the trimmer to actually drop something at runtime. "
        "Another middle sentence carrying even more padding so the trim has "
        "to drop more than one sentence for the test to be meaningful here. "
        "Yet another middle padding sentence to ensure we go well past the "
        "twenty-six second cap that segment_plan enforces under the hood. "
        "I'm giving this a 82/100."
    )
    assert estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC
    trimmed = _trim_narration_to_cap(narration)
    assert "82/100" in trimmed


def test_trim_narration_to_cap_leaves_non_verdict_unchanged_behavior() -> None:
    """When the LAST sentence has no score pattern (a non-verdict
    scene like 'install' or 'demo'), the trim falls back to the
    legacy tail-drop behavior — no surprise regression."""
    from showrunner.episode_grounder import _trim_narration_to_cap
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds

    narration = (
        "Setup sentence with quite a lot of extra padding here to make it "
        "long enough that the cap actually triggers under the test runner. "
        "Second padded sentence going on and on with extra words to fill "
        "more audio time and definitely cross over the cap threshold here. "
        "Third sentence still adding lots more padding to overshoot the cap "
        "by a meaningful amount so the trim has to drop something concrete. "
        "Fourth padded sentence dragging this even further over twenty-six "
        "seconds because that's the only way to test trim behavior here. "
        "Tail sentence that does NOT have any score pattern at all in it."
    )
    assert estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC
    trimmed = _trim_narration_to_cap(narration)
    # Tail-trim drops trailing sentences for non-verdict scenes.
    # The result is shorter than the original.
    assert len(trimmed) < len(narration)
    assert estimate_speech_seconds(trimmed) <= MAX_SEGMENT_SPEECH_SEC


# ─── 2026-05-29: section cue anchor fires at FIRST mention of section ─


def test_section_cue_anchor_pins_to_first_section_mention_in_narration() -> None:
    """Regression for live run 2026-05-29: a testimonials scene had
    narration

        "The README has a TESTIMONIALS section — which is either earned
         credibility or a wall of friendly quotes ... [later] Scrolling
         past the file tree to find out if the receipts are real names
         or just vibes with avatars."

    The LLM placed the section cue's anchor on the LATER phrase
    "Scrolling past the file tree". Result: scroll fired 13 seconds
    AFTER the audience heard "Testimonials" → dead camera while
    audience waited. The grounder must override and anchor the scroll
    AT the first mention of "Testimonials" so the page moves WITH the
    spoken word, not 5-15s later."""
    from showrunner.episode_grounder import _section_cue
    from showrunner.episode_capture import EvidenceBundle, OutlineEntry
    from showrunner.browser_director import PageSnapshot

    # Outline contains the Testimonials heading.
    outline = (
        OutlineEntry(
            order=10, kind="heading", text="Testimonials",
            selector="css=#user-content-testimonials",
            section_id="readme-heading-02", y_offset=600,
        ),
    )
    snapshot = PageSnapshot(
        url="https://github.com/o/r", title="o/r",
        visible_text="", viewport_text="",
        viewport_elements=(), scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=None,
    )
    bundle = EvidenceBundle(
        repo_url="https://github.com/o/r", snapshot=snapshot,
        readme_text="", outline=outline,
    )

    narration = (
        "The README has a Testimonials section — which is either earned "
        "credibility or a wall of friendly quotes papering over a missing "
        "quickstart. Scrolling past the file tree to find out if the "
        "receipts are real names or just vibes with avatars."
    )
    # The LLM placed its anchor LATE — "Scrolling past the file tree".
    # Without the fix this is what the cue's `anchor` would be.
    intent = CueIntent(
        kind="section", text="Testimonials",
        anchor="Scrolling past the file tree",
    )

    cue = _section_cue(intent, anchor_phrase="Scrolling past the file tree",
                      bundle=bundle, narration=narration)

    # Grounder must override the late LLM anchor with the FIRST mention
    # of the section name. The scroll fires when "Testimonials" is spoken.
    assert cue is not None
    assert cue.anchor == "Testimonials", (
        f"expected anchor pinned to first 'Testimonials' mention, got {cue.anchor!r}"
    )
    # Anchor must still be a substring of the narration (compile_segment
    # would reject otherwise).
    assert cue.anchor.lower() in narration.lower()
    # And anchor must land EARLIER in the narration than the LLM's
    # original choice (that's the whole point of the fix).
    early_pos = narration.lower().find(cue.anchor.lower())
    late_pos = narration.lower().find("scrolling past the file tree")
    assert early_pos < late_pos, (
        f"section anchor at position {early_pos} should be before the "
        f"LLM's late anchor at position {late_pos}"
    )


def test_section_cue_falls_back_to_llm_anchor_when_section_name_not_in_narration() -> None:
    """If the LLM names a section in `intent.text` that ISN'T mentioned
    verbatim in the narration (e.g., paraphrased — narration says "the
    install section" but intent.text is "Installation"), fall back to
    the LLM-supplied anchor rather than dropping the cue."""
    from showrunner.episode_grounder import _section_cue
    from showrunner.episode_capture import EvidenceBundle, OutlineEntry
    from showrunner.browser_director import PageSnapshot

    outline = (
        OutlineEntry(
            order=0, kind="heading", text="Installation",
            selector="css=#user-content-installation",
            section_id="readme-heading-01", y_offset=300,
        ),
    )
    snapshot = PageSnapshot(
        url="https://github.com/o/r", title="o/r",
        visible_text="", viewport_text="",
        viewport_elements=(), scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=None,
    )
    bundle = EvidenceBundle(
        repo_url="https://github.com/o/r", snapshot=snapshot,
        readme_text="", outline=outline,
    )

    narration = "Now let's check the install section to see what they shipped."
    intent = CueIntent(
        kind="section", text="Installation",  # not literally in narration
        anchor="install section",
    )

    cue = _section_cue(intent, anchor_phrase="install section",
                      bundle=bundle, narration=narration)

    assert cue is not None
    # Falls back to the LLM-supplied anchor since "Installation" isn't
    # in the narration verbatim.
    assert cue.anchor == "install section"


# ─── Code-roast grounding (2026-06-01): cues land on blob-page source ──────

import dataclasses  # noqa: E402

from showrunner.episode_capture import SourceFile  # noqa: E402
from showrunner.episode_grounder import _scene_target_url, _norm_page  # noqa: E402
from showrunner.episode_author import Scene as _TScene  # noqa: E402


def _bundle_with_source(*source_files, readme: str = "") -> EvidenceBundle:
    return dataclasses.replace(_bundle(readme), source_files=tuple(source_files))


_SAMPLE_SRC = (
    "import os\n\n"
    "def authenticate(user, password):\n"
    "    token = make_token(user)\n"
    "    return token\n\n"
    "def god_function(a, b, c, d):\n"
    "    if not a:\n"
    "        return None\n"
    "    result = compute(a) + compute(b)\n"
    "    return result\n"
)


def test_code_cue_grounds_to_line_anchor() -> None:
    """A quote/item cue citing a code snippet grounds to the LINE element
    css=#LC<line> (2026-06-01: line-anchor nav, not get_by_text — GitHub's
    blob viewer is virtualized + syntax-highlighted). `def authenticate(...)`
    is line 3 of _SAMPLE_SRC."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC,
                    blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="item", text="def authenticate(user, password)", anchor="the auth function")
    cue = _ground_intent(intent, narration="Look at the auth function — no error handling.",
                         bundle=bundle, source_text=_SAMPLE_SRC)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == "css=#LC3"


def test_code_cue_indented_snippet_resolves_to_its_line() -> None:
    """An indented code snippet resolves to its line number regardless of
    leading whitespace. `token = make_token(user)` is line 4 of _SAMPLE_SRC."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC, blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="quote", text="    token = make_token(user)", anchor="builds a token")
    cue = _ground_intent(intent, narration="It just builds a token and returns it.",
                         bundle=bundle, source_text=_SAMPLE_SRC)
    assert cue is not None
    assert cue.cue.target == "css=#LC4"


def test_code_cue_bare_number_not_grounded_via_source() -> None:
    """A bare number must NOT ground via source — it's not a real snippet and
    would resolve to a meaningless line. Dropped (no LC selector)."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC, blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)  # no readme / outline → degrade returns None
    intent = CueIntent(kind="item", text="11", anchor="eleven lines")
    cue = _ground_intent(intent, narration="It's eleven lines.", bundle=bundle)
    assert cue is None


def test_code_cue_repeated_snippet_falls_back_to_first_occurrence() -> None:
    """A snippet that REPEATS identically (the host's point — 'every check just
    does X') has no UNIQUE span, so the old code dropped it
    (code_snippet_not_in_source), killing the best receipt. We now land on the
    FIRST occurrence's line instead of dropping it."""
    src = "    return vulnerabilities\n" * 5  # 5 identical lines → no unique span
    sf = SourceFile(path="scanner.py", text=src,
                    blob_url="https://github.com/foo/bar/blob/main/scanner.py", lines=5)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="quote", text="return vulnerabilities", anchor="returns nothing")
    cue = _ground_intent(intent, narration="Every check just returns nothing.",
                         bundle=bundle, source_text=src)
    assert cue is not None
    assert cue.cue.op == "highlight"
    assert cue.cue.target == "css=#LC1"  # first of the five identical lines


def test_pick_anchor_tolerates_whitespace_and_edge_punctuation() -> None:
    """The author's anchor often near-misses the narration by whitespace / edge
    punctuation (the 2nd-biggest historical drop, anchor_not_in_narration). The
    tolerant fallback recovers the REAL narration substring so the cue still
    fires instead of dropping."""
    from showrunner.episode_grounder import _pick_anchor
    from types import SimpleNamespace
    # double-spaced anchor → real (single-spaced) narration substring
    i = SimpleNamespace(anchor="five   step  pipeline", text="QZX")
    assert _pick_anchor(i, "it's a five step pipeline for nothing") == "five step pipeline"
    # trailing punctuation on the anchor
    i2 = SimpleNamespace(anchor="model names,", text="QZX")
    assert _pick_anchor(i2, "Those model names don't exist.") == "model names"
    # INTERNAL punctuation (2026-06-03): anchor with no quotes vs narration that
    # quotes part of the phrase — the returned anchor is a REAL narration slice.
    i_int = SimpleNamespace(anchor="under 2 minutes is aspirational", text="QZX")
    got = _pick_anchor(i_int, "One-command deploy is real; 'under 2 minutes' is aspirational marketing.")
    assert got is not None and got in "One-command deploy is real; 'under 2 minutes' is aspirational marketing."
    assert "aspirational" in got and "minutes" in got
    # hyphen folding: "self improving" matches "self-improving"
    i_hy = SimpleNamespace(anchor="self improving agent", text="QZX")
    assert _pick_anchor(i_hy, "they list a self-improving agent up top") == "self-improving agent"
    # genuine miss still drops (returns None)
    i3 = SimpleNamespace(anchor="completely absent phrase", text="alsogonezz")
    assert _pick_anchor(i3, "nothing here lines up at all") is None


def test_code_cue_multiline_quote_resolves_across_newline() -> None:
    """The host quotes a logical line as ONE phrase ('if not params: return
    vulnerabilities') but the file has it across two indented physical lines.
    A flat substring find() misses it (the #1 historical drop reason); the
    whitespace-normalized match recovers it, landing on the line where it
    STARTS."""
    src = (
        "def scan(params):\n"             # 1
        "    if not params:\n"            # 2
        "        return vulnerabilities\n" # 3
        "    return run_checks(params)\n"  # 4
    )
    sf = SourceFile(path="scanner.py", text=src,
                    blob_url="https://github.com/foo/bar/blob/main/scanner.py", lines=4)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="quote", text="if not params: return vulnerabilities",
                       anchor="does nothing without params")
    cue = _ground_intent(intent, narration="It does nothing without params.",
                         bundle=bundle, source_text=src)
    assert cue is not None
    assert cue.cue.target == "css=#LC2"  # the line where the quote STARTS


def _scene_with(intent: CueIntent, narration: str = "Let me open it and look.") -> _TScene:
    return _TScene(beat="code", narration=narration, cue_intents=(intent,))


def test_scene_target_url_exact_blob() -> None:
    """An inspect_link to a captured blob → that blob is the scene's target page
    (and its source is returned for in-file grounding)."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC,
                    blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="inspect_link", text="auth.py", anchor="open the auth file",
                       visit_link_url="https://github.com/foo/bar/blob/main/auth.py")
    url, src = _scene_target_url(_scene_with(intent), bundle)
    assert url == sf.blob_url
    assert src == _SAMPLE_SRC


def test_scene_target_url_path_fallback_no_url() -> None:
    """minerva fix: the author names a captured file with NO usable URL — path
    match still resolves it to the real blob_url (the file opens)."""
    sf = SourceFile(path="src/hooks/useTutorBrain.ts", text=_SAMPLE_SRC,
                    blob_url="https://github.com/anton-3/minerva/blob/main/src/hooks/useTutorBrain.ts",
                    lines=11)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="inspect_link", text="useTutorBrain.ts", anchor="open the brain hook",
                       visit_link_url="")
    url, src = _scene_target_url(_scene_with(intent), bundle)
    assert url == sf.blob_url and src == _SAMPLE_SRC


def test_scene_target_url_doc_keeps_plain_param() -> None:
    sf = SourceFile(path="docs/ARCHITECTURE.md", text="# Architecture\nGrand claims here\n",
                    blob_url="https://github.com/anton-3/minerva/blob/main/docs/ARCHITECTURE.md?plain=1",
                    lines=2)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="inspect_link", text="docs/ARCHITECTURE.md", anchor="open the doc",
                       visit_link_url="")
    url, _src = _scene_target_url(_scene_with(intent), bundle)
    assert url == sf.blob_url and url.endswith("?plain=1")


def test_scene_target_url_unknown_file_is_readme() -> None:
    """A reference matching NO captured file → no target (scene stays on the
    repo README); never invent a file."""
    sf = SourceFile(path="src/hooks/useTutorBrain.ts", text=_SAMPLE_SRC,
                    blob_url="https://github.com/anton-3/minerva/blob/main/src/hooks/useTutorBrain.ts",
                    lines=11)
    bundle = _bundle_with_source(sf)
    intent = CueIntent(kind="inspect_link", text="somethingElse.py", anchor="open it", visit_link_url="")
    url, src = _scene_target_url(_scene_with(intent), bundle)
    assert url is None and src is None


def test_scene_target_url_offhost_safe_url() -> None:
    bundle = _bundle_with_source()
    intent = CueIntent(kind="inspect_link", text="the demo", anchor="open the demo",
                       visit_link_url="https://demo.example.com/playground")
    url, src = _scene_target_url(_scene_with(intent), bundle)
    assert url == "https://demo.example.com/playground" and src is None


def test_code_scene_navigates_to_blob_at_cited_line_and_opens() -> None:
    """Content-driven: a code scene (entering on the repo README) NAVIGATES to
    the blob at the cited line, and its #LC cue lands on that line. The file
    ALWAYS opens — there is no dwell-drop."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC,
                    blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    scene = _TScene(
        beat="auth_code",
        narration="Let me open auth.py and look — def god_function takes four args and a prayer.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="auth.py", anchor="open auth.py", visit_link_url=sf.blob_url),
            CueIntent(kind="quote", text="def god_function(a, b, c, d)", anchor="def god_function"),
        ),
    )
    seg = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert seg is not None
    nav = next((c for c in seg.cues if c.cue.op == "navigate"), None)
    assert nav is not None and nav.cue.target == sf.blob_url + "#L7"   # god_function is line 7
    assert any((c.cue.target or "") == "css=#LC7" for c in seg.cues)   # in-file cue lands on it


def test_code_scene_already_on_blob_does_not_renavigate() -> None:
    """If we're already on the file (previous scene opened it), no re-navigate —
    the #LC cue scrolls within the page."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC,
                    blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    scene = _TScene(
        beat="auth_more",
        narration="Still in auth.py — def authenticate builds a token and just returns it, no checks.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="auth.py", anchor="auth.py", visit_link_url=sf.blob_url),
            CueIntent(kind="quote", text="def authenticate(user, password)", anchor="def authenticate"),
        ),
    )
    # current_page == the blob (ignoring #L / ?plain) → no navigate.
    seg = _ground_scene(scene, bundle, current_page=sf.blob_url + "#L6")
    assert seg is not None
    assert not any(c.cue.op == "navigate" for c in seg.cues)


def test_readme_scene_navigates_back_when_coming_from_a_blob() -> None:
    """The 'return to README' happens naturally: a README-referencing scene
    entered while on a blob navigates back to the repo page on its own."""
    anchors = (_RepoAnchor(id="readme-heading-01", kind="readme_heading",
                           label="Installation", selector="css=#installation"),)
    bundle = _bundle("Installation\npip install bar", anchors=anchors)
    scene = _TScene(
        beat="install",
        narration="Back on the README, the install section just says pip install bar and prays.",
        cue_intents=(CueIntent(kind="section", text="Installation", anchor="install section"),),
    )
    seg = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar/blob/main/auth.py#L6")
    assert seg is not None
    nav = next((c for c in seg.cues if c.cue.op == "navigate"), None)
    assert nav is not None and nav.cue.target == "https://github.com/foo/bar"


# ─── Issue 2 (2026-06-01): code-scene cues resolve to source, not README ────
from showrunner.browser_director import RepoAnchor as _RepoAnchor  # noqa: E402
from showrunner.episode_author import Scene as _Scene  # noqa: E402
from showrunner.episode_grounder import _ground_scene  # noqa: E402


def _code_bundle(src_text: str, blob_url: str, *, readme: str = "", anchors=()) -> EvidenceBundle:
    from showrunner.episode_capture import SourceFile
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        repo_map=RepoMap(owner="foo", name="bar", anchors=tuple(anchors)),
    )
    sf = SourceFile(path="config.lua", text=src_text, blob_url=blob_url, lines=src_text.count("\n") + 1)
    return EvidenceBundle(
        repo_url="https://github.com/foo/bar", snapshot=snap,
        readme_text=readme, outline=(), source_files=(sf,),
    )


def test_code_scene_cue_uses_line_anchor_not_readme_anchor() -> None:
    """THE 2026-06-01 fff regression, line-anchor edition: on a code scene that
    opened a blob, a quote whose text also matches a README heading anchor must
    ground to the SOURCE line element css=#LC<line> — NEVER css=#user-content-…
    (absent on the blob → action_failed). The blob OPEN is rewritten to #L<line>
    so GitHub scrolls/highlights/renders that line. `dir = '~/dev/fff.nvim',` is
    line 2 of src."""
    blob = "https://github.com/foo/bar/blob/main/config.lua"
    src = "return {\n  dir = '~/dev/fff.nvim',\n  follow_symlinks = true,\n}\n"
    # A README heading anchor that the cue text ("...fff.nvim...") could match.
    anchors = (_RepoAnchor(id="readme-heading-01", kind="readme_heading",
                           label="fff.nvim", selector="css=#user-content-fffnvim"),)
    bundle = _code_bundle(src, blob, readme="fff.nvim\nthe config", anchors=anchors)
    scene = _Scene(
        beat="code",
        narration="Open config.lua and let us actually read what this thing hardcodes, because the README sold a configurable setup and the dir path committed straight into the repo tells a very different story.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="config.lua", anchor="Open config.lua",
                      visit_link_url=blob),
            CueIntent(kind="quote", text="dir = '~/dev/fff.nvim',", anchor="the dir path"),
        ),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    ops = {(c.cue.op, c.cue.target or c.cue.value) for c in seg.cues}
    # The blob opens via navigate, rewritten to the cited line's #L fragment.
    assert ("navigate", blob + "#L2") in ops
    # The code quote points at the SOURCE line element, never the README anchor.
    assert ("highlight", "css=#LC2") in ops
    assert not any("user-content" in str(t) for _op, t in ops)


def test_code_scene_drops_cue_not_in_opened_source() -> None:
    """A code-scene cue whose snippet isn't in the OPENED file's source is
    DROPPED (no README degrade) — better no cursor than the wrong page."""
    blob = "https://github.com/foo/bar/blob/main/config.lua"
    bundle = _code_bundle("return {}\n", blob, readme="Installation\npip install bar")
    scene = _Scene(
        beat="code",
        narration=(
            "Open config.lua and walk through what it actually configures here, then "
            "note the install command the README promised, because this file is where "
            "that whole setup claim quietly lives or dies on contact."
        ),
        cue_intents=(
            CueIntent(kind="inspect_link", text="config.lua", anchor="Open config.lua",
                      visit_link_url=blob),
            CueIntent(kind="quote", text="pip install bar", anchor="install command"),
        ),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    # Only the navigate (+ forward return) survive; the README quote is dropped.
    assert not any("user-content" in str(c.cue.target or c.cue.value) for c in seg.cues)
    assert not any((c.cue.target or "") == "text=pip install bar" for c in seg.cues)
    assert any(c.cue.op == "navigate" for c in seg.cues)


def test_code_scene_with_content_cues_always_opens_the_file() -> None:
    """Content-driven (2026-06-01): a file with content cues referencing it is
    NEVER dropped — even a short scene navigates to the blob and keeps its #LC
    cue (no dwell guard). The cursor is on what's spoken, on the right page."""
    sf = SourceFile(path="auth.py", text=_SAMPLE_SRC,
                    blob_url="https://github.com/foo/bar/blob/main/auth.py", lines=11)
    bundle = _bundle_with_source(sf)
    scene = _TScene(
        beat="code",
        narration="Open auth.py and there it is — def god_function with four args and no handling.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="auth.py", anchor="Open auth.py", visit_link_url=sf.blob_url),
            CueIntent(kind="quote", text="def god_function(a, b, c, d)", anchor="def god_function"),
        ),
    )
    seg = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert seg is not None
    assert any(c.cue.op == "navigate" and (c.cue.target or "").startswith(sf.blob_url) for c in seg.cues)
    assert any((c.cue.target or "").startswith("css=#LC") for c in seg.cues)   # in-file cue kept


def test_code_scene_focuses_on_first_line_drops_other_lines() -> None:
    """GitHub scrolls a blob to a single #L<line> and only that line is
    guaranteed rendered in the virtualized DOM. So a code scene keeps the FIRST
    resolved code cue, rewrites the open to its line, and DROPS cues on other
    lines (multiple distinct lines → multiple scenes)."""
    blob = "https://github.com/foo/bar/blob/main/config.lua"
    # line 1: return {        line 2: a = 1        line 3: b = 2        line 4: }
    src = "return {\n  a = 1,\n  b = 2,\n}\n"
    bundle = _code_bundle(src, blob)
    scene = _Scene(
        beat="code",
        narration="Open config.lua and walk the values it ships with, because for all the configurability the docs promised, first a equals one, then b equals two, both hardcoded right into the file.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="config.lua", anchor="Open config.lua",
                      visit_link_url=blob),
            CueIntent(kind="quote", text="a = 1", anchor="a equals one"),
            CueIntent(kind="quote", text="b = 2", anchor="b equals two"),
        ),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    targets = [c.cue.target for c in seg.cues]
    # Open rewritten to the FIRST code cue's line (a = 1 is line 2).
    assert blob + "#L2" in targets
    # The primary line is pointed at; the secondary line (b = 2, line 3) dropped.
    assert "css=#LC2" in targets
    assert "css=#LC3" not in targets


def test_code_scene_keeps_two_cues_on_same_line() -> None:
    """Two cues resolving to the SAME line both survive — that line is the one
    GitHub renders, so a point + highlight on it are both valid."""
    blob = "https://github.com/foo/bar/blob/main/config.lua"
    src = "return {\n  dir = '~/dev/fff.nvim',\n}\n"
    bundle = _code_bundle(src, blob)
    scene = _Scene(
        beat="code",
        narration="Open config.lua and look closely at what it pretends to configure here, because the dir path is hardcoded and that dir value never changes no matter what the README claims about flexibility.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="config.lua", anchor="Open config.lua",
                      visit_link_url=blob),
            CueIntent(kind="quote", text="dir = '~/dev/fff.nvim',", anchor="The dir path"),
            CueIntent(kind="item", text="dir = '~/dev/fff.nvim',", anchor="that dir value"),
        ),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    lc_targets = [c.cue.target for c in seg.cues if (c.cue.target or "").startswith("css=#LC")]
    assert lc_targets == ["css=#LC2", "css=#LC2"]


def test_code_scene_section_cue_dropped_on_blob() -> None:
    """A `section` cue (README heading scroll) is meaningless on a blob page —
    dropped, never grounded to a #user-content anchor."""
    from showrunner.episode_grounder import _ground_intent
    src = "def authenticate(user):\n    return token\n"
    bundle = _code_bundle(src, "https://github.com/foo/bar/blob/main/config.lua")
    intent = CueIntent(kind="section", text="Installation", anchor="install section")
    cue = _ground_intent(intent, narration="Scroll to the install section.", bundle=bundle,
                         source_text=src)
    assert cue is None


# ─── File-tree references → row link element, not a fuzzy text span ─────────
from showrunner.browser_director import RepoFileTreeEntry as _RepoFileTreeEntry  # noqa: E402
from showrunner.episode_grounder import _file_tree_selector  # noqa: E402


def _file_tree_bundle(*entries):
    """entries: (name, kind) tuples → an EvidenceBundle whose repo_map.file_tree
    carries them (so the grounder can match cited file names)."""
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        repo_map=RepoMap(
            owner="foo", name="bar",
            file_tree=tuple(_RepoFileTreeEntry(name=n, kind=k) for n, k in entries),
        ),
    )
    return EvidenceBundle(repo_url="https://github.com/foo/bar", snapshot=snap,
                          readme_text="", outline=())


def test_file_tree_selector_file_targets_row_by_href_suffix() -> None:
    bundle = _file_tree_bundle(("AGENTS.md", "file"), ("packages", "dir"))
    sel = _file_tree_selector("AGENTS.md", bundle)
    # Kind-agnostic href-suffix match (works for /blob/ files AND /tree/ dirs).
    assert sel == 'css=tr.react-directory-row:has(a[href$="/AGENTS.md"])'


def test_file_tree_selector_dir_targets_row_by_href_suffix() -> None:
    bundle = _file_tree_bundle((".cursor", "dir"), ("AGENTS.md", "file"))
    sel = _file_tree_selector(".cursor", bundle)
    assert sel == 'css=tr.react-directory-row:has(a[href$="/.cursor"])'


def test_file_tree_selector_dir_misclassified_as_file_still_resolves() -> None:
    """2026-06-01 regression: directories (esp. dotfile dirs) arrive with
    kind='file' (.claude/.codex/JSTests/LayoutTests all did live), so a
    /blob/-constrained selector matched NOTHING → no_box, dead cursor. The
    href-suffix match is kind-agnostic, so a mis-classified dir still resolves."""
    bundle = _file_tree_bundle((".claude", "file"))  # WRONG kind on purpose
    sel = _file_tree_selector(".claude", bundle)
    assert sel == 'css=tr.react-directory-row:has(a[href$="/.claude"])'
    assert "/blob/" not in sel and "/tree/" not in sel


def test_file_tree_selector_none_when_not_in_tree() -> None:
    bundle = _file_tree_bundle(("AGENTS.md", "file"))
    assert _file_tree_selector("nonexistent.py", bundle) is None


def test_ground_intent_file_reference_uses_row_link_not_text_span() -> None:
    """THE 2026-06-01 file-tree no-op fix: a cue citing a file name grounds to
    the row's link element (real box), never a text= span that swallows the
    adjacent commit-message column ('AGENTS.md AGENTS.md:')."""
    bundle = _file_tree_bundle(("AGENTS.md", "file"))
    intent = CueIntent(kind="item", text="AGENTS.md", anchor="AGENTS.md")
    cue = _ground_intent(intent, narration="Look at AGENTS.md sitting in the root.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == 'css=tr.react-directory-row:has(a[href$="/AGENTS.md"])'
    assert not (cue.cue.target or "").startswith("text=")


# ─── Travel-lead on point/highlight cues (2026-06-01 timing fix) ────────────
from showrunner.episode_grounder import _EPISODE_POINT_CUE_LEAD_MS  # noqa: E402


def test_point_cue_gets_negative_travel_lead() -> None:
    """A grounded highlight/point cue fires EARLY by the cursor-travel lead so
    it arrives on the spoken word (negative lead_ms ~−900ms)."""
    bundle = _bundle("The hero claim is an agentic framework for everything.")
    scene = _Scene(
        beat="claim",
        narration="The pitch says agentic framework, and that's the whole bit.",
        cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    hl = [c for c in seg.cues if c.cue.op == "highlight"]
    assert hl and hl[0].cue.lead_ms == _EPISODE_POINT_CUE_LEAD_MS
    assert _EPISODE_POINT_CUE_LEAD_MS < 0


def test_section_scroll_cue_gets_larger_negative_lead() -> None:
    """2026-06-01: scroll_to_anchor moves the VIEWPORT, which must finish before
    the avatar names the section — so it gets a LARGER negative lead than a
    cursor point/highlight (fires earlier). Pins -1200ms (vs -900 for point)."""
    from showrunner.episode_grounder import (
        _EPISODE_SCROLL_CUE_LEAD_MS, _EPISODE_POINT_CUE_LEAD_MS,
    )
    anchors = (_RepoAnchor(id="readme-heading-01", kind="readme_heading",
                           label="Installation", selector="css=#installation"),)
    bundle = _bundle("Installation\npip install bar", anchors=anchors)
    scene = _Scene(
        beat="install",
        narration="Let's open the install section and see the steps it actually asks for.",
        cue_intents=(CueIntent(kind="section", text="Installation", anchor="install section"),),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    sc = [c for c in seg.cues if c.cue.op == "scroll_to_anchor"]
    assert sc and sc[0].cue.lead_ms == _EPISODE_SCROLL_CUE_LEAD_MS == -1200
    assert _EPISODE_SCROLL_CUE_LEAD_MS < _EPISODE_POINT_CUE_LEAD_MS  # scroll fires earlier


# ─── Deterministic ≤50 spoken-word cap (2026-06-01 backstop) ────────────────
from showrunner.episode_grounder import (  # noqa: E402
    _trim_narration_to_cap,
    _spoken_word_count,
    _within_caps,
    MAX_SEGMENT_SPOKEN_WORDS,
)


def test_spoken_word_count_excludes_voice_tags() -> None:
    assert _spoken_word_count("[deadpan] two words here") == 3   # tag excluded


def test_word_cap_truncates_long_scene_under_26s() -> None:
    """A 50+ word scene that's still UNDER the 26s seconds-cap (so the old
    seconds-only trim never fired) is now truncated to ≤50 words."""
    n = (
        "This README opens with a glossy feature grid and twelve checkboxes of vendors. "
        "The architecture section is one line of marketing copy that explains nothing here. "
        "The install steps assume nine services already running on your machine somehow. "
        "But the real tell is the demo gif looping a fake terminal forever."
    )
    assert _spoken_word_count(n) > MAX_SEGMENT_SPOKEN_WORDS
    out = _trim_narration_to_cap(n, cues=())
    assert _spoken_word_count(out) <= MAX_SEGMENT_SPOKEN_WORDS
    assert _within_caps(out)
    assert "fake terminal" in out                      # last-sentence punchline kept


def test_word_cap_protects_verdict_score_closer() -> None:
    v = (
        "Real ambition buried under marketing noise and a config maze nobody asked for here. "
        "The pipeline diagram is four words of Chinese and a prayer to the demo gods. "
        "Twelve vendors, zero of them documented past a name in a checkbox list somewhere. "
        "Cute storefront, hollow repo. 38 out of 100."
    )
    out = _trim_narration_to_cap(v, cues=())
    assert _spoken_word_count(out) <= MAX_SEGMENT_SPOKEN_WORDS
    assert "38 out of 100" in out                      # score-closer survives


def test_word_cap_protects_cue_anchored_sentence_over_uncued() -> None:
    """When trimming for the word cap, an UN-cued filler sentence is dropped
    before a cue-anchored one (so cues aren't orphaned)."""
    from showrunner.segment_plan import SegmentCue
    from showrunner.cues import BrowserCue
    n = (
        "Just some throat-clearing filler that points at absolutely nothing on the page here. "
        "More meandering preamble that also carries no cursor cue whatsoever, padding the runtime. "
        "Yet another whole sentence of pure filler that names nothing and goes absolutely nowhere fast. "
        "The hero line promises a faster way to do everything at once with zero effort."
    )
    assert _spoken_word_count(n) > MAX_SEGMENT_SPOKEN_WORDS   # must exceed the cap to trigger a trim
    # a cue anchored only in the LAST sentence
    cues = (SegmentCue(anchor="faster way", cue=BrowserCue(op="point", target="text=faster way")),)
    out = _trim_narration_to_cap(n, cues=cues)
    assert _spoken_word_count(out) <= MAX_SEGMENT_SPOKEN_WORDS
    assert "faster way" in out                          # cue-anchored sentence protected


def test_section_falls_back_to_text_scroll_when_not_in_outline() -> None:
    """2026-06-01: a named section absent from the captured outline/anchors but
    present on the page grounds to a by-TEXT scroll_to_anchor instead of being
    dropped (section_not_in_outline). Every named section moves the camera."""
    # No anchors, no outline — but the README contains the heading text.
    bundle = _bundle("Why Easy Vibe\nThe motivation section nobody asked for.")
    scene = _Scene(
        beat="why",
        narration="Then there's the Why Easy Vibe section, pure motivational filler.",
        cue_intents=(CueIntent(kind="section", text="Why Easy Vibe", anchor="Why Easy Vibe section"),),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    sc = [c for c in seg.cues if c.cue.op == "scroll_to_anchor"]
    assert sc, "named section must still scroll (by text) rather than drop"
    assert (sc[0].cue.value or "").startswith("text=")
    assert "Why Easy Vibe" in (sc[0].cue.value or "")


def test_verdict_trim_protects_cue_anchored_middle_sentence() -> None:
    """2026-06-01 regression: the 44-word trimmer's verdict strategy dropped
    cue-anchored MIDDLE sentences. It must drop UNcued filler first and keep the
    sentence a cursor cue is anchored to (so the cue isn't orphaned)."""
    from showrunner.episode_grounder import _trim_narration_to_cap
    from showrunner.segment_plan import SegmentCue
    from showrunner.cues import BrowserCue
    narration = (
        "This repo opens with a glossy hero and a wall of marketing nobody verified at all. "       # uncued filler
        "Pure throat-clearing padding that names nothing on the page and just runs the clock down. "  # uncued filler
        "The frontend numbering jumps straight from two to four with no three anywhere. "             # CUED
        "Cute storefront, hollow repo. 38 out of 100."                                                # score closer
    )
    cues = (SegmentCue(anchor="frontend numbering jumps", cue=BrowserCue(op="point", target="text=frontend numbering")),)
    out = _trim_narration_to_cap(narration, cues=cues)
    assert "38 out of 100" in out                       # score closer protected
    assert "frontend numbering jumps" in out.lower()    # cued middle sentence protected
    assert _spoken_word_count(out) <= MAX_SEGMENT_SPOKEN_WORDS


def test_duplicate_op_target_cue_is_deduped() -> None:
    """2026-06-01: naming the same link twice grounds to two identical point
    cues — the cursor re-points at a thing it's already on (twitchy). Keep the
    first, drop the duplicate."""
    outline = (OutlineEntry(order=0, kind="link", text="playcanvas/engine",
                            selector='css=a[href$="/playcanvas/engine"]', y_offset=0.0),)
    bundle = _bundle("See playcanvas/engine, the playcanvas/engine repo again.", outline=outline)
    scene = _Scene(
        beat="ecosystem",
        narration="First playcanvas/engine powers it, and later playcanvas/engine shows up once more.",
        cue_intents=(
            CueIntent(kind="link", text="playcanvas/engine", anchor="First playcanvas/engine"),
            CueIntent(kind="link", text="playcanvas/engine", anchor="later playcanvas/engine"),
        ),
    )
    seg = _ground_scene(scene, bundle)
    assert seg is not None
    pts = [c for c in seg.cues if c.cue.target == 'css=a[href$="/playcanvas/engine"]']
    assert len(pts) == 1, f"duplicate same-target cue must be deduped, got {len(pts)}"


def test_code_scene_opens_file_named_by_path_even_if_no_quote_matches() -> None:
    """(1) 2026-06-01 marquee fix: the open must NOT be gated on a quote matching
    the source. A scene that NAMES a captured file (path cited as an item) and
    quotes elided/non-verbatim code still NAVIGATES to that blob — opening it is
    what makes any matchable lines groundable."""
    sf = SourceFile(path="web/service/inbound.go", text=_SAMPLE_SRC,
                    blob_url="https://github.com/m/3x-ui/blob/main/web/service/inbound.go", lines=11)
    bundle = _bundle_with_source(sf)
    scene = _TScene(
        beat="code_quality",
        narration="Look at web/service/inbound.go — the inbound handler is a mess of jwt cookie flags.",
        cue_intents=(
            # cited as a path (not in source as a quote) — and elided/non-verbatim code
            CueIntent(kind="item", text="web/service/inbound.go", anchor="web/service/inbound.go"),
            CueIntent(kind="item", text="jwtToken=; Secure; SameSite=None", anchor="jwt cookie flags"),
        ),
    )
    seg = _ground_scene(scene, bundle, current_page="https://github.com/m/3x-ui")
    assert seg is not None
    nav = next((c for c in seg.cues if c.cue.op == "navigate"), None)
    assert nav is not None and nav.cue.target.startswith(sf.blob_url)   # the file OPENS



def test_point_at_link_to_current_page_is_dropped() -> None:
    """(2) 2026-06-01: a point/highlight whose target is a link to the page we're
    already on (the pick/previous beat clicked it) is a no-op — drop it. Catches
    the click BPB → point BPB (3230ms) double-point the (op,target) dedup misses."""
    repo = "https://github.com/bia-pain-bache/BPB-Worker-Panel"
    outline = (OutlineEntry(order=0, kind="link", text="BPB-Worker-Panel",
                            selector='css=a[href$="/bia-pain-bache/BPB-Worker-Panel"]', y_offset=0.0),)
    bundle = _bundle("See BPB-Worker-Panel here.", outline=outline)
    scene = _TScene(
        beat="claim",
        narration="BPB-Worker-Panel is the repo, a Cloudflare worker panel for proxy configs.",
        cue_intents=(CueIntent(kind="link", text="BPB-Worker-Panel", anchor="BPB-Worker-Panel is the repo"),),
    )
    # We're already ON the repo (the pick navigated here).
    seg = _ground_scene(scene, bundle, current_page=repo)
    assert seg is not None
    assert not any(
        (c.cue.target or "") == 'css=a[href$="/bia-pain-bache/BPB-Worker-Panel"]' for c in seg.cues
    ), "point at a link to the current page must be dropped"


def test_point_at_link_to_other_page_is_kept() -> None:
    """A point at a link to a DIFFERENT page (a real outbound link) is kept."""
    bundle = _bundle("See the docs at the demo site.",
                     outline=(OutlineEntry(order=0, kind="link", text="demo site",
                                           selector='css=a[href="https://demo.example.com/"]', y_offset=0.0),))
    scene = _TScene(beat="links", narration="There's a demo site linked right here in the intro.",
                    cue_intents=(CueIntent(kind="link", text="demo site", anchor="demo site linked"),))
    seg = _ground_scene(scene, bundle, current_page="https://github.com/foo/bar")
    assert seg is not None
    assert any((c.cue.target or "") == 'css=a[href="https://demo.example.com/"]' for c in seg.cues)


def test_voice_tag_opening_does_not_reject_off_readme_scene() -> None:
    """2026-06-01 systematic-drop fix: a code scene whose narration OPENS with a
    mandatory [voice tag] must still ground + navigate. The nav anchor is taken
    from the TAG-STRIPPED narration, so compile_segment (which resolves anchors
    against stripped alignment text) can find it — otherwise the whole scene was
    rejected and every off-README/code dive silently dropped before serving."""
    sf = SourceFile(path="src/preload/index.ts", text=_SAMPLE_SRC,
                    blob_url="https://github.com/stablyai/orca/blob/main/src/preload/index.ts", lines=11)
    bundle = _bundle_with_source(sf)
    scene = _TScene(
        beat="preload_bridge",
        narration="[curious] The preload bridge is huge — def god_function is a giant pile of IPC wiring.",
        cue_intents=(
            CueIntent(kind="inspect_link", text="src/preload/index.ts", anchor="preload bridge",
                      visit_link_url=sf.blob_url),
            CueIntent(kind="quote", text="def god_function(a, b, c, d)", anchor="def god_function"),
        ),
    )
    seg = _ground_scene(scene, bundle, current_page="https://github.com/stablyai/orca")
    assert seg is not None, "a voice-tag-opening code scene must NOT be rejected"
    assert any(c.cue.op == "navigate" and (c.cue.target or "").startswith(sf.blob_url) for c in seg.cues)
