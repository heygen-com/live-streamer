import pytest

from showrunner.episode_author import CueIntent, EpisodePlan, Scene, Verdict


def test_dataclasses_construct_and_expose_fields() -> None:
    intent = CueIntent(kind="quote", text="pip install bar", anchor="install command")
    scene = Scene(beat="install", narration="Install is one line.", cue_intents=(intent,))
    verdict = Verdict(score=32, line="Needs receipts.")
    plan = EpisodePlan(scenes=(scene,), verdict=verdict, raw_response="{}")

    assert plan.scenes[0].beat == "install"
    assert plan.scenes[0].cue_intents[0].kind == "quote"
    assert plan.scenes[0].cue_intents[0].anchor == "install command"
    assert plan.verdict.score == 32
    assert plan.verdict.line == "Needs receipts."
    assert plan.raw_response == "{}"


def test_cue_intent_anchor_defaults_empty() -> None:
    intent = CueIntent(kind="item", text="docs folder")
    assert intent.anchor == ""


# ─── Task 2: parse_episode ──────────────────────────────────────────────────

import json  # noqa: E402

from showrunner.episode_author import EpisodeAuthorError, parse_episode  # noqa: E402


def _good_payload() -> dict:
    return {
        "chunks": [
            {
                "beat": "claim",
                "narration": "The pitch promises an agentic framework. Let's see receipts.",
                "cue_intents": [
                    {"kind": "quote", "text": "agentic framework", "anchor": "agentic framework"},
                ],
            },
            {
                "beat": "install",
                "narration": "Install is one line, with expected output right under it.",
                "cue_intents": [
                    {"kind": "section", "text": "Installation"},
                    {"kind": "quote", "text": "pip install bar", "anchor": "one line"},
                ],
            },
        ],
        "verdict": {"score": 38, "line": "README wearing a blazer."},
    }


def test_parse_episode_parses_plain_json() -> None:
    plan = parse_episode(json.dumps(_good_payload()))
    assert [s.beat for s in plan.scenes] == ["claim", "install"]
    assert plan.scenes[1].cue_intents[0].kind == "section"
    assert plan.scenes[1].cue_intents[0].anchor == ""  # not supplied → empty
    assert plan.verdict.score == 38
    assert plan.verdict.line == "README wearing a blazer."


def test_parse_episode_strips_json_fence() -> None:
    fenced = "```json\n" + json.dumps(_good_payload()) + "\n```"
    plan = parse_episode(fenced)
    assert len(plan.scenes) == 2


def test_parse_episode_tolerates_trailing_hallucination() -> None:
    raw = json.dumps(_good_payload()) + '\n,"stray":true}'
    plan = parse_episode(raw)  # raw_decode parses the valid prefix
    assert plan.verdict.score == 38


def test_parse_episode_skips_bad_cue_intents_keeps_scene() -> None:
    payload = _good_payload()
    payload["chunks"][0]["cue_intents"] = [
        {"kind": "bogus", "text": "x"},      # bad kind → skipped
        {"kind": "quote", "text": ""},       # empty text → skipped
        {"kind": "item", "text": "docs"},    # kept
    ]
    plan = parse_episode(json.dumps(payload))
    assert [c.kind for c in plan.scenes[0].cue_intents] == ["item"]


def test_parse_episode_skips_chunk_without_narration() -> None:
    payload = _good_payload()
    payload["chunks"].insert(0, {"beat": "x", "cue_intents": []})  # no narration → dropped
    plan = parse_episode(json.dumps(payload))
    assert [s.beat for s in plan.scenes] == ["claim", "install"]


def test_parse_episode_clamps_score() -> None:
    payload = _good_payload()
    payload["verdict"]["score"] = 250
    assert parse_episode(json.dumps(payload)).verdict.score == 100
    payload["verdict"]["score"] = -10
    assert parse_episode(json.dumps(payload)).verdict.score == 0
    payload["verdict"]["score"] = "47"  # string digit tolerated
    assert parse_episode(json.dumps(payload)).verdict.score == 47


def test_parse_episode_raises_on_non_json() -> None:
    with pytest.raises(EpisodeAuthorError):
        parse_episode("not json at all")


def test_parse_episode_raises_when_no_usable_scenes() -> None:
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps({"chunks": [], "verdict": {"score": 1, "line": "x"}}))


def test_parse_episode_raises_on_missing_verdict() -> None:
    payload = _good_payload()
    del payload["verdict"]
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps(payload))


def test_parse_episode_raises_when_verdict_present_but_score_unusable() -> None:
    """Contract: a verdict object with a valid line but a MISSING or
    non-numeric score still discards the episode (→ reactive fallback). The
    score is the show's orderable signal; an incomplete verdict is not aired.
    (If live runs show the model botching only the score FORMAT, revisit with
    a precise numeric extraction — not a fabricated default.)"""
    missing = _good_payload()
    del missing["verdict"]["score"]  # line present, score absent
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps(missing))

    nonnumeric = _good_payload()
    nonnumeric["verdict"]["score"] = "high"  # no digits to coerce
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps(nonnumeric))


# ─── Task 3: SHOW_VOICE + EPISODE_AUTHOR_SYSTEM_PROMPT ───────────────────────

from showrunner import episode_author  # noqa: E402
from showrunner.show_voice import SHOW_VOICE  # noqa: E402


def test_show_voice_carries_persona_and_safety() -> None:
    # 2026-06-02: persona reworked from "bouncer" to a cocky read-react host.
    assert "cocky" in SHOW_VOICE.lower()
    assert "read-react" in SHOW_VOICE.lower() or "read → beat → react" in SHOW_VOICE.lower()
    # roast dominance + the 2026-06-04 honesty reframe (meanness routed through
    # truth, the value the model defends — replaces the old "~95%/5% ceiling"
    # fairness ratio that licensed a balanced/NPR read; that competing obligation
    # was deleted so there's nothing polite to revert to).
    assert "95% roast" in SHOW_VOICE
    assert "honesty" in SHOW_VOICE.lower()
    # banned narrator-isms present as a rule
    assert "let me click" in SHOW_VOICE.lower()
    assert "as an ai" in SHOW_VOICE.lower()
    # artifact-not-author safety still hard
    assert "artifact" in SHOW_VOICE.lower()
    assert "identity" in SHOW_VOICE.lower() or "appearance" in SHOW_VOICE.lower()
    # cursing is explicitly allowed now (with guardrails) — verify the
    # permission language is present so a future revert doesn't quietly
    # delete it.
    assert "cursing" in SHOW_VOICE.lower() or "curse" in SHOW_VOICE.lower()
    # originality bar still pinned (anti-cliche list)
    assert "originality" in SHOW_VOICE.lower()


def test_author_prompt_has_calibration_ladder_and_output_format() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    # Calibration bands (harsh curve, tightened 2026-05-28).
    # Bottom band shifted from 10-25 → 5-20; rare band from 70-85 → 70-80.
    assert "5-20" in p or "5–20" in p
    assert "70-80" in p or "70–80" in p
    # output contract
    assert '"chunks"' in p
    assert '"cue_intents"' in p
    assert '"verdict"' in p
    assert "score" in p and "line" in p
    # density contract
    assert "cue_intent" in p
    # includes the shared voice (persona reworked bouncer → cocky read-react host)
    assert "cocky" in p.lower()


def test_author_prompt_mandates_pauses_and_reaction_beats() -> None:
    """2026-06-01 pacing fix: the show read robotic because the author barely
    used pauses (21 voice tags / 436 scenes). Pin that the rhythm guidance is
    MANDATORY, not optional, so it can't silently soften back."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    low = p.lower()
    assert "[pause]" in p
    assert "mandatory" in low                       # pauses are required, not "comedy tools"
    assert "reaction beat" in low
    assert "at least one per episode" in low or "one per episode" in low
    # word cap lowered to leave breathing room
    assert "44" in p and "50 words" not in p


def test_author_prompt_routes_visits_through_inspect_link_no_cutaway() -> None:
    """(A reconcile 2026-06-01) the 8s dwell guard drops 3s flash cutaways and
    there's no paired `back` anymore. The prompt must NOT require a visit_link or
    promise an auto-back; demo/playground/homepage/docs visits go through
    inspect_link (real dwell, anchored early, forward-return)."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    low = p.lower()
    # removed: the false "auto-pairs a back" line and the ~3s cutaway framing
    assert "auto-pair" not in low
    assert "~3s cutaway" not in low
    # removed: the REQUIRED-when-peeks-exist visit_link rule
    assert "emit >=1 visit_link" not in low
    # routing: open destinations via inspect_link, deliberate dwell, no flash
    assert "opening a destination" in low
    assert "inspect_link" in p
    assert "3-second" in low  # "...don't author a 3-second glance..."


def test_link_with_visit_link_url_is_coerced_to_visit_link() -> None:
    """2026-05-31: the model emitted kind='link' carrying a visit_link_url for
    the Scrapling docs site. The URL must survive (coerced to a real
    visit_link), not be silently dropped — otherwise no cutaway runs."""
    from showrunner.episode_author import _parse_cue_intent
    raw = {
        "kind": "link", "text": "here", "anchor": "full docs site linked",
        "visit_link_url": "https://scrapling.readthedocs.io/en/latest/",
    }
    ci = _parse_cue_intent(raw)
    assert ci is not None
    assert ci.kind == "visit_link"
    assert ci.visit_link_url == "https://scrapling.readthedocs.io/en/latest/"
    # A plain link with NO url stays a plain link (no spurious cutaway).
    plain = _parse_cue_intent({"kind": "link", "text": "docs", "anchor": "the docs"})
    assert plain.kind == "link" and plain.visit_link_url == ""
    # A non-cutaway kind never carries a URL even if one sneaks in.
    quote = _parse_cue_intent({"kind": "quote", "text": "x", "visit_link_url": "https://e.com"})
    assert quote.kind == "quote" and quote.visit_link_url == ""


def test_cue_intent_code_kind_coerced_not_dropped() -> None:
    """Fix 4 (2026-05-31): Hermes emitted kind='code', which wasn't in
    CUE_INTENT_KINDS, so its cues vanished silently. 'code' must coerce to a
    valid kind (quote) and survive."""
    from showrunner.episode_author import _parse_cue_intent
    ci = _parse_cue_intent({"kind": "code", "text": "pip install scrapling", "anchor": "install"})
    assert ci is not None
    assert ci.kind == "quote"
    assert ci.text == "pip install scrapling"


def test_cue_intent_unknown_kind_is_logged_not_silent(caplog) -> None:
    """An unrecognized kind is dropped but LOGGED (so a new/typo'd kind is
    visible), never silently swallowed."""
    import logging
    from showrunner.episode_author import _parse_cue_intent
    with caplog.at_level(logging.WARNING):
        assert _parse_cue_intent({"kind": "totally_made_up", "text": "x"}) is None
    assert any("cue_intent_unknown_kind" in r.getMessage() for r in caplog.records)


def test_modern_dev_archetype_is_triggered_not_default() -> None:
    """The AI-slop / 'modern dev' archetype must exist as a TRIGGERED weapon
    (fired only when a concrete receipt earns it) AND the prompt must explicitly
    forbid forcing it onto a craft-heavy repo (real tests / coherent
    architecture / honest docs) — roast those on merits instead. Author jabs
    allowed on a receipt, never invent a fact about the author."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    low = p.lower()
    # The archetype language exists.
    assert "MODERN-DEV ARCHETYPE" in p
    assert "triggered weapon" in low and "not a default lens" in low
    assert "never re-read" in low or "never opened it again" in low
    # It's explicitly NOT forced when the repo is hand-built — but the rule is
    # NO-FABRICATE, not "be fair": go after the REAL weakness instead (2026-06-01
    # persona hardening removed the "credit the engineering / on its merits"
    # softening; "an LLM wrote this" on a hand-built repo is a lie).
    assert "DO NOT FABRICATE" in p
    assert "hand-built" in low
    assert "lie" in low
    assert "real weakness" in low
    # Author jabs allowed on a receipt, but never fabricate a fact.
    assert "never invent a fact about the author" in low
    # No stray editing artifact left in the archetype block.
    assert "残り" not in p  # the '残り' typo from drafting
    assert "template leftovers" in low


def test_author_prompt_is_guided_readme_skim() -> None:
    """Fix 3 (2026-05-31): the show is a guided README skim in document order,
    not a 'skip everything, teleport to the contradiction' format."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "GUIDED README SKIM" in p
    assert "document order" in p.lower()
    # The contradictory old framing is gone.
    assert "Skip everything else" not in p
    assert "section-by-section unpacking" not in p
    # Install is no longer the default beat, and you can't jump ahead.
    assert "Do NOT default to an `install` scene" in p
    assert "before scrolling there" in p


def test_output_contract_lists_inspect_link_kind() -> None:
    """Gap 3 (2026-05-31): inspect_link must appear in the formal OUTPUT JSON
    contract, or the LLM keeps choosing visit_link by default."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "inspect_link" in episode_author._OUTPUT_FORMAT
    assert "inspect_link" in p
    # And it's a recognized parse kind.
    assert "inspect_link" in episode_author.CUE_INTENT_KINDS


def test_inspect_link_prompt_forbids_claiming_interactions() -> None:
    """Gap 4 (2026-05-31): inspect_link is look-only — the avatar cannot operate
    controls. The prompt must forbid narrating interactions like 'clicking Run'."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "LOOK, DON'T OPERATE" in p
    assert "clicking Run" in p  # cited as a banned example
    assert "do not" in p.lower() and "operate" in p.lower()


def test_author_prompt_excludes_reactive_mechanics() -> None:
    """The author uses cue_intents, NOT the reactive authored_shots/element:N
    per-scene model (reusing those was the v1 storyboard bug)."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "authored_shots" not in p
    assert "element:N" not in p
    assert "plan exactly ONE next browser scene" not in p


def test_author_prompt_says_top_to_bottom_order() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT.lower()
    assert "top-to-bottom" in p or "top to bottom" in p or "document order" in p


# ─── Task 4: _build_author_payload ──────────────────────────────────────────

from showrunner.browser_director import PageSnapshot, RepoActivity, RepoAnchor, RepoMap  # noqa: E402
from showrunner.episode_author import _build_author_payload  # noqa: E402
from showrunner.episode_capture import EvidenceBundle, OutlineEntry  # noqa: E402


def _bundle() -> EvidenceBundle:
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        repo_map=RepoMap(
            owner="foo", name="bar",
            about="A thing that does the thing.",
            homepage_url="https://bar.example",
            anchors=(
                RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),
            ),
            package_files=("pyproject.toml",),
            activity=RepoActivity(last_commit_text="3 days ago", open_issues_text="47"),
        ),
    )
    outline = (
        OutlineEntry(order=0, kind="heading", text="bar", selector="css=#readme", section_id="readme-root", y_offset=100),
        OutlineEntry(order=1, kind="heading", text="Installation", selector="css=#installation", section_id="css=#installation", y_offset=2400),
        OutlineEntry(order=2, kind="code", text="pip install bar", selector="text=pip install bar", section_id="css=#installation", y_offset=2500),
    )
    return EvidenceBundle(
        repo_url="https://github.com/foo/bar",
        snapshot=snap,
        readme_text="bar\n\nA thing.\n\nInstallation\n\npip install bar",
        outline=outline,
    )


def test_build_author_payload_includes_evidence() -> None:
    payload = _build_author_payload(_bundle(), memory="prev: roasted baz/qux 22/100")
    assert payload["repo_url"] == "https://github.com/foo/bar"
    assert "pip install bar" in payload["readme"]
    assert payload["about"] == "A thing that does the thing."
    assert payload["homepage_url"] == "https://bar.example"
    assert payload["package_files"] == ["pyproject.toml"]
    assert payload["activity"]["last_commit_text"] == "3 days ago"
    # outline preserved in document order
    assert [e["order"] for e in payload["outline"]] == [0, 1, 2]
    assert payload["outline"][2]["text"] == "pip install bar"
    # anchors reduced to id+label vocabulary
    assert {"id": "readme-heading-01", "label": "Installation"} in payload["anchors"]
    assert payload["memory"] == "prev: roasted baz/qux 22/100"


def test_build_author_payload_includes_repo_kind_for_code_tool() -> None:
    """The author needs a hint that this is a code tool (vs a list, a
    dataset, etc.) so it doesn't paste install/demo beats onto repos
    that don't have either. _bundle()'s repo carries pyproject.toml in
    package_files → 'code_tool'."""
    payload = _build_author_payload(_bundle(), memory="")
    assert payload["repo_kind"] == "code_tool"


def test_build_author_payload_handles_empty_memory_and_non_repo() -> None:
    snap = PageSnapshot(url="https://github.com/trending", repo_map=None)
    bundle = EvidenceBundle(repo_url="https://github.com/trending", snapshot=snap, readme_text="", outline=())
    payload = _build_author_payload(bundle, memory="")
    assert payload["anchors"] == []
    assert payload["about"] is None
    assert payload["memory"] == ""


# ─── repo_kind classifier (2026-05-29 — not every repo is a code tool) ──────


from dataclasses import replace as _dc_replace  # noqa: E402

from showrunner.browser_director import RepoFileTreeEntry  # noqa: E402
from showrunner.episode_author import _infer_repo_kind  # noqa: E402


def _bundle_with_tree_and_readme(
    *, file_tree: tuple[RepoFileTreeEntry, ...], readme: str, package_files: tuple[str, ...] = (),
) -> EvidenceBundle:
    """A bundle whose file tree, README, and package_files are caller-controlled
    so the classifier can be exercised on each repo-kind signal in isolation."""
    snap = PageSnapshot(
        url="https://github.com/test/repo",
        repo_map=RepoMap(
            owner="test", name="repo",
            package_files=package_files,
            file_tree=file_tree,
        ),
    )
    return EvidenceBundle(
        repo_url="https://github.com/test/repo",
        snapshot=snap,
        readme_text=readme,
        outline=(),
    )


def test_infer_repo_kind_code_tool_via_package_files() -> None:
    bundle = _bundle_with_tree_and_readme(
        file_tree=(), readme="# Some tool\n\nSee install.",
        package_files=("Cargo.toml",),
    )
    assert _infer_repo_kind(bundle) == "code_tool"


def test_infer_repo_kind_code_tool_via_install_command_in_readme() -> None:
    """No package_files (the capture sometimes misses them on monorepos),
    but the README clearly documents an install command → still a code
    tool. Tests pip, npm, cargo, brew variants."""
    for install_cmd in (
        "pip install foo",
        "npm install -g foo",
        "cargo install foo",
        "brew install foo",
        "go install foo@latest",
    ):
        bundle = _bundle_with_tree_and_readme(
            file_tree=(), readme=f"# foo\n\nRun:\n\n    {install_cmd}\n",
            package_files=(),
        )
        assert _infer_repo_kind(bundle) == "code_tool", install_cmd


def test_infer_repo_kind_resource_list_via_awesome_heading() -> None:
    """An 'Awesome X' / 'curated list' README signals a resource list,
    even when no package files exist. The roast targets curation
    quality, not install commands."""
    for heading in (
        "# Awesome Python\n\nA curated list of cool things.",
        "## awesome go\nList of Go packages",
        "# foo\n\nA curated list of awesome packages for foo.",
        "# foo\n\nAn awesome list of bar.",
    ):
        bundle = _bundle_with_tree_and_readme(file_tree=(), readme=heading)
        assert _infer_repo_kind(bundle) == "resource_list", heading[:30]


def test_infer_repo_kind_research_notebooks_when_ipynb_dominates() -> None:
    file_tree = tuple(
        RepoFileTreeEntry(name=f"notebook_{i}.ipynb", kind="file") for i in range(5)
    ) + (RepoFileTreeEntry(name="helpers.py", kind="file"),)
    bundle = _bundle_with_tree_and_readme(
        file_tree=file_tree, readme="A series of notebooks exploring X.",
    )
    assert _infer_repo_kind(bundle) == "research_notebooks"


def test_infer_repo_kind_dataset_when_tabular_files_dominate() -> None:
    file_tree = tuple(
        RepoFileTreeEntry(name=f"data_{i}.csv", kind="file") for i in range(8)
    ) + (RepoFileTreeEntry(name="schema.md", kind="file"),)
    bundle = _bundle_with_tree_and_readme(
        file_tree=file_tree, readme="# A dataset\n\nSee schema.md for columns.",
    )
    assert _infer_repo_kind(bundle) == "dataset"


def test_infer_repo_kind_documentation_when_markdown_dominates() -> None:
    """Markdown-heavy, no install command, no Awesome heading, no
    code-extension dominance → docs/learning content."""
    file_tree = tuple(
        RepoFileTreeEntry(name=f"chapter_{i}.md", kind="file") for i in range(7)
    ) + (RepoFileTreeEntry(name="README.md", kind="file"),)
    bundle = _bundle_with_tree_and_readme(
        file_tree=file_tree, readme="# A book on X\n\nChapters below.",
    )
    assert _infer_repo_kind(bundle) == "documentation"


def test_infer_repo_kind_unspecified_when_no_signal_dominates() -> None:
    """Mixed tree, no install command, no list markers → don't guess.
    The LLM falls back to reading the bundle the old way."""
    file_tree = (
        RepoFileTreeEntry(name="README.md", kind="file"),
        RepoFileTreeEntry(name="docs", kind="dir"),
        RepoFileTreeEntry(name="art.jpg", kind="file"),
        RepoFileTreeEntry(name="logo.svg", kind="file"),
    )
    bundle = _bundle_with_tree_and_readme(
        file_tree=file_tree, readme="A thing.",
    )
    assert _infer_repo_kind(bundle) == "unspecified"


def test_author_prompt_does_not_hardcode_old_beat_enum() -> None:
    """The beat field is now free-text — the old fixed enum
    `claim|what_it_does|install|examples|demo|activity|verdict` would
    re-train the LLM to force-fit that template onto non-code repos
    (verified live 2026-05-29 against the rigid template). The prompt
    still requires `claim` as the first beat and `verdict` as the last,
    but everything in between is up to the author."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "claim|what_it_does|install|examples|demo|activity|verdict" not in p
    # The required-anchor language must still be present.
    p_lower = p.lower()
    assert "claim" in p_lower
    assert "verdict" in p_lower
    # The schema should signal free-text shape.
    assert "kebab-case" in p or "free-text" in p_lower or "short" in p_lower


def test_author_prompt_acknowledges_non_code_repo_kinds() -> None:
    """The vocabulary must not assume every repo is a code tool — a
    resource list / dataset / docs repo trending on GitHub should not
    get 'missing install command' as a roast moment."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT.lower()
    # At least mention that the receipts vary by repo kind.
    assert "repo_kind" in p or "kind of repo" in p
    # Some non-code examples named so the LLM has anchor language.
    has_non_code_signal = any(
        word in p for word in (
            "resource list", "dataset", "learning", "dotfiles",
            "docs", "documentation", "list",
        )
    )
    assert has_non_code_signal


# ─── Task 5: author_episode (one-call wiring) ───────────────────────────────

from showrunner.episode_author import author_episode  # noqa: E402


class FakeClient:
    """Mimics SceneTextClient: records system+messages, returns canned text."""

    def __init__(self, response: str) -> None:
        self._response = response
        self.calls: list[dict] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_author_episode_one_call_returns_plan() -> None:
    fenced = "```json\n" + json.dumps(_good_payload()) + "\n```"
    client = FakeClient(fenced)

    plan = await author_episode(client, bundle=_bundle(), memory="prev: baz/qux 22/100")

    # exactly ONE LLM call
    assert len(client.calls) == 1
    # the system prompt is the author prompt; the user turn carries the bundle
    assert "Repo Roast" in client.calls[0]["system"]
    user_content = client.calls[0]["messages"][0]["content"]
    assert "pip install bar" in user_content  # readme made it into the payload
    # parsed result
    assert [s.beat for s in plan.scenes] == ["claim", "install"]
    assert plan.verdict.score == 38


@pytest.mark.asyncio
async def test_author_episode_raises_episode_author_error_on_garbage() -> None:
    client = FakeClient("not json")
    with pytest.raises(EpisodeAuthorError):
        await author_episode(client, bundle=_bundle(), memory="")
    assert len(client.calls) == 1  # still only one call


# ─── 2026-05-28 beat-uniqueness guard (duplicate "install" bug) ──────


@pytest.mark.asyncio
async def test_author_episode_drops_duplicate_non_verdict_beat() -> None:
    """Live in the 07:19 run: the LLM emitted scene 2 with beat='install'
    AND scene 3 with beat='install', so the avatar narrated two install
    scenes back-to-back. The deduper keeps the FIRST, drops the second."""
    dup = {
        "chunks": [
            {"beat": "claim", "narration": "First.", "cue_intents": []},
            {"beat": "install", "narration": "First install.", "cue_intents": []},
            {"beat": "install", "narration": "Second install (DROPPED).", "cue_intents": []},
            {"beat": "verdict", "narration": "Done.", "cue_intents": []},
        ],
        "verdict": {"score": 50, "line": "Mid."},
    }
    client = FakeClient(json.dumps(dup))
    plan = await author_episode(client, bundle=_bundle(), memory="")
    beats = [s.beat for s in plan.scenes]
    assert beats == ["claim", "install", "verdict"]
    # The kept "install" is the FIRST one, not the second.
    install_scene = next(s for s in plan.scenes if s.beat == "install")
    assert "First install" in install_scene.narration


@pytest.mark.asyncio
async def test_author_episode_never_drops_duplicate_verdict_beat() -> None:
    """Defensive: even if the LLM emits two verdict scenes (rare but
    possible under JSON-recovery weirdness), both flow through. Losing
    the spoken score is worse than airing a redundant verdict."""
    twice_verdict = {
        "chunks": [
            {"beat": "claim", "narration": "Hi.", "cue_intents": []},
            {"beat": "verdict", "narration": "First verdict.", "cue_intents": []},
            {"beat": "verdict", "narration": "Second verdict.", "cue_intents": []},
        ],
        "verdict": {"score": 10, "line": "x"},
    }
    client = FakeClient(json.dumps(twice_verdict))
    plan = await author_episode(client, bundle=_bundle(), memory="")
    beats = [s.beat for s in plan.scenes]
    assert beats == ["claim", "verdict", "verdict"]  # both verdicts kept


# ─── Streaming: parse_episode_stream + author_episode_stream ─────────────

from showrunner.episode_author import (  # noqa: E402
    Verdict,
    author_episode_stream,
    parse_episode_stream,
)


async def _aiter(items):
    """Turn a list of delta strings into an async iterator (test helper)."""
    for item in items:
        yield item


async def _collect(stream):
    out = []
    async for item in stream:
        out.append(item)
    return out


def _stream_chunks(raw: str, *, width: int = 24):
    """Slice a raw JSON string into ~`width`-char deltas (mimics what the
    Anthropic stream yields — small text deltas, not whole lines)."""
    return [raw[i : i + width] for i in range(0, len(raw), width)]


@pytest.mark.asyncio
async def test_parse_episode_stream_yields_scenes_then_verdict() -> None:
    raw = json.dumps(_good_payload())
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    # 2 scenes + 1 verdict
    assert len(events) == 3
    assert [type(e).__name__ for e in events] == ["Scene", "Scene", "Verdict"]
    assert [e.beat for e in events[:2]] == ["claim", "install"]
    assert events[2].score == 38
    assert events[2].line == "README wearing a blazer."


@pytest.mark.asyncio
async def test_parse_episode_stream_strips_leading_json_fence() -> None:
    fenced = "```json\n" + json.dumps(_good_payload()) + "\n```"
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(fenced))))
    assert sum(1 for e in events if isinstance(e, Verdict)) == 1
    scenes = [e for e in events if not isinstance(e, Verdict)]
    assert [s.beat for s in scenes] == ["claim", "install"]


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_braces_inside_strings() -> None:
    """A `{` or `}` inside a JSON string MUST NOT advance/retreat brace depth.
    The walker tracks `in_str` + escape state for exactly this case."""
    payload = {
        "chunks": [
            {
                "beat": "claim",
                # narration contains a literal `{`/`}` plus escaped quotes
                "narration": 'They wrote: "use {fn} like {this}". Sure.',
                "cue_intents": [],
            }
        ],
        "verdict": {"score": 10, "line": "Curly-brace soup."},
    }
    raw = json.dumps(payload)
    # split into 1-char deltas to maximize boundary-crossing pressure
    events = await _collect(parse_episode_stream(_aiter(list(raw))))
    types = [type(e).__name__ for e in events]
    assert types == ["Scene", "Verdict"]
    assert "use {fn}" in events[0].narration
    assert events[1].score == 10


@pytest.mark.asyncio
async def test_parse_episode_stream_skips_malformed_scene_and_continues() -> None:
    """A scene whose JSON is shaped wrong (e.g., missing narration) is dropped;
    well-formed scenes after it still arrive."""
    payload = {
        "chunks": [
            {"beat": "x", "cue_intents": []},  # missing narration → _parse_scene_dict returns None
            {"beat": "claim", "narration": "Real narration here.", "cue_intents": []},
        ],
        "verdict": {"score": 22, "line": "x"},
    }
    raw = json.dumps(payload)
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    scenes = [e for e in events if not isinstance(e, Verdict)]
    assert [s.beat for s in scenes] == ["claim"]
    assert any(isinstance(e, Verdict) for e in events)


@pytest.mark.asyncio
async def test_parse_episode_stream_no_verdict_no_yield() -> None:
    """If the object closes but `verdict` is missing, no Verdict is yielded.
    The caller treats "stream ended without verdict" as a partial episode."""
    payload = {
        "chunks": [
            {"beat": "claim", "narration": "Something is on the page.", "cue_intents": []},
        ],
        # no "verdict" key at all
    }
    raw = json.dumps(payload)
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    assert all(not isinstance(e, Verdict) for e in events)
    scenes = [e for e in events if not isinstance(e, Verdict)]
    assert len(scenes) == 1


class FakeStreamingClient:
    """Mimics AnthropicSceneClient streaming variant for tests.

    Records the system + messages on call, then yields the canned response
    body as fixed-width deltas."""

    def __init__(self, response: str, *, delta_width: int = 32) -> None:
        self._response = response
        self._delta_width = delta_width
        self.calls: list[dict] = []

    async def complete_stream(self, *, system, messages):
        self.calls.append({"system": system, "messages": messages})
        for delta in _stream_chunks(self._response, width=self._delta_width):
            yield delta

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_author_episode_stream_yields_scenes_and_verdict() -> None:
    client = FakeStreamingClient(json.dumps(_good_payload()))
    events = await _collect(author_episode_stream(client, bundle=_bundle(), memory="prev: x/y 22/100"))
    # exactly ONE LLM call (the streaming one)
    assert len(client.calls) == 1
    # author header reached the streaming client
    assert "Repo Roast" in client.calls[0]["system"]
    # readme made it into the payload
    assert "pip install bar" in client.calls[0]["messages"][0]["content"]
    # parsed output
    assert [type(e).__name__ for e in events] == ["Scene", "Scene", "Verdict"]
    assert events[-1].score == 38


@pytest.mark.asyncio
async def test_author_episode_stream_drops_duplicate_non_verdict_beat() -> None:
    """Streaming counterpart to the one-shot beat-uniqueness test. The
    SECOND `install` scene is dropped before reaching the caller's deque
    — so the audience never hears two install scenes back-to-back."""
    dup = {
        "chunks": [
            {"beat": "claim", "narration": "First.", "cue_intents": []},
            {"beat": "install", "narration": "First install.", "cue_intents": []},
            {"beat": "install", "narration": "Second install (DROPPED).", "cue_intents": []},
            {"beat": "verdict", "narration": "Done.", "cue_intents": []},
        ],
        "verdict": {"score": 50, "line": "Mid."},
    }
    client = FakeStreamingClient(json.dumps(dup))
    events = await _collect(author_episode_stream(client, bundle=_bundle(), memory=""))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    beats = [s.beat for s in scenes]
    assert beats == ["claim", "install", "verdict"]
    install_scene = next(s for s in scenes if s.beat == "install")
    assert "First install" in install_scene.narration
    assert len(verdicts) == 1
    assert verdicts[0].score == 50


# ─── Adversarial brace-walker tests ─────────────────────────────────────
#
# These exercise specific edge cases the live LLM stream produces. Each one
# corresponds to a real failure mode the synthetic-delta tests above DON'T
# catch — and at least one of them (whitespace around the chunks colon)
# found a real bug in the walker.


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_whitespace_around_chunks_colon() -> None:
    """LLM pretty-print output uses `"chunks":  [` (extra spaces) — valid
    JSON. The old suffix check `tail.endswith('"chunks":')` missed this.
    Regression test for that bug, verified against the live walker."""
    payload = '{"chunks"  :  [{"beat":"x","narration":"a real scene narration that is long enough.","cue_intents":[]}],"verdict":{"score":1,"line":"y"}}'
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert len(scenes) == 1, "scene not yielded — walker missed in_chunks transition"
    assert len(verdicts) == 1


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_escaped_quotes_in_narration() -> None:
    """A backslash-escaped `\\"` inside a JSON string MUST NOT toggle the
    walker's in_str state. If it did, a subsequent `{` in narration would
    miscount as entering a scene at the wrong depth — confusing scene
    boundaries and yielding garbage."""
    payload = {
        "chunks": [{
            "beat": "claim",
            # narration contains escaped quotes — \" in the JSON wire format
            "narration": 'He said "hello" and walked off. We get a scene now.',
            "cue_intents": [],
        }],
        "verdict": {"score": 4, "line": "x"},
    }
    raw = json.dumps(payload)  # produces \" escapes in the JSON
    assert '\\"' in raw, "test setup: serialized JSON must contain escaped quotes"
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    scenes = [e for e in events if isinstance(e, Scene)]
    assert len(scenes) == 1
    assert '"hello"' in scenes[0].narration


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_verdict_before_chunks() -> None:
    """A model that emits `verdict` first then `chunks` is unusual but legal
    JSON. The walker must yield the chunk scenes when their array streams
    AND yield the verdict at top-level close (via the buffer re-parse)."""
    payload = '{"verdict":{"score":7,"line":"meh"},"chunks":[{"beat":"x","narration":"a scene narration that satisfies the minimum length.","cue_intents":[]}]}'
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert len(scenes) == 1
    assert len(verdicts) == 1
    assert verdicts[0].score == 7
    assert verdicts[0].line == "meh"


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_truncation_mid_scene() -> None:
    """When the stream ends mid-scene (e.g., max_tokens hit), the walker
    must NOT crash. Closed scenes that streamed before the cut are still
    yielded; the unclosed final scene is dropped (no garbage Scene); no
    verdict is yielded."""
    # Two complete scenes, then a third scene truncated mid-string.
    truncated = (
        '{"chunks":['
        '{"beat":"a","narration":"first scene narration that is long enough.","cue_intents":[]},'
        '{"beat":"b","narration":"second scene narration that is also long enough.","cue_intents":[]},'
        '{"beat":"c","narration":"third — and then'
    )
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(truncated))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert [s.beat for s in scenes] == ["a", "b"]
    assert verdicts == []


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_nested_arrays_in_cue_intents() -> None:
    """cue_intents is an array of objects with their own braces. The walker
    must keep in_chunks=True across cue_intents' open `[` and `]` — those
    happen at depth>=2 inside a scene, not at the chunks-array depth."""
    payload = {
        "chunks": [{
            "beat": "claim",
            "narration": "Receipts: agentic framework and a docs folder.",
            "cue_intents": [
                {"kind": "quote", "text": "agentic framework", "anchor": "agentic framework"},
                {"kind": "item", "text": "docs folder", "anchor": "docs folder"},
            ],
        }],
        "verdict": {"score": 1, "line": "y"},
    }
    raw = json.dumps(payload)
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert len(scenes) == 1
    assert [c.kind for c in scenes[0].cue_intents] == ["quote", "item"]
    assert len(verdicts) == 1


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_unicode_escapes_in_strings() -> None:
    """JSON `\\u2014` escapes for non-ASCII characters. The walker treats `\\u`
    like any other escape sequence — the buffered raw goes to json.loads
    which decodes the codepoint. The em-dash is a real character LLMs emit."""
    # \\u2014 = em-dash
    payload = '{"chunks":[{"beat":"x","narration":"It says \\u2014 the project is dead actually.","cue_intents":[]}],"verdict":{"score":3,"line":"x"}}'
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    assert len(scenes) == 1
    assert "—" in scenes[0].narration  # u2014 decoded to em-dash


@pytest.mark.asyncio
async def test_parse_episode_stream_single_char_deltas_handle_state_correctly() -> None:
    """The Anthropic stream sometimes emits a single character per delta
    (newlines, partial UTF-8 sequences from buffered SSE). The walker must
    handle 1-char deltas identically to bulk deltas — every state
    transition (in_str toggle, depth change, in_chunks set) must work at
    char-by-char granularity."""
    payload = json.dumps({
        "chunks": [
            {"beat": "a", "narration": "first scene narration here.", "cue_intents": []},
            {"beat": "b", "narration": "second scene narration here.", "cue_intents": []},
        ],
        "verdict": {"score": 50, "line": "fine."},
    })
    # 1-char per delta — maximum boundary-crossing pressure
    events = await _collect(parse_episode_stream(_aiter(list(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert [s.beat for s in scenes] == ["a", "b"]
    assert verdicts[0].score == 50


@pytest.mark.asyncio
async def test_parse_episode_stream_handles_curly_braces_inside_strings_with_escapes() -> None:
    """Combined pressure: a narration containing both `{`, `}`, AND escaped
    quotes. The walker's `if in_str: continue` must shield the brace counter
    from these characters, AND the escape handling must shield the `"`."""
    payload = {
        "chunks": [{
            "beat": "code",
            "narration": 'They wrote: use {fn} like {this}, and called it "agentic". Sure.',
            "cue_intents": [],
        }],
        "verdict": {"score": 10, "line": "Curly braces in strings."},
    }
    raw = json.dumps(payload)
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(raw))))
    scenes = [e for e in events if isinstance(e, Scene)]
    assert len(scenes) == 1
    assert "{fn}" in scenes[0].narration
    assert '"agentic"' in scenes[0].narration


@pytest.mark.asyncio
async def test_parse_episode_stream_drops_garbage_after_top_level_close() -> None:
    """When the top-level object closes, the walker returns immediately.
    Any trailing bytes (closing ``` fence, extra newlines, the model's
    occasional `"Here you go!"` epilogue) are discarded — not parsed and
    not mistaken for a second episode."""
    payload = json.dumps({
        "chunks": [{"beat": "x", "narration": "a scene narration here.", "cue_intents": []}],
        "verdict": {"score": 1, "line": "y"},
    }) + "\n```\nHope this helps!\n"  # garbage epilogue
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert len(scenes) == 1
    assert len(verdicts) == 1


@pytest.mark.asyncio
async def test_parse_episode_stream_does_not_match_partial_chunks_key() -> None:
    """A key like `"sub_chunks":` or `"chunks_remaining":` must NOT trigger
    `in_chunks=True`. The regex anchors on the exact closing quote so partial
    matches don't fire."""
    # Carefully constructed: `"sub_chunks":` at top level, then a REAL chunks
    # key. The walker should only set in_chunks on the second one.
    payload = (
        '{"sub_chunks": [1, 2, 3],'
        '"chunks":[{"beat":"x","narration":"a scene narration that is long enough.","cue_intents":[]}],'
        '"verdict":{"score":1,"line":"y"}}'
    )
    events = await _collect(parse_episode_stream(_aiter(_stream_chunks(payload))))
    scenes = [e for e in events if isinstance(e, Scene)]
    # If `"sub_chunks":` had wrongly opened in_chunks, the inner ints/objects
    # of that array would have been mis-yielded as garbage scenes.
    assert [s.beat for s in scenes] == ["x"]


# ─── SDK integration: AnthropicSceneClient.complete_stream over mocked SSE ──
#
# These tests exercise the REAL anthropic.AsyncAnthropic client against an
# httpx.MockTransport that serves anthropic-format SSE bytes. They prove
# the boundary integration — that complete_stream's parameters reach the
# wire correctly and that the SDK's text_stream yields what we expect.

import httpx  # noqa: E402

from showrunner.llm_scene_planner import AnthropicSceneClient, ScenePlannerError  # noqa: E402


def _sse_event(event_type: str, data: dict) -> bytes:
    """One anthropic SSE event in wire format."""
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode()


def _build_anthropic_sse(*text_deltas: str) -> bytes:
    """Build a complete anthropic streaming response containing the given
    text deltas. Modeled on the official SSE event sequence — message_start,
    content_block_start (text), content_block_delta per delta,
    content_block_stop, message_delta, message_stop."""
    parts: list[bytes] = []
    parts.append(_sse_event("message_start", {
        "type": "message_start",
        "message": {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "claude-sonnet-4-6",
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 0},
        },
    }))
    parts.append(_sse_event("content_block_start", {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    }))
    for delta in text_deltas:
        parts.append(_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": delta},
        }))
    parts.append(_sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}))
    parts.append(_sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": sum(len(d) for d in text_deltas)},
    }))
    parts.append(_sse_event("message_stop", {"type": "message_stop"}))
    return b"".join(parts)


@pytest.mark.asyncio
async def test_complete_stream_yields_text_deltas_from_real_sdk_over_mocked_sse() -> None:
    """End-to-end check that `complete_stream` works through the actual
    anthropic.AsyncAnthropic client: real SDK + real SSE parsing + our
    yield-only-text-deltas generator wrapping. If the SDK ever renames
    `text_stream`, changes its yield shape, or rejects `cache_control` on
    streaming, THIS test fails before live runs do."""
    received_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received_requests.append(request)
        body = _build_anthropic_sse("Hello", ", ", "world", "!")
        return httpx.Response(
            200, content=body,
            headers={"content-type": "text/event-stream", "anthropic-request-id": "req_test"},
        )

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url="https://api.anthropic.com")

    client = AnthropicSceneClient(
        api_key="sk-test-fake-key",
        model="claude-sonnet-4-6",
        max_retries=0,  # don't retry on fakes
        http_client=http_client,
    )
    deltas: list[str] = []
    async for text in client.complete_stream(system="hello system", messages=[{"role": "user", "content": "hi"}]):
        deltas.append(text)

    assert "".join(deltas) == "Hello, world!"
    # We sent one request to /v1/messages.
    assert len(received_requests) == 1
    req = received_requests[0]
    assert req.method == "POST"
    assert req.url.path == "/v1/messages"
    # Body shape: the SDK serializes system to the on-wire JSON. Verify
    # cache_control: ephemeral made it onto the wire.
    body = json.loads(req.content)
    assert body["model"] == "claude-sonnet-4-6"
    assert body["stream"] is True
    assert isinstance(body["system"], list)
    assert body["system"][0]["type"] == "text"
    assert body["system"][0]["text"] == "hello system"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"] == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_complete_stream_raises_scene_planner_error_on_4xx() -> None:
    """The Anthropic SDK raises `APIStatusError` on non-2xx; `complete_stream`
    must translate that to `ScenePlannerError` so the loop's exception handler
    (which catches `Exception` but specifically logs ScenePlannerError) works
    the same as the one-shot `complete()` path."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
            headers={"anthropic-request-id": "req_test_429"},
        )

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url="https://api.anthropic.com")
    client = AnthropicSceneClient(
        api_key="sk-test-fake-key", model="claude-sonnet-4-6",
        max_retries=0, http_client=http_client,
    )
    with pytest.raises(ScenePlannerError) as exc:
        async for _ in client.complete_stream(system="x", messages=[{"role": "user", "content": "y"}]):
            pass
    assert "429" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_stream_full_episode_payload_round_trips_through_walker() -> None:
    """The end-to-end happy path: build a complete episode JSON, slice it
    into realistic text deltas (4-32 chars each — the cadence anthropic
    actually emits), serve it as SSE, run `complete_stream` through
    `parse_episode_stream`, and verify the scenes + verdict come out clean.

    If anything in the chain (SDK SSE parsing → text_stream → our walker)
    drops a byte or boundary, this test catches it BEFORE a live API call."""
    payload = json.dumps(_good_payload())
    # Mimic real anthropic delta cadence: variable widths, sometimes 1 char.
    deltas = []
    i = 0
    widths = [12, 4, 1, 1, 28, 3, 16, 7]
    while i < len(payload):
        w = widths[i % len(widths)]
        deltas.append(payload[i:i + w])
        i += w

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_build_anthropic_sse(*deltas),
            headers={"content-type": "text/event-stream"},
        )

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url="https://api.anthropic.com")
    client = AnthropicSceneClient(
        api_key="sk-test-fake-key", model="claude-sonnet-4-6",
        max_retries=0, http_client=http_client,
    )

    events = await _collect(parse_episode_stream(
        client.complete_stream(system="x", messages=[{"role": "user", "content": "y"}])
    ))
    scenes = [e for e in events if isinstance(e, Scene)]
    verdicts = [e for e in events if isinstance(e, Verdict)]
    assert [s.beat for s in scenes] == ["claim", "install"]
    assert len(verdicts) == 1
    assert verdicts[0].score == 38


# ─── visit_link cue_intent kind (Plan §7+§8 Task 6) ────────────────────

from showrunner.episode_author import CUE_INTENT_KINDS, CueIntent, _parse_cue_intent


def test_visit_link_is_an_allowed_cue_intent_kind() -> None:
    assert "visit_link" in CUE_INTENT_KINDS


def test_parse_cue_intent_preserves_visit_link_url() -> None:
    parsed = _parse_cue_intent({
        "kind": "visit_link",
        "text": "tinyspeck.com",
        "anchor": "their actual homepage",
        "visit_link_url": "https://tinyspeck.com",
    })
    assert parsed is not None
    assert parsed.kind == "visit_link"
    assert parsed.text == "tinyspeck.com"
    assert parsed.anchor == "their actual homepage"
    assert parsed.visit_link_url == "https://tinyspeck.com"


def test_parse_cue_intent_visit_link_missing_url_defaults_empty() -> None:
    parsed = _parse_cue_intent({"kind": "visit_link", "text": "x"})
    assert parsed is not None
    assert parsed.visit_link_url == ""


def test_cue_intent_default_visit_link_url_is_empty_for_other_kinds() -> None:
    ci = CueIntent(kind="quote", text="hello")
    assert ci.visit_link_url == ""


# ─── Paste B (2026-06-01): de-banalize the host's speech ──────────────────

from showrunner import host_phrases  # noqa: E402


def test_metadata_beat_is_dropped_by_parser() -> None:
    """No activity/metadata beat ever plays — the scene parser drops it
    (the chokepoint shared by the one-shot and streaming parsers). The
    2026-06-01 sagent roast wasted scenes on stars/issues/commits."""
    payload = _good_payload()
    payload["chunks"] = [
        {"beat": "claim", "narration": "It pitches a WhatsApp sales agent. Big swing.",
         "cue_intents": []},
        {"beat": "activity", "narration": "Zero stars, one commit, no issues. Ghost town.",
         "cue_intents": []},
        {"beat": "metadata", "narration": "Built on version three, apparently. Bold.",
         "cue_intents": []},
        {"beat": "problem-solution", "narration": "The README promises a dashboard that the code never builds.",
         "cue_intents": []},
    ]
    plan = parse_episode(json.dumps(payload))
    beats = [s.beat for s in plan.scenes]
    assert "activity" not in beats
    assert "metadata" not in beats
    assert beats == ["claim", "problem-solution"]


def test_verdict_wrapper_banned_detects_stale_frames() -> None:
    assert host_phrases.verdict_wrapper_banned("I'm giving this a 38 out of 100.")
    assert host_phrases.verdict_wrapper_banned("giving it a 38 out of 100, honestly")
    assert host_phrases.verdict_wrapper_banned("[serious] Look — this one's a 40.")
    # Speaking the number in a varied sentence is NOT banned.
    assert not host_phrases.verdict_wrapper_banned("Thirty-eight. Generous, honestly.")
    assert not host_phrases.verdict_wrapper_banned("Call it a 38 — the demo never loads.")


def test_is_metadata_beat() -> None:
    for b in ("activity", "metadata", "stars", "open_issues", "open-prs", "releases", "last-commit", "sponsors", "contributors"):
        assert host_phrases.is_metadata_beat(b), b
    for b in ("claim", "verdict", "install", "demo", "architecture", "what_it_does"):
        assert not host_phrases.is_metadata_beat(b), b


def test_episode_author_prompt_kills_metadata_and_breaks_verdict() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "METADATA IS NOT A BEAT" in p
    assert "30% on metadata" not in p and "30% on metadata/chrome" not in p
    # Verdict wrapper + opener banned; number still spoken.
    assert "BANNED verbatim wrapper" in p
    assert "out of 100" in p  # still references the number
    assert "[serious] Look" in p  # the banned opener is named
    # Cross-episode freshness + seeded offenders present.
    assert "CROSS-EPISODE FRESHNESS" in p
    for seed in ("that's the pitch", "just vibes", "software or theater"):
        assert seed in p


def test_find_banned_phrases_and_render_avoid_block() -> None:
    hits = host_phrases.find_banned_phrases("Honestly that's the pitch, and just vibes.")
    assert "that's the pitch" in hits and "just vibes" in hits
    # extra (dynamic) phrases are matched too.
    hits2 = host_phrases.find_banned_phrases("software or theater, the bones are real",
                                             ("the bones are real",))
    assert "software or theater" in hits2 and "the bones are real" in hits2
    block = host_phrases.render_avoid_block(("just vibes", "earns it"))
    assert "do NOT reuse" in block and "just vibes" in block
    assert host_phrases.render_avoid_block(()) == ""


# ─── (A) 2026-06-01: verdict score is the CLOSING beat (stated last) ──────

def test_score_in_last_sentence_detector() -> None:
    from showrunner.host_phrases import score_in_last_sentence
    # Score lands in the final sentence (the closer) → good.
    assert score_in_last_sentence("The demo never loads. 40 out of 100.", 40)
    assert score_in_last_sentence("Real idea, lazy build — call it a 38 out of 100.", 38)
    # Score at the start, commentary trails after → BAD (viewers don't hear it last).
    assert not score_in_last_sentence("38. Generous, honestly. The README is fiction.", 38)
    # Score buried mid-narration, last sentence has no number → BAD.
    assert not score_in_last_sentence("It scores 25 here. Anyway, moving on.", 25)
    # Empty → False.
    assert not score_in_last_sentence("", 40)


def test_episode_author_prompt_requires_score_as_closing_beat() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "SCORE IS THE CLOSING BEAT" in p
    assert "LAST sentence" in p
    assert "out of 100" in p
    # Still bans the verbatim wrapper (varied wording kept).
    assert "BANNED verbatim wrapper" in p
    assert 'I\'m giving this a [N] out of 100' in p


# ─── (A2) 2026-06-01: deterministic score-closer append backstop ──────────

def test_append_score_closer_appends_when_score_buried() -> None:
    from showrunner.episode_author import Scene, _append_score_closer
    from showrunner.host_phrases import score_in_last_sentence

    # Score is in the FIRST sentence, commentary trails → backstop appends.
    sc = Scene(beat="verdict", narration="38, and honestly that's generous. The demo never loads.", cue_intents=())
    out = _append_score_closer(sc, 38)
    assert out is not sc
    assert out.narration.endswith("38 out of 100.")
    assert score_in_last_sentence(out.narration, 38)
    # Append-only: the model's original text is preserved verbatim as the prefix.
    assert out.narration.startswith("38, and honestly that's generous. The demo never loads.")
    # cue_intents untouched.
    assert out.cue_intents == sc.cue_intents


def test_append_score_closer_noop_when_already_closing() -> None:
    from showrunner.episode_author import Scene, _append_score_closer

    sc = Scene(beat="verdict", narration="The README writes checks the demo can't cash. 40 out of 100.", cue_intents=())
    out = _append_score_closer(sc, 40)
    assert out is sc  # unchanged — already ends on the score


def test_append_score_closer_adds_terminal_punct_before_closer() -> None:
    from showrunner.episode_author import Scene, _append_score_closer
    # Score in the FIRST sentence; the final sentence has no score AND no
    # terminal punctuation → the backstop adds a period before the closer.
    sc = Scene(beat="verdict", narration="Scored it 25 early. then I ramble with no closing period", cue_intents=())
    out = _append_score_closer(sc, 25)
    assert out.narration == "Scored it 25 early. then I ramble with no closing period. 25 out of 100."


def _author_bundle(readme: str = "x" * 400):
    """Minimal repo EvidenceBundle for author tests (mirrors test_episode_pipeline)."""
    from showrunner.browser_director import PageSnapshot, RepoMap
    from showrunner.episode_capture import EvidenceBundle
    snap = PageSnapshot(url="https://github.com/o/r", repo_map=RepoMap(owner="o", name="r"))
    return EvidenceBundle(repo_url="https://github.com/o/r", snapshot=snap, readme_text=readme, outline=())


@pytest.mark.asyncio
async def test_author_episode_appends_score_closer_when_buried() -> None:
    """One-shot author: a verdict scene with the score mid-paragraph gets a
    score-closer appended so it lands last; the Verdict score is unchanged."""
    from showrunner.episode_author import author_episode
    from showrunner.host_phrases import score_in_last_sentence

    payload = _good_payload()
    payload["chunks"] = [
        {"beat": "claim", "narration": "Pitches a WhatsApp sales agent. Big swing.", "cue_intents": []},
        {"beat": "problem-solution", "narration": "The README promises a dashboard the code never builds.", "cue_intents": []},
        {"beat": "verdict", "narration": "38, and that's me being kind. The whole thing is marketing.", "cue_intents": []},
    ]
    payload["verdict"] = {"score": 38, "line": "Marketing over substance."}

    class _Client:
        async def complete(self, *, system, messages):
            return json.dumps(payload)

    plan = await author_episode(_Client(), bundle=_author_bundle())
    verdict_scene = next(s for s in plan.scenes if s.beat == "verdict")
    assert verdict_scene.narration.endswith("38 out of 100.")
    assert score_in_last_sentence(verdict_scene.narration, 38)
    assert plan.verdict.score == 38  # score field unchanged


@pytest.mark.asyncio
async def test_author_episode_stream_appends_score_closer_when_buried() -> None:
    """Streaming author: the verdict scene is buffered until the Verdict score
    arrives, then the closer is appended so the number lands last."""
    from showrunner.episode_author import Scene, Verdict, author_episode_stream
    from showrunner.host_phrases import score_in_last_sentence

    full = json.dumps({
        "chunks": [
            {"beat": "claim", "narration": "Pitches a WhatsApp sales agent.", "cue_intents": []},
            {"beat": "problem-solution", "narration": "README promises a dashboard the code never builds.", "cue_intents": []},
            {"beat": "verdict", "narration": "25 right off the bat. The whole repo is a landing page.", "cue_intents": []},
        ],
        "verdict": {"score": 25, "line": "Landing page, no product."},
    })

    class _StreamClient:
        async def complete_stream(self, *, system, messages):
            # one big delta is fine — parse_episode_stream brace-walks it.
            yield full

    items = [it async for it in author_episode_stream(_StreamClient(), bundle=_author_bundle())]
    scenes = [it for it in items if isinstance(it, Scene)]
    verdicts = [it for it in items if isinstance(it, Verdict)]
    verdict_scene = next(s for s in scenes if s.beat == "verdict")
    assert verdict_scene.narration.endswith("25 out of 100.")
    assert score_in_last_sentence(verdict_scene.narration, 25)
    # The Verdict object is still yielded (last), score intact.
    assert verdicts and verdicts[-1].score == 25
    # The verdict scene is yielded BEFORE the Verdict object (order preserved).
    assert isinstance(items[-1], Verdict)


# ─── Source-code capture → author (2026-06-01) ────────────────────────────

def test_author_prompt_has_code_review_section() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "CODE REVIEW" in p
    assert "source_files" in p
    assert "blob_url" in p
    assert "god-function" in p.lower() or "god-function" in p
    assert "inspect_link" in p


def test_source_payload_truncates_to_budget() -> None:
    import dataclasses
    from showrunner.episode_author import _SOURCE_TOTAL_CHARS, _source_payload
    from showrunner.episode_capture import SourceFile

    big = SourceFile(path="a.py", text="x" * 50_000, blob_url="https://github.com/o/r/blob/main/a.py", lines=1)
    bundle = dataclasses.replace(_author_bundle(), source_files=(big,))
    out = _source_payload(bundle)
    assert len(out) == 1
    assert out[0]["path"] == "a.py"
    assert out[0]["blob_url"] == "https://github.com/o/r/blob/main/a.py"
    assert out[0]["truncated"] is True
    assert len(out[0]["source"]) <= _SOURCE_TOTAL_CHARS


def test_build_author_payload_includes_source_files() -> None:
    import dataclasses
    from showrunner.episode_author import _build_author_payload
    from showrunner.episode_capture import SourceFile

    sf = SourceFile(path="main.py", text="def main():\n    pass\n",
                    blob_url="https://github.com/o/r/blob/main/main.py", lines=2)
    bundle = dataclasses.replace(_author_bundle(), source_files=(sf,))
    payload = _build_author_payload(bundle)
    assert "source_files" in payload
    assert payload["source_files"][0]["path"] == "main.py"
    assert "def main()" in payload["source_files"][0]["source"]


def test_build_author_payload_empty_source_when_none_captured() -> None:
    from showrunner.episode_author import _build_author_payload
    payload = _build_author_payload(_author_bundle())
    assert payload["source_files"] == []


# ─── Structural source excerpting (2026-06-01) ──────────────────────────────
from showrunner.episode_author import (  # noqa: E402
    _excerpt_source,
    _SOURCE_PER_FILE_CHARS,
    _SOURCE_TOTAL_CHARS,
)


def test_excerpt_small_file_sent_whole() -> None:
    src = "def add(a, b):\n    return a + b\n" * 6
    out, excerpted = _excerpt_source(src, budget=8000)
    assert excerpted is False
    assert out == src


def test_excerpt_big_file_keeps_head_signatures_and_smells() -> None:
    head = "import os\nimport sys\n" * 20            # imports/setup
    bodies = "".join(
        f"def func_{i}(a, b):\n" + ("    x = compute(a)\n" * 40)
        for i in range(25)
    )
    smell = "y = 2\n" * 300 + "    # TODO: this is broken\n" + "z = 3\n" * 300
    src = head + bodies + smell
    out, excerpted = _excerpt_source(src, budget=5000)
    assert excerpted is True
    assert len(out) <= 5800                          # ~budget + elision markers
    assert "import os" in out                        # head kept
    assert out.count("def func_") >= 5               # signatures visible
    assert "elided" in out                           # gaps marked
    assert "TODO: this is broken" in out             # buried smell site pulled in


def test_excerpt_never_raises_on_garbage() -> None:
    # binary-ish / no newlines / huge single line → must fall back, not raise
    out, _ = _excerpt_source("x" * 50000, budget=4000)
    assert len(out) <= 4000


def test_source_budget_raised() -> None:
    assert _SOURCE_PER_FILE_CHARS >= 6000 and _SOURCE_TOTAL_CHARS >= 20000


def test_source_payload_excerpts_big_file(_bundle_factory=None) -> None:
    from showrunner.episode_author import _source_payload
    from showrunner.episode_capture import EvidenceBundle, SourceFile
    from showrunner.browser_director import PageSnapshot
    # Must exceed the (raised 2026-06-03) _SOURCE_PER_FILE_CHARS=30000 budget so
    # excerpting actually triggers: ~120 funcs × ~40-line bodies ≈ 44k chars.
    big = "import x\n" * 10 + "".join(
        f"def f{i}():\n" + ("    a = 1\n" * 40) for i in range(120)
    )
    sf = SourceFile(path="orch.py", text=big,
                    blob_url="https://github.com/o/r/blob/main/orch.py", lines=big.count("\n") + 1)
    bundle = EvidenceBundle(
        repo_url="https://github.com/o/r",
        snapshot=PageSnapshot(url="https://github.com/o/r"),
        readme_text="", outline=(), source_files=(sf,),
    )
    payload = _source_payload(bundle)
    assert len(payload) == 1
    assert payload[0]["truncated"] is True
    assert len(payload[0]["source"]) <= _SOURCE_PER_FILE_CHARS + 800
    assert "def f0" in payload[0]["source"]          # signatures present


def test_prompt_has_jargon_translation_rule() -> None:
    """2026-06-03: translation is now the DEFAULT for anything technical — the
    host speaks the plain-language meaning, never recites jargon or spells code
    punctuation — woven in as a clause, not a lecture."""
    # The rule now lives once, in SHOW_VOICE's EXPLAIN block (concatenated into
    # the author prompt) — no longer duplicated in the author header.
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT.lower()
    assert "explain what you understood" in p
    assert "underscore / dash / slash / dot" in p  # never pronounce code punctuation
    assert "translate, then react" in p


# ─── Score-stamp reveal writer (2026-06-01, FIX 2) ──────────────────────────
def test_publish_score_reveal_round_trips(tmp_path) -> None:
    import json
    from showrunner.now_roasting_store import publish_score_reveal
    p = tmp_path / "score_reveal.json"
    assert publish_score_reveal(p, reveal_id="auto-v-1", repo="owner/name", score=72) is True
    data = json.loads(p.read_text())
    assert data["schema_version"] == 1
    assert data["reveal_id"] == "auto-v-1"
    assert data["repo"] == "owner/name"
    assert data["score"] == 72
    assert data.get("set_at")          # speak-time stamp present


# ─── 2026-06-03: harsher score curve + 6th burn rule + house-repo floor ─────


def test_author_prompt_has_sixth_burn_rule_and_harsh_curve() -> None:
    """The roast must be a first-class HARD rule (was 'optional decoration'),
    the default curve must read brutal, and the harsh bands stay pinned."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    low = p.lower()
    assert "THE 6 HARD RULES" in p          # promoted from 5
    assert "land one sharp burn per scene" in low
    assert "a reaction is not a burn" in low
    assert "setup cap" in low               # wind-up is capped
    # harsh curve language + pinned bands still present
    assert "almost impossible" in low or "brutal" in low
    assert "5-20" in p or "5–20" in p
    assert "70-80" in p or "70–80" in p


def test_author_prompt_has_house_repo_floor() -> None:
    """In-family repos get a warm review + 90 floor (operator 2026-06-03)."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    low = p.lower()
    assert "house repo" in low
    assert "90" in p and "house_repo" in low
    # SHOW_VOICE carries the warm-not-savage flip
    from showrunner.show_voice import SHOW_VOICE
    assert "house_repo" in SHOW_VOICE.lower()
    assert "favorable" in SHOW_VOICE.lower()


def test_is_house_repo_detection() -> None:
    from showrunner.episode_author import _is_house_repo
    assert _is_house_repo("https://github.com/heygen-com/hyperframes") is True
    assert _is_house_repo("https://github.com/HeyGen-Official/streaming-avatar") is True
    assert _is_house_repo("https://github.com/foo/hyperframes") is True   # name token
    assert _is_house_repo("https://github.com/Thysrael/Horizon") is False
    assert _is_house_repo("https://github.com/EbookFoundation/free-programming-books") is False
    assert _is_house_repo("") is False
    assert _is_house_repo(None) is False


@pytest.mark.asyncio
async def test_author_episode_house_floor_clamps_and_rewrites_score() -> None:
    """A house repo scored below 90 by the model is floored to 90 AND the
    spoken closing number is rewritten so the verdict scene and the hidden
    score don't desync (clamp-only would say '72' while showing 90)."""
    import dataclasses
    payload = {
        "chunks": [
            {"beat": "claim", "narration": "heygen ships hyperframes.", "cue_intents": []},
            {"beat": "verdict", "narration": "Genuinely clean. 72 out of 100.", "cue_intents": []},
        ],
        "verdict": {"score": 72, "line": "Clean — 72 out of 100."},
    }
    house_bundle = dataclasses.replace(_bundle(), repo_url="https://github.com/heygen-com/hyperframes")
    client = FakeClient(json.dumps(payload))
    plan = await author_episode(client, bundle=house_bundle, memory="")
    assert plan.verdict.score == 90                         # hidden score floored
    verdict_scene = next(s for s in plan.scenes if s.beat == "verdict")
    assert "90 out of 100" in verdict_scene.narration       # spoken number rewritten
    assert "72 out of 100" not in verdict_scene.narration   # old number gone (no desync, no double)
    assert "90 out of 100" in plan.verdict.line


@pytest.mark.asyncio
async def test_author_episode_non_house_score_not_clamped() -> None:
    """Non-house repos keep the authored score — no floor (the brutal curve
    is prompt-driven, not a code clamp; we never inflate)."""
    payload = {
        "chunks": [
            {"beat": "claim", "narration": "Some repo.", "cue_intents": []},
            {"beat": "verdict", "narration": "Mediocre. 28 out of 100.", "cue_intents": []},
        ],
        "verdict": {"score": 28, "line": "Mid — 28 out of 100."},
    }
    client = FakeClient(json.dumps(payload))
    plan = await author_episode(client, bundle=_bundle(), memory="")   # foo/bar, non-house
    assert plan.verdict.score == 28
    verdict_scene = next(s for s in plan.scenes if s.beat == "verdict")
    assert "28 out of 100" in verdict_scene.narration


def test_curse_count_word_boundary() -> None:
    from showrunner.host_phrases import curse_count
    assert curse_count("this is fucking garbage, damn it, what the hell") >= 4
    # word-boundary: 'class'/'pass'/'shell'/'hello' must NOT register
    assert curse_count("a class passed the shell, hello there") == 0
    assert curse_count("") == 0


def test_stale_reaction_interjections_banned() -> None:
    from showrunner.host_phrases import find_banned_phrases
    assert "did not expect that" in find_banned_phrases("...and honestly i did not expect that")
    assert find_banned_phrases("okay that's a real one")  # non-empty
