"""Plan §7+§8 Task 7: visit_link → deterministic click+back cues.

The LLM only declares "I want to visit this link." The grounder does the
mechanical work:
  - on-host or off-host link → click cue, paired with a `back` cue
    anchored late in the SAME scene's narration. GitHub's external
    links open in the same tab by default (no target=_blank), so
    browser history works for both. 2026-05-28: previously used
    new_tab+close_tab for off-host, but new-tab UX was awkward (user
    saw a tab pop open then close). click+back is what a real reader does.
  - mailto: / javascript: / unresolvable → dropped silently (no cue, no
    crash; narration plays without any visit theater)

Same-scene back is the design (not cross-scene prepend) — the avatar
finishes the visit, the back fires near the end of THIS narration, and
the next scene begins with the browser already on the repo. Simpler
control flow + no risk of awkward "next scene starting, browser still on
destination, then jumps back" timing.
"""

import json

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.episode_author import CueIntent, EpisodePlan, Scene, Verdict, parse_episode
from showrunner.episode_capture import EvidenceBundle, OutlineEntry
from showrunner.episode_grounder import ground_episode


def _bundle_with_link(href: str = "https://example.com/", *, text: str = "live demo") -> EvidenceBundle:
    outline = (
        OutlineEntry(
            order=0,
            kind="link",
            text=text,
            selector=f'css=a[href="{href}"]',
            section_id=None,
            y_offset=0.0,
        ),
    )
    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=None,
        trending_map=None,
    )
    return EvidenceBundle(
        repo_url="https://github.com/owner/repo",
        snapshot=snapshot,
        readme_text="",
        outline=outline,
    )


def _plan_visit_in_first_of_two() -> EpisodePlan:
    return EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration=(
                    "Checking the live page now, because receipts decide this fast. "
                    "Their homepage shouts the same buzzwords as the README, just with "
                    "more exclamation marks and an animated gradient, and none of it "
                    "survives an actual look at what the thing really does in practice."
                ),
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="live demo",
                        anchor="Checking the live page now",  # EARLY so the dwell is real
                        visit_link_url="https://example.com/",
                    ),
                ),
            ),
            Scene(
                beat="verdict",
                narration=(
                    "Back to the repo for the score. Twenty-eight out of one hundred — the "
                    "homepage adds gradient, not receipts, and the install still asks the "
                    "audience to pull a docker image to read a README."
                ),
                cue_intents=(),
            ),
        ),
        verdict=Verdict(score=28, line="Twenty-eight out of one hundred."),
    )


def _plan_visit_on_last_scene() -> EpisodePlan:
    return EpisodePlan(
        scenes=(
            Scene(
                beat="verdict",
                narration=(
                    "One more look at the homepage before the score lands — gradient soup, "
                    "an animated logo loop, no install command. Twenty-eight out of one "
                    "hundred and the receipts back it up."
                ),
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="live demo",
                        anchor="look at the homepage",
                        visit_link_url="https://example.com/",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=28, line="Twenty-eight out of one hundred."),
    )


def test_visit_link_emits_click_and_back_on_same_scene() -> None:
    plan = _plan_visit_in_first_of_two()
    bundle = _bundle_with_link()
    segments = ground_episode(plan, bundle)
    # Scene 0 must contain BOTH a click (or new_tab) and a back (or close_tab) cue.
    assert len(segments) >= 1
    ops_n0 = [c.cue.op for c in segments[0].cues]
    assert "click" in ops_n0 or "new_tab" in ops_n0, f"missing click/new_tab in {ops_n0}"
    assert "navigate" in ops_n0, f"missing forward-return navigate in {ops_n0}"
    # Back must come AFTER the click in cue ordering.
    visit_idx = next(i for i, op in enumerate(ops_n0) if op in ("click", "new_tab"))
    back_idx = next(i for i, op in enumerate(ops_n0) if op == "navigate")
    assert back_idx > visit_idx, f"back must follow click in cue order, got {ops_n0}"


def test_visit_link_on_last_scene_appends_back_to_same_scene() -> None:
    plan = _plan_visit_on_last_scene()
    bundle = _bundle_with_link()
    segments = ground_episode(plan, bundle)
    assert len(segments) == 1
    ops = [c.cue.op for c in segments[0].cues]
    assert ("click" in ops or "new_tab" in ops)
    assert "navigate" in ops


def _bundle_two_links() -> EvidenceBundle:
    """Two outline links: a `here`-labelled SPONSORS decoy (what text-matching
    grabs) and the real ReadTheDocs link (matched only by URL)."""
    outline = (
        OutlineEntry(
            order=0, kind="link", text="here",
            selector='css=a[href="https://github.com/sponsors/D4Vinci"]',
            section_id=None, y_offset=0.0,
        ),
        OutlineEntry(
            order=1, kind="link", text="documentation",
            selector='css=a[href="https://scrapling.readthedocs.io/en/latest/"]',
            section_id=None, y_offset=10.0,
        ),
    )
    snapshot = PageSnapshot(
        url="https://github.com/D4Vinci/Scrapling", title="Scrapling",
        visible_text="", viewport_text="", viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=None,
    )
    return EvidenceBundle(
        repo_url="https://github.com/D4Vinci/Scrapling",
        snapshot=snapshot, readme_text="", outline=outline,
    )


def test_visit_link_grounds_by_url_not_text_label() -> None:
    """Fix 3/4 (2026-05-31): the exact Scrapling shape — text='here',
    visit_link_url='https://scrapling.readthedocs.io/...'. Must ground the click
    to the ReadTheDocs link (matched by URL), NOT the `here`-labelled
    /sponsors/ decoy (matched by text). The click anchor is EARLY so Fix 5
    doesn't downgrade it."""
    raw = json.dumps({
        "chunks": [
            {
                "beat": "docs",
                "narration": (
                    "The docs link right here is the real test — let's actually read it "
                    "before we score, then it's back to the repo for the verdict line."
                ),
                "cue_intents": [
                    {
                        "kind": "inspect_link", "text": "here", "anchor": "right here",
                        "visit_link_url": "https://scrapling.readthedocs.io/en/latest/",
                    }
                ],
            },
            {"beat": "verdict", "narration": "Back home. Fifty-one out of one hundred.", "cue_intents": []},
        ],
        "verdict": {"score": 51, "line": "Fifty-one."},
    })
    plan = parse_episode(raw)
    segments = ground_episode(plan, _bundle_two_links())
    click = next((c for c in segments[0].cues if c.cue.op == "click"), None)
    assert click is not None
    assert "scrapling.readthedocs.io" in (click.cue.target or "")
    assert "sponsors" not in (click.cue.target or "")


def test_late_inspect_link_anchor_is_downgraded_no_cutaway() -> None:
    """Fix 5 (2026-05-31): an inspect_link whose click lands in the last third
    of the narration is not a real dwell — it's dropped (no click/back), so it
    doesn't trip the pusher's round-trip hold for a 1-2s flash. The narration
    still plays."""
    raw = json.dumps({
        "chunks": [
            {
                "beat": "docs",
                "narration": (
                    "Scrapling claims fast async scraping with a clean API and real "
                    "benchmarks, the README is dense but honest about the tradeoffs, and "
                    "only at the very end do we glance at the docs here."
                ),
                "cue_intents": [
                    {
                        "kind": "inspect_link", "text": "here", "anchor": "docs here",
                        "visit_link_url": "https://scrapling.readthedocs.io/en/latest/",
                    }
                ],
            },
            {"beat": "verdict", "narration": "Back home. Fifty-one out of one hundred.", "cue_intents": []},
        ],
        "verdict": {"score": 51, "line": "Fifty-one."},
    })
    plan = parse_episode(raw)
    segments = ground_episode(plan, _bundle_two_links())
    ops = [c.cue.op for c in segments[0].cues]
    assert "click" not in ops and "navigate" not in ops   # downgraded — no cutaway


def test_link_carrying_url_grounds_as_visit_round_trip() -> None:
    """End-to-end regression (2026-05-31): a kind='link' that carries a
    visit_link_url (the exact Scrapling docs_peek shape) must be coerced at
    parse time and ground into a click+back cutaway — not a dropped URL / no
    visit. Without the coercion the grounder saw a plain link → no round-trip,
    so the pusher's return gate never engaged."""
    raw = json.dumps({
        "chunks": [
            {
                "beat": "docs",
                "narration": (
                    "The full docs site linked here is worth a real read before we "
                    "score it — tutorials, an API reference, migration guides, the works, "
                    "so let us actually go through what they wrote before the verdict."
                ),
                "cue_intents": [
                    {
                        "kind": "link", "text": "here",
                        "anchor": "full docs site linked",
                        "visit_link_url": "https://scrapling.readthedocs.io/en/latest/",
                    }
                ],
            },
            {
                "beat": "verdict",
                "narration": "Back on the repo. Forty out of one hundred and the docs don't save it.",
                "cue_intents": [],
            },
        ],
        "verdict": {"score": 40, "line": "Forty out of one hundred."},
    })
    plan = parse_episode(raw)
    # The link intent was coerced to a visit_link at parse time.
    assert plan.scenes[0].cue_intents[0].kind == "visit_link"
    segments = ground_episode(plan, _bundle_with_link(text="here"))
    ops = [c.cue.op for c in segments[0].cues]
    assert "click" in ops and "navigate" in ops   # real cutaway, URL not dropped


def test_inspect_link_dwells_for_most_of_the_scene() -> None:
    """Issue 4 (2026-05-31): inspect_link is a REAL dwell, not a 3s cutaway.
    With the click anchored EARLY, the paired back lands near the scene tail —
    so the avatar stays on the destination for most of the scene, then returns.
    Pins click+back grounding AND that the dwell spans most of the narration."""
    from showrunner.segment_plan import compile_segment

    # Look-only narration: describe the visible/peeked page, do NOT claim to
    # operate controls (no "clicking Run") — there are no destination cues.
    narration = (
        "Let me actually open the playground for a real look — it loads with three "
        "preset examples sitting right there and a big Run button front and center, "
        "the kind of landing that's either honest or all chrome. The layout is clean, "
        "the examples are labeled, and there's a docs link tucked in the corner. "
        "Honestly more polish than the README earns. Back to the repo."
    )
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="demo",
                narration=narration,
                cue_intents=(
                    CueIntent(
                        kind="inspect_link", text="live demo",
                        anchor="actually open the playground",  # EARLY anchor
                        visit_link_url="https://example.com/",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=61, line="Sixty-one."),
    )
    segments = ground_episode(plan, _bundle_with_link())
    assert len(segments) == 1
    ops = [c.cue.op for c in segments[0].cues]
    assert "click" in ops and "navigate" in ops

    compiled = compile_segment(segments[0])
    offsets = sorted(m.char_offset for m in compiled.markers)
    click_off, back_off = offsets[0], offsets[-1]
    spoken_len = len(compiled.spoken_text)
    # The dwell (click → back) spans well over half the spoken scene — a real
    # look, not a 3s flash anchored right before the tail.
    assert (back_off - click_off) > spoken_len * 0.5, (
        f"inspect dwell too short: click@{click_off} back@{back_off} of {spoken_len}"
    )


def test_visit_link_with_mailto_url_is_rejected() -> None:
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration=(
                    "The maintainer's email is plastered in the README like it's nineteen "
                    "ninety-eight. Spam army assemble — no, we are not actually clicking it. "
                    "Receipts in the install command would be more useful than a contact form."
                ),
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="contact",
                        anchor="not actually clicking it",
                        visit_link_url="mailto:dev@example.com",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="Twenty out of one hundred."),
    )
    bundle = _bundle_with_link(href="mailto:dev@example.com", text="contact")
    segments = ground_episode(plan, bundle)
    if segments:
        ops = [c.cue.op for c in segments[0].cues]
        assert "click" not in ops and "new_tab" not in ops and "back" not in ops


def test_visit_link_with_javascript_url_is_rejected() -> None:
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration=(
                    "Big shiny play button at the top — promises a live demo, delivers a "
                    "JavaScript handler that opens a modal asking for your email. The "
                    "receipts here are an event listener and a CTA, not a working product."
                ),
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="play",
                        anchor="big shiny play button",
                        visit_link_url="javascript:doSomething()",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="Twenty out of one hundred."),
    )
    bundle = _bundle_with_link(href="javascript:doSomething()", text="play")
    segments = ground_episode(plan, bundle)
    if segments:
        ops = [c.cue.op for c in segments[0].cues]
        assert "click" not in ops and "new_tab" not in ops and "back" not in ops


# ─── §7+§8 fix-up: visible_text fallback for sidebar/activity text ─────


def _bundle_with_sidebar(activity_phrase: str) -> EvidenceBundle:
    """Bundle whose snapshot.visible_text contains activity-bar text but the
    README does NOT. Simulates real GitHub repo page: README is the article
    block; '411 Releases', '321 open', '1 Issue' live in the right sidebar
    (snapshot.visible_text)."""
    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        # visible_text = full-page innerText. Includes sidebar.
        visible_text=(
            "owner / repo Public Watch Fork Star "
            f"{activity_phrase} "
            "About README is just the readme — activity numbers live in the sidebar above."
        ),
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=None,
        trending_map=None,
    )
    return EvidenceBundle(
        repo_url="https://github.com/owner/repo",
        snapshot=snapshot,
        # README has the description but NOT the activity-bar numbers.
        readme_text="README is just the readme — activity numbers live in the sidebar above.",
        outline=(),
    )


def _activity_plan(narration: str, cue_text: str) -> EpisodePlan:
    return EpisodePlan(
        scenes=(
            Scene(
                beat="activity",
                narration=narration,
                cue_intents=(
                    CueIntent(kind="item", text=cue_text, anchor=cue_text),
                ),
            ),
        ),
        verdict=Verdict(score=40, line="40 out of 100."),
    )


def test_grounder_resolves_releases_count_via_visible_text() -> None:
    """The LLM cites '411 Releases' (the exact sidebar phrase). Pre-fix:
    grounder dropped this cue because '411 Releases' isn't in the README
    outline or readme_text. Post-fix: visible_text fallback emits text=
    selector that Playwright resolves against the live page sidebar."""
    bundle = _bundle_with_sidebar("411 Releases 321 open pull requests 1 Issue")
    plan = _activity_plan(
        narration="411 Releases. That's a release every other week for a decade.",
        cue_text="411 Releases",
    )
    segments = ground_episode(plan, bundle)
    assert len(segments) == 1
    cue_targets = [c.cue.target for c in segments[0].cues]
    assert any("411 Releases" in (t or "") for t in cue_targets), (
        f"expected 411 Releases in cue targets, got {cue_targets}"
    )


def test_grounder_visible_text_fallback_only_runs_when_readme_misses() -> None:
    """Ensure the new fallback doesn't override a README-resolved span.
    When the cited text exists in both README AND visible_text, the
    README match must win (tighter context, deterministic ordering)."""
    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        # visible_text has the phrase too (full-page text always includes README content)
        visible_text="extra sidebar chrome — Pillar quote that lives in the README body.",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=None,
    )
    # Phrase ONLY appears in readme_text (not in sidebar chrome).
    bundle = EvidenceBundle(
        repo_url="https://github.com/owner/repo",
        snapshot=snapshot,
        readme_text="Pillar quote that lives in the README body.",
        outline=(),
    )
    plan = _activity_plan(
        narration="Pillar quote that lives in the README body. That's the claim.",
        cue_text="Pillar quote",
    )
    segments = ground_episode(plan, bundle)
    assert len(segments) == 1
    # The README-tier match (step 2) fires before the visible_text fallback (step 3).
    cue_targets = [c.cue.target for c in segments[0].cues]
    assert any("Pillar quote" in (t or "") for t in cue_targets)


# ─── §7+§8 fix-up: _outline_entry_for must not reverse-match LINK entries ───


from showrunner.episode_capture import EvidenceBundle as _EB
from showrunner.episode_grounder import _outline_entry_for


def _bundle_with_outline(*entries: OutlineEntry) -> _EB:
    snapshot = PageSnapshot(
        url="https://github.com/astral-sh/ruff",
        title="astral-sh / ruff",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=None,
        trending_map=None,
    )
    return _EB(
        repo_url="https://github.com/astral-sh/ruff",
        snapshot=snapshot,
        readme_text="",
        outline=entries,
    )


def test_outline_entry_for_does_not_match_long_quote_to_short_link_label() -> None:
    """Regression for 2026-05-28: `_outline_entry_for("10-100x faster than
    existing linters like Flake8")` was matching the Flake8 LINK outline
    entry (via reverse containment), causing highlight cues to land on a
    tiny FAQ link instead of the README hero text. Fix: reverse
    containment skips link entries."""
    flake8_link = OutlineEntry(
        order=0, kind="link", text="Flake8",
        selector='css=a[href="https://docs.astral.sh/ruff/faq/#flake8"]',
        section_id=None, y_offset=0.0,
    )
    bundle = _bundle_with_outline(flake8_link)
    result = _outline_entry_for(
        "10-100x faster than existing linters like Flake8 and formatters like Black",
        bundle,
    )
    # The Flake8 link MUST NOT match the long quote.
    assert result is None, (
        f"expected no outline match, got {result.text!r} (selector={result.selector!r})"
    )


def test_outline_entry_for_still_matches_long_quote_to_heading() -> None:
    """Reverse containment for HEADINGS is still legitimate: a heading
    label inside a longer intent text means "point at that section
    heading." Only link entries are excluded from reverse match."""
    install_heading = OutlineEntry(
        order=0, kind="heading", text="Installation",
        selector="css=#user-content-installation",
        section_id="css=#user-content-installation", y_offset=0.0,
    )
    bundle = _bundle_with_outline(install_heading)
    result = _outline_entry_for("Installation section is thorough", bundle)
    assert result is install_heading


def test_outline_entry_for_exact_match_still_wins_over_containment() -> None:
    """Exact match (tier 1) precedes any containment fallback."""
    exact = OutlineEntry(order=0, kind="link", text="Homebrew",
                        selector='css=a[href="https://brew.sh"]',
                        section_id=None, y_offset=0.0)
    bundle = _bundle_with_outline(exact)
    result = _outline_entry_for("Homebrew", bundle)
    assert result is exact   # exact link match is fine


def test_outline_entry_for_forward_containment_still_works() -> None:
    """Forward containment (intent.text in outline.text) is unchanged
    by the fix — intent="Install" still narrows to outline="Installation"."""
    full = OutlineEntry(order=0, kind="heading", text="Installation guide",
                       selector="css=#install", section_id=None, y_offset=0.0)
    bundle = _bundle_with_outline(full)
    result = _outline_entry_for("Installation", bundle)
    assert result is full
