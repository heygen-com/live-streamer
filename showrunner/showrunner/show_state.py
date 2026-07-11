"""Deterministic show-state for the live streamer.

This is the Phase 1 layer of the mentor's layered memory architecture: a
compact, structured object that tracks what the show has already said and
done on the current repo arc. It is NOT a vector store. It is NOT a
generated summary. It is code-maintained typed state, deterministically
updated from event_log payloads after every committed scene.

The point is to give Claude a visible scoreboard so it stops repeating
itself across scenes. The shape is intentionally small — we want it
serialized into the user-turn JSON payload and read by Claude on every
plan call.

Producer (write):  `update_show_state(prev, just_committed_text, page)`
                   is called from autonomous_loop._mark_completed.
Consumer (read):   `RepoRoastState.to_payload()` is rendered into the
                   user-turn JSON in llm_scene_planner._render_user_turn_text.

Two other call sites read from this module:
- anti_repeat.check_narration() pulls used_phrases + recent narration
  texts to enforce the rejection of verbatim/near-verbatim repeats.
- safe_fallback.ViewportSafeFallbackSceneClient consults used_phrases
  to pick a fallback variant that doesn't repeat the freshest beat.

Beat extraction is INTENTIONALLY stupid (keyword regex). The point is
not perfect classification; the point is giving Claude a scoreboard.
Per mentor: "Beat extraction can start stupid and explicit … good
enough for v1."
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlparse


# Canonical beat labels. The streamer talks about a finite set of things
# per repo: the product claim, install/quickstart, examples, demo, docs,
# activity (issues/stars/etc.), and the final verdict. Each label maps to
# a keyword set used in the stupid-simple text-matcher below.
BEAT_LABELS: tuple[str, ...] = (
    "about_claim",
    "install",
    "examples",
    "demo",
    "docs",
    "activity",
    "verdict",
)

# README-substance beats (everything except `activity` = issues/PRs and
# `verdict` = the ruling). The README-first gate considers the overview
# "covered" once the avatar has engaged >= 2 of these — i.e. actually read
# into the README body across a couple of scenes.
_README_OVERVIEW_BEATS: frozenset[str] = frozenset({
    "about_claim", "install", "examples", "demo", "docs",
})

# Critique labels. Same idea — a small canonical list, matched with
# keyword regex, used to track which receipts the host has already used
# so they don't get reused two scenes later.
CRITIQUE_LABELS: tuple[str, ...] = (
    "missing_expected_output",
    "marketing_before_evidence",
    "buried_install",
    "empty_demo",
    "claim_vs_receipt_mismatch",
    "overpositioned_product",
    "empty_readme",
    "stale_activity",
    "badges_only",
    "good_quickstart",
    "good_docs",
)

# Cooldown rules. Some critique labels are reusable across scenes; some
# wear out fast. This map says "after using critique X, don't reuse for
# N completed scenes." Mentor's pattern: "available callbacks AND
# cooldowns."
CRITIQUE_COOLDOWN_SCENES: dict[str, int] = {
    "missing_expected_output": 3,
    "marketing_before_evidence": 3,
    "buried_install": 3,
    "empty_demo": 3,
    "claim_vs_receipt_mismatch": 3,
    "overpositioned_product": 3,
    "empty_readme": 3,
    "stale_activity": 3,
    "badges_only": 3,
    "good_quickstart": 2,
    "good_docs": 2,
}


# Phrase n-gram length used to detect "used_phrases" across scenes.
# 4-grams catch verbatim quotes and "three-line install with copy button"
# style structural repeats, but don't fire on common bigrams like
# "the install" / "this page".
PHRASE_NGRAM_SIZE = 5

# Cap how many distinct used_phrases we keep per repo arc — bounded so
# the show_state payload stays small and the n-gram search stays cheap.
MAX_USED_PHRASES = 60


@dataclass(frozen=True)
class ChatMention:
    """A chat message waiting to be acknowledged by the host."""

    user: str
    message: str
    priority: str = "comment"  # "repo_submission" | "question" | "comment"
    acknowledged: bool = False
    received_at_scene: int = 0


@dataclass(frozen=True)
class RepoRoastState:
    """Compact scoreboard for the current repo arc.

    Every field is bounded. Tuples are clipped at small caps so the
    JSON payload sent to the LLM stays small. Mutations go through
    `replace(...)` — the dataclass is frozen so callers can't mutate
    in-place by accident.
    """

    # Page-identity fields — derived from the current PageSnapshot/repo_map.
    current_repo: str | None = None  # "owner/name" when on a GitHub repo arc
    current_page_kind: str = "other"  # repo_root | readme | homepage | docs | search | other
    phase: str = "claim"  # claim | install | examples | demo | docs | activity | verdict

    # Coverage scoreboard.
    covered_beats: tuple[str, ...] = ()
    used_critiques: tuple[str, ...] = ()
    used_phrases: tuple[str, ...] = ()
    running_verdict: str | None = None  # "leaning_ship_it" | "leaning_needs_receipts" | None
    open_questions: tuple[str, ...] = ()

    # Next-move guidance derived from current_page_kind + covered_beats.
    next_candidate_beats: tuple[str, ...] = ()
    forbidden_next_beats: tuple[str, ...] = ()

    # Callback cooldowns. Key = critique label. Value = scenes until reusable.
    # Decremented every completed scene; entries at 0 are dropped.
    callback_cooldowns: dict[str, int] = field(default_factory=dict)

    # Pending chat (Phase 4 placeholder; producer is out of scope for now).
    pending_chat_mentions: tuple[ChatMention, ...] = ()

    # Counters for diagnostics / forbidden-list bookkeeping.
    scenes_on_current_repo: int = 0

    # Phase 3a — demo-evidence tracking. `demo_seen` flips true the
    # first time the avatar lands on a `demo` page kind. `demo_inspected`
    # flips true only after a non-fallback / non-handoff scene fires
    # at least one concrete critique while on the demo page — i.e., the
    # host actually pointed at something on screen rather than just
    # waiting / scrolling / handing off. These feed the verdict-
    # eligibility scorer; 3b will use them to block premature verdicts.
    demo_seen: bool = False
    demo_inspected: bool = False

    # GitHub Repo Roast Mode — README-first sequencing. Sticky per repo
    # (reset on repo change). Flips true once the avatar has actually
    # engaged the README OVERVIEW: covered the about/pitch beat AND gotten
    # into substance (install/examples/demo/docs). Until then, file-tree
    # spelunking (opening /tree/ folders or /blob/ files) is blocked — the
    # README body is the main exhibit; the tree is secondary evidence.
    readme_overview_done: bool = False

    def to_payload(self) -> dict[str, Any]:
        """Render into the small JSON block Claude sees on every plan call.

        Kept compact — this lives in every user turn alongside repo_map.
        Anything we drop here is something Claude will not see.
        """
        # Local import to avoid circular dependency at module load
        # (verdict_eligibility reads RepoRoastState).
        from .verdict_eligibility import verdict_eligible
        eligibility = verdict_eligible(self)
        return {
            "current_repo": self.current_repo,
            "current_page_kind": self.current_page_kind,
            "phase": self.phase,
            "covered_beats": list(self.covered_beats),
            "used_critiques": list(self.used_critiques),
            "used_phrases_recent": list(self.used_phrases[:12]),
            "running_verdict": self.running_verdict,
            "open_questions": list(self.open_questions[:5]),
            "next_candidate_beats": list(self.next_candidate_beats),
            "forbidden_next_beats": list(self.forbidden_next_beats),
            "callback_cooldowns": dict(self.callback_cooldowns),
            "pending_chat_mentions": [
                {
                    "user": m.user,
                    "message": m.message[:140],
                    "priority": m.priority,
                    "acknowledged": m.acknowledged,
                }
                for m in self.pending_chat_mentions
                if not m.acknowledged
            ],
            "scenes_on_current_repo": self.scenes_on_current_repo,
            "demo_seen": self.demo_seen,
            "demo_inspected": self.demo_inspected,
            "readme_overview_done": self.readme_overview_done,
            "verdict_eligibility": eligibility.to_payload(),
            "usage": (
                "This is the live scoreboard for the current repo arc. "
                "Pick a beat from next_candidate_beats that is NOT in "
                "covered_beats. Avoid critiques listed in callback_cooldowns. "
                "Do not reuse phrases from used_phrases_recent — pick a new "
                "angle or move the camera to new evidence. "
                "verdict_eligibility shows whether a verdict scene is grounded "
                "in enough evidence — if `allowed` is false, do not author a "
                "verdict scene yet; cover the missing categories first. "
                "If next_candidate_beats is empty OR every remaining beat would "
                "require evidence this page does not have (e.g. 'demo' on a repo "
                "with no demo, 'examples' with no examples folder), end this "
                "scene with a final-shot navigate/click to a different repo OR "
                "a final verdict scene if verdict_eligibility.allowed is true. "
                "Staying on a repo with nothing left to cover produces stale beats."
            ),
        }


# ─── Beat extraction (stupid by design) ───────────────────────────────

# Keyword sets, lowercased. Order matters: first match wins so we can
# express priorities (verdict > docs > examples > demo > install > ...
# so that a sentence mentioning "verdict on the install" gets tagged
# verdict, not install).
#
# Matching is WORD-BOUNDARY (regex \b...\b), not raw substring. This
# stops common false-positives the prior substring matcher fired on:
#   - "guide" matching "guided tours" → no longer marks docs
#   - "screenshot" matching "expected output screenshot" → no longer marks demo
# In addition, every match is checked against a negation guard
# (`_NEGATION_TOKENS`): if the match is preceded by "no"/"not"/"never"
# within the last two tokens, it is skipped. This is what stops the
# host's own scout-handoff phrase "No verdict yet, no fake confidence"
# from registering as a verdict beat. The guard is narrow on purpose —
# it covers the live-traced template phrases without trying to be a
# general NLP negation parser.
#
# Demo keywords intentionally exclude bare `hero`/`video`/`screenshot`
# because those words appear in many non-demo contexts (image of a
# screenshot, hero of the README, marketing video). The remaining
# keywords still match the legitimate demo signals (`demo`, `demo video`,
# `landing page`, `homepage`, `interactive demo`).
_BEAT_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("verdict", ("verdict", "ship it", "needs receipts", "investor theater",
                 "blazer", "grandma with claude code", "final call", "rating")),
    ("activity", ("issues", "open issue", "stars", "fork", "branch",
                  "last commit", "stale", "maintained", "activity")),
    ("docs", ("docs", "documentation", "api reference", "guide", "guides",
              "tutorial")),
    ("examples", ("example", "examples", "sample", "samples", "snippet",
                  "snippets")),
    ("demo", ("demo", "demo video", "homepage", "landing page",
              "interactive demo")),
    ("install", ("install", "installation", "quickstart", "quick start",
                 "setup", "set up", "getting started", "pip install",
                 "npm install", "uv add", "first command")),
    ("about_claim", ("about", "claim", "pitch", "tagline", "description",
                     "what it does", "what this project does")),
]

# Critiques keyed by canonical label. Same priority logic.
_CRITIQUE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("missing_expected_output",
        ("expected output", "what success looks like", "what 'success' looks like",
         "know it worked", "know the graph built", "first-timer", "what success looks")),
    ("buried_install",
        ("buried under", "scroll for the basics", "after a philosophy",
         "before the install", "no install command", "five-step prerequisites",
         "prerequisites wall")),
    ("marketing_before_evidence",
        ("marketing video", "brand strategy", "manifesto", "wearing a blazer",
         "victory lap", "pitch territory", "marketing copy", "marketing material",
         "before evidence", "before the product")),
    ("empty_demo",
        ("doesn't show", "does not show", "doesn’t show", "demo theater",
         "blank demo", "empty demo")),
    ("claim_vs_receipt_mismatch",
        ("filing in different lawsuits", "claim vs receipt", "claim versus",
         "actively maintained", "no label", "no labels")),
    ("overpositioned_product",
        ("wishlist", "graph database, a vector", "agent runtime", "pick one")),
    ("empty_readme",
        ("paragraph and a logo", "empty readme", "readme is a paragraph",
         "logo", "twenty minutes")),
    ("stale_activity",
        ("four months ago", "no commits in", "no activity", "abandoned",
         "stale repo", "stale project")),
    ("badges_only",
        ("three badges", "badge collection", "badges at the top", "badges and zero")),
    ("good_quickstart",
        ("three lines", "three-line", "three line", "copy-pasteable", "copy paste",
         "clean install", "three commands", "three claude code", "ship it on the install",
         "copy button", "three-line install")),
    ("good_docs",
        ("good docs", "docs are clean", "docs are clear", "well-documented")),
]


_NEGATION_TOKENS: frozenset[str] = frozenset({"no", "not", "never", "without"})


def _compile_keyword_patterns(
    groups: list[tuple[str, tuple[str, ...]]],
) -> list[tuple[str, tuple[re.Pattern[str], ...]]]:
    """Compile each keyword to a word-boundary regex at import time.

    Multi-word keywords ("quick start", "three line install") still
    compile cleanly — the boundary anchors apply to the outer ends of
    the literal phrase, and internal spaces are matched verbatim.
    """
    out: list[tuple[str, tuple[re.Pattern[str], ...]]] = []
    for label, keywords in groups:
        patterns = tuple(
            re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE) for kw in keywords
        )
        out.append((label, patterns))
    return out


_BEAT_PATTERNS = _compile_keyword_patterns(_BEAT_KEYWORDS)
_CRITIQUE_PATTERNS = _compile_keyword_patterns(_CRITIQUE_KEYWORDS)
_NEGATION_LOOKBACK_TOKENS = 2


def _has_unnegated_match(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    """True iff any pattern matches `text` AND the match is not negated.

    A match is treated as negated when one of {"no", "not", "never",
    "without"} appears in the last two whitespace-separated tokens
    immediately before the match. The window is intentionally narrow:
    it catches the host's template "no verdict yet" / "no fake
    confidence" / "no install command" without trying to handle
    long-range negation.
    """
    for pattern in patterns:
        for match in pattern.finditer(text):
            before = text[: match.start()].lower()
            tokens = re.findall(r"[a-z']+", before)
            tail = tokens[-_NEGATION_LOOKBACK_TOKENS:]
            if any(token in _NEGATION_TOKENS for token in tail):
                continue
            return True
    return False


def extract_beats(text: str) -> tuple[str, ...]:
    """Return the canonical beat labels that match `text`.

    Stupid word-boundary matcher with a narrow negation guard. Lowers
    input, scans `_BEAT_PATTERNS` in priority order, returns labels in
    order of first appearance. Matches preceded by a negation token
    inside `_NEGATION_LOOKBACK_TOKENS` are ignored — that's what makes
    "No verdict yet" not score as a verdict beat.
    """
    found: list[str] = []
    for label, patterns in _BEAT_PATTERNS:
        if _has_unnegated_match(text, patterns):
            if label not in found:
                found.append(label)
    return tuple(found)


def extract_critiques(text: str) -> tuple[str, ...]:
    """Return canonical critique labels matching `text`.

    Same word-boundary + negation-guard discipline as `extract_beats`,
    so phrases like "not investor theater" do not mark a critique
    that the host explicitly disclaimed.
    """
    found: list[str] = []
    for label, patterns in _CRITIQUE_PATTERNS:
        if _has_unnegated_match(text, patterns):
            if label not in found:
                found.append(label)
    return tuple(found)


def extract_phrases(text: str, *, ngram: int = PHRASE_NGRAM_SIZE) -> tuple[str, ...]:
    """Return n-grams from `text` for repetition detection.

    Lowercased, contiguous, deduped. n-grams are stored space-joined.
    Tokens are word-only and HYPHENS ARE TREATED AS SPACES so that
    "three-line install" and "three line install" tokenize the same.
    This matters: a scene that says "three-line Claude Code install" and
    a follow-up that says "three Claude Code commands" should be
    recognised as orbiting the same phrase, not slipping past on
    tokenization differences.
    """
    normalised = text.lower().replace("-", " ")
    tokens = re.findall(r"[a-z][a-z']*", normalised)
    if len(tokens) < ngram:
        return ()
    seen: list[str] = []
    out_set: set[str] = set()
    for i in range(len(tokens) - ngram + 1):
        gram = " ".join(tokens[i : i + ngram])
        if gram in out_set:
            continue
        out_set.add(gram)
        seen.append(gram)
    return tuple(seen)


# ─── Page-kind classification ─────────────────────────────────────────


def classify_page_kind(url: str | None, title: str | None = None) -> str:
    """Best-effort kind from URL + title. Heuristic, not authoritative."""
    if not url:
        return "other"
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")

    if host == "github.com":
        # /{owner}/{name}/?... -> repo_root.
        # /{owner}/{name}/blob/.../README.md -> readme.
        # /{owner}/{name}/tree/... -> repo_root (file tree).
        # /{owner}/{name}/issues -> activity.
        # /{owner}/{name}/wiki -> docs.
        parts = [p for p in path.split("/") if p]
        non_repo_owners = {
            "settings", "marketplace", "explore", "topics", "trending",
            "features", "pricing", "enterprise", "security",
            "notifications", "issues", "pulls", "search", "login", "join",
            "logout", "signup", "codespaces",
        }
        if len(parts) >= 2 and parts[0].lower() not in non_repo_owners:
            tail = parts[2:]
            if not tail:
                return "repo_root"
            if "readme" in (segment.lower() for segment in tail) or any(
                segment.lower().endswith(".md") for segment in tail
            ):
                return "readme"
            if tail[0].lower() in {"issues", "pulls", "discussions"}:
                return "activity"
            if tail[0].lower() in {"wiki", "docs"}:
                return "docs"
            return "repo_root"
        if parts and parts[0].lower() in {"trending", "topics", "explore", "search"}:
            return "search"
        return "other"

    if "docs." in host or "/docs" in path or "/documentation" in path:
        return "docs"
    if any(host.endswith(d) for d in ("readthedocs.io", "readthedocs.com")):
        return "docs"
    if "demo" in (title or "").lower() or "demo" in path.lower():
        return "demo"
    return "homepage"


# ─── Beat-menu derivation ────────────────────────────────────────────


def derive_beat_menu(
    *,
    current_page_kind: str,
    covered_beats: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (next_candidate_beats, forbidden_next_beats) given context.

    The host gets a small menu of moves, not a fixed railroad. We say
    "these are open" and "these are already covered for this page; pick
    something new or move the camera." Mentor: "Make repo review a
    flexible menu, not a fixed railroad."
    """
    # Menu by current_page_kind. Order matters — earlier beats are
    # preferred (the host has a sensible default cadence).
    menus: dict[str, tuple[str, ...]] = {
        "repo_root": ("about_claim", "install", "examples", "demo", "docs", "verdict"),
        "readme": ("install", "examples", "demo", "docs", "verdict"),
        "homepage": ("about_claim", "demo", "install", "verdict"),
        "docs": ("examples", "install", "verdict"),
        "demo": ("demo", "verdict"),
        "activity": ("activity", "verdict"),
        "search": ("about_claim",),
        "other": ("about_claim", "install", "examples", "demo", "verdict"),
    }
    full_menu = menus.get(current_page_kind, menus["other"])
    next_candidates = tuple(beat for beat in full_menu if beat not in covered_beats)
    forbidden = tuple(beat for beat in full_menu if beat in covered_beats)
    return next_candidates, forbidden


# ─── Producer: update state from a just-spoken segment ────────────────


# Scene sources we treat as "real LLM-authored content" for the purpose
# of marking demo_inspected. Anything else (fallback, scout_handoff) is
# scaffolding — it can be ON the demo page but it doesn't count as the
# host actually inspecting the demo.
_INSPECTION_BLOCKING_SOURCES: frozenset[str] = frozenset({"safe_fallback", "scout_handoff"})


def update_show_state(
    prev: RepoRoastState,
    *,
    spoken_text: str,
    repo_owner_name: str | None,
    page_url: str | None,
    page_title: str | None = None,
    scene_source: str | None = None,
) -> RepoRoastState:
    """Return a new state after one scene committed.

    Pure function. Caller passes the spoken narration, the repo identity
    if known (owner/name from repo_map), and the current page URL/title.
    `scene_source` is `SegmentPlan.source` (e.g. "safe_fallback" /
    "scout_handoff" / None for primary LLM scenes) — used to gate
    demo_inspected so scaffolding scenes don't falsely mark the demo
    as inspected.
    """
    new_page_kind = classify_page_kind(page_url, page_title)

    # Repo identity transition: if we navigated to a different repo,
    # reset the per-repo scoreboard.
    if repo_owner_name and repo_owner_name != prev.current_repo:
        base = RepoRoastState(
            current_repo=repo_owner_name,
            current_page_kind=new_page_kind,
        )
    else:
        # Decrement and prune callback cooldowns now that another scene
        # has completed.
        next_cooldowns = {
            label: count - 1
            for label, count in prev.callback_cooldowns.items()
            if count - 1 > 0
        }
        base = replace(
            prev,
            current_page_kind=new_page_kind,
            callback_cooldowns=next_cooldowns,
        )

    # Extract from the narration.
    new_beats = extract_beats(spoken_text)
    new_critiques = extract_critiques(spoken_text)
    new_phrases = extract_phrases(spoken_text)

    # Merge into the scoreboard, bounded.
    covered = _merge_bounded(base.covered_beats, new_beats, cap=len(BEAT_LABELS))
    used_critiques = _merge_bounded(base.used_critiques, new_critiques, cap=len(CRITIQUE_LABELS))
    used_phrases = _merge_bounded(base.used_phrases, new_phrases, cap=MAX_USED_PHRASES, recent_first=True)

    # Critiques fired this scene go onto cooldown.
    cooldowns = dict(base.callback_cooldowns)
    for critique in new_critiques:
        cooldowns[critique] = CRITIQUE_COOLDOWN_SCENES.get(critique, 3)

    # Phase progression: take the most advanced beat we've covered so
    # far on this repo as the current "phase". Mentor: phase is a coarse
    # progress signal, not a hard state machine.
    phase_order = ["claim", "install", "examples", "demo", "docs", "activity", "verdict"]
    phase_for_beat = {
        "about_claim": "claim",
        "install": "install",
        "examples": "examples",
        "demo": "demo",
        "docs": "docs",
        "activity": "activity",
        "verdict": "verdict",
    }
    candidate_phases = [phase_for_beat[b] for b in covered if b in phase_for_beat]
    if candidate_phases:
        phase = max(candidate_phases, key=phase_order.index)
    else:
        phase = base.phase

    # Verdict tilt — coarse. Looks for sentiment keywords.
    running_verdict = _running_verdict(spoken_text, fallback=base.running_verdict)

    # Beat menu derivation.
    next_candidates, forbidden = derive_beat_menu(
        current_page_kind=new_page_kind, covered_beats=covered
    )

    # Demo evidence tracking. demo_seen flips once the camera has
    # actually been on a demo page. demo_inspected requires (a) the
    # current scene is on a demo page, (b) it isn't scaffolding, and
    # (c) the host fired at least one critique label — i.e., narrated
    # something specific about what's on screen.
    is_demo_page = new_page_kind == "demo"
    is_real_authoring = scene_source not in _INSPECTION_BLOCKING_SOURCES
    demo_seen = base.demo_seen or is_demo_page
    demo_inspected = base.demo_inspected or (
        is_demo_page and is_real_authoring and bool(new_critiques)
    )

    # README-first sequencing (sticky per repo). Overview is "done" once
    # the avatar has engaged at least TWO distinct README-substance beats
    # (pitch/about, what-it-does, install, examples, demo, docs) — i.e.
    # spent a couple of scenes actually reading the README body, not just
    # landed on the repo. `extract_beats` yields one dominant beat per
    # scene, so this naturally requires ~2 README scenes before file-tree
    # spelunking is unlocked. Before this, the README-first gate blocks it.
    readme_overview_done = base.readme_overview_done or (
        len(set(covered) & _README_OVERVIEW_BEATS) >= 2
    )

    return replace(
        base,
        current_page_kind=new_page_kind,
        phase=phase,
        covered_beats=covered,
        used_critiques=used_critiques,
        used_phrases=used_phrases,
        running_verdict=running_verdict,
        next_candidate_beats=next_candidates,
        forbidden_next_beats=forbidden,
        callback_cooldowns=cooldowns,
        scenes_on_current_repo=base.scenes_on_current_repo + 1,
        demo_seen=demo_seen,
        demo_inspected=demo_inspected,
        readme_overview_done=readme_overview_done,
    )


def _merge_bounded(
    existing: tuple[str, ...],
    new: tuple[str, ...],
    *,
    cap: int,
    recent_first: bool = False,
) -> tuple[str, ...]:
    """Merge `new` items into `existing`, deduped, bounded to `cap`.

    By default newest items go at the end (FIFO append). If `recent_first`,
    newest items go at the front and oldest are dropped first — used for
    used_phrases so the most recent phrases are the ones Claude actually
    sees in the truncated payload.
    """
    if recent_first:
        merged: list[str] = []
        seen: set[str] = set()
        for item in list(new) + list(existing):
            if item in seen:
                continue
            seen.add(item)
            merged.append(item)
            if len(merged) >= cap:
                break
        return tuple(merged)

    out = list(existing)
    seen = set(out)
    for item in new:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    if len(out) > cap:
        out = out[-cap:]
    return tuple(out)


_POSITIVE_VERDICT_KEYWORDS = (
    "ship it", "genuinely good", "clean", "earns the pitch", "well-documented",
    "this works", "real receipt", "actually works",
)
_NEGATIVE_VERDICT_KEYWORDS = (
    "needs receipts", "investor theater", "blazer", "manifesto", "no install",
    "demo theater", "wishlist", "marketing video", "filing in different lawsuits",
)

_POSITIVE_VERDICT_PATTERNS = tuple(
    re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)
    for kw in _POSITIVE_VERDICT_KEYWORDS
)
_NEGATIVE_VERDICT_PATTERNS = tuple(
    re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)
    for kw in _NEGATIVE_VERDICT_KEYWORDS
)


def _count_unnegated_hits(text: str, patterns: tuple[re.Pattern[str], ...]) -> int:
    """Count word-boundary hits that are not negated.

    Same negation discipline as `_has_unnegated_match`, but a count
    instead of a bool so the running-verdict tally can compare hit
    weights for positive vs. negative phrases. Without this, the host
    saying 'That is not investor theater' would tally as a negative
    hit even though the sentence is exonerating the page.
    """
    total = 0
    for pattern in patterns:
        for match in pattern.finditer(text):
            before = text[: match.start()].lower()
            tokens = re.findall(r"[a-z']+", before)
            tail = tokens[-_NEGATION_LOOKBACK_TOKENS:]
            if any(token in _NEGATION_TOKENS for token in tail):
                continue
            total += 1
    return total


def _running_verdict(text: str, *, fallback: str | None) -> str | None:
    hits_pos = _count_unnegated_hits(text, _POSITIVE_VERDICT_PATTERNS)
    hits_neg = _count_unnegated_hits(text, _NEGATIVE_VERDICT_PATTERNS)
    if hits_pos > hits_neg and hits_pos > 0:
        return "leaning_ship_it"
    if hits_neg > hits_pos and hits_neg > 0:
        return "leaning_needs_receipts"
    return fallback
