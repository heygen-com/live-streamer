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
    assert "bouncer" in SHOW_VOICE.lower()
    assert "80" in SHOW_VOICE and "20" in SHOW_VOICE  # roast/respect ratio
    # banned narrator-isms present as a rule
    assert "let me click" in SHOW_VOICE.lower()
    assert "as an ai" in SHOW_VOICE.lower()
    # artifact-not-author safety
    assert "artifact" in SHOW_VOICE.lower()
    assert "identity" in SHOW_VOICE.lower() or "appearance" in SHOW_VOICE.lower()


def test_author_prompt_has_calibration_ladder_and_output_format() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    # calibration bands (harsh curve)
    assert "10-25" in p or "10–25" in p
    assert "70-85" in p or "70–85" in p
    # output contract
    assert '"chunks"' in p
    assert '"cue_intents"' in p
    assert '"verdict"' in p
    assert "score" in p and "line" in p
    # density contract
    assert "cue_intent" in p
    # includes the shared voice
    assert "bouncer" in p.lower()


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


def test_build_author_payload_handles_empty_memory_and_non_repo() -> None:
    snap = PageSnapshot(url="https://github.com/trending", repo_map=None)
    bundle = EvidenceBundle(repo_url="https://github.com/trending", snapshot=snap, readme_text="", outline=())
    payload = _build_author_payload(bundle, memory="")
    assert payload["anchors"] == []
    assert payload["about"] is None
    assert payload["memory"] == ""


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
    assert "Repo Roast Court" in client.calls[0]["system"]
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
