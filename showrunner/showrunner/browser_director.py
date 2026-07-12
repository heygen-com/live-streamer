"""Safe browser-director primitives for autonomous show scenes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlparse

from .browser_targets import (
    BrowserTargetError,
    find_viewport_element_for_target,
    resolve_element_index_target,
    viewport_element_is_navigation,
)
from .cues import VIEWPORT_CHANGING_OPS, BrowserCue
from .segment_plan import SegmentCue, SegmentPlan
from .trending_map import TrendingMap


class BrowserSceneError(ValueError):
    """Raised when a scene request cannot be safely compiled."""


class SiteTier(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class BlockerType(StrEnum):
    COOKIE_BANNER = "cookie_banner"
    AUTH_WALL = "auth_wall"
    CAPTCHA = "captcha"
    BOT_WALL = "bot_wall"
    PAYWALL = "paywall"
    AD_OVERLAY = "ad_overlay"


class DirectorAction(StrEnum):
    PROCEED = "proceed"
    DISMISS_COOKIE = "dismiss_cookie"
    DISMISS_OVERLAY = "dismiss_overlay"
    READ_ONLY = "read_only"
    SWITCH_SOURCE = "switch_source"


@dataclass(frozen=True)
class DirectorPolicy:
    green_domains: frozenset[str] = frozenset({
        "127.0.0.1",
        "localhost",
        "github.com",
        "docs.github.com",
        "docs.browserbase.com",
        "docs.browser-use.com",
        "playwright.dev",
        "wikipedia.org",
        "en.wikipedia.org",
        "arxiv.org",
        "google.com",
        "www.google.com",
    })
    red_domains: frozenset[str] = frozenset({
        "accounts.google.com",
        "checkout.stripe.com",
        "paypal.com",
        "www.paypal.com",
        "x.com",
        "twitter.com",
        "facebook.com",
        "www.facebook.com",
        "instagram.com",
        "www.instagram.com",
        "tiktok.com",
        "www.tiktok.com",
    })
    red_path_terms: frozenset[str] = frozenset({
        "login",
        "signin",
        "sign-in",
        "signup",
        "sign-up",
        "checkout",
        "cart",
        "billing",
        "payment",
        "settings",
        "account",
    })
    allowed_schemes: frozenset[str] = frozenset({"http", "https", "file"})
    # 3c: hosts where the avatar may click benign UI buttons
    # (NEXT / GOT IT / CLOSE / DON'T SHOW AGAIN / SKIP / OK / etc.)
    # even though the host is YELLOW-tier. Empty by default; an
    # operator can opt specific demo/homepage domains in through
    # config or a constructor override. This is what lets the host
    # actually inspect a demo on camera (dismiss onboarding, click
    # NEXT, then narrate the revealed product) without us promoting
    # the entire domain to GREEN (which would also allow `type` and
    # arbitrary form interaction we don't want yet).
    public_interactive_hosts: frozenset[str] = frozenset()
    # 3d-1: hard host lock for the run. When non-empty, ALL
    # page-changing cues (navigate/navigate_address_bar/google_search/
    # new_tab) must point at one of these hosts (exact or subdomain).
    # Independent of public_interactive_hosts: lock controls WHERE
    # the avatar can be; public_interactive_hosts controls what
    # clicks are allowed on YELLOW pages. Empty = no lock (legacy).
    # The runner sets this from SHOWRUNNER_LOCK_TO_HOST; default is
    # `{"github.com"}` per operator request — v1 is GitHub-only.
    locked_hosts: frozenset[str] = frozenset()


# Benign UI button labels — modal/onboarding controls the avatar may
# click on YELLOW-tier `public_interactive_hosts` without us
# promoting the whole domain. Lowercased; matched case-insensitively
# against either the cue target's literal text (text=NEXT) or the
# visible element's `text` field (element:N lookup).
#
# Conservatively scoped: no "Buy", "Sign in", "Submit", "Subscribe" —
# anything that could complete a transaction or hand over data.
# Operator review (post-3c): `accept`, `agree`, `i agree` were dropped
# even though they're host-whitelisted — "accept" can show up on
# cookie/ToS / arbitration banners, and we don't want the avatar
# agreeing to anything on stream. The remaining set is dismissive
# UI only (close, skip, dismiss) and tutorial-flow controls
# (next, continue, start tour, got it).
BENIGN_UI_BUTTON_LABELS: frozenset[str] = frozenset({
    "next",
    "got it",
    "skip",
    "skip tour",
    "skip intro",
    "close",
    "dismiss",
    "ok",
    "okay",
    "continue",
    "don't show again",
    "dont show again",
    "do not show again",
    "later",
    "maybe later",
    "no thanks",
    "start tour",
    "get started",
    "x",
    "×",  # the literal close glyph
})


@dataclass(frozen=True)
class RepoAnchor:
    """One named, addressable point inside a structured page (currently GitHub).

    Anchors give the LLM a finite, validated vocabulary for cues like
    `scroll_to_anchor`. The LLM picks `id`; the executor resolves `selector`
    against the LIVE DOM at fire time (never trusts a stale x/y from
    planning time). Mentor was explicit on this — see Diff C spec.

    `kind` values:
      - `readme_heading`        — h1/h2/h3 inside the rendered README block
      - `about_description`     — the repo's About sidebar blurb
      - `homepage_link`         — the homepage URL link in the About sidebar
      - `readme_root`           — top of the README block itself
    """

    id: str
    kind: str
    label: str
    selector: str


@dataclass(frozen=True)
class RepoFileTreeEntry:
    """One top-level entry from a GitHub repo's file tree.

    Surfaces the names + kinds the host can SEE without scrolling.
    The host can reference them by exact name ("examples/", "Cargo.toml")
    so narration grounds in observable structure, not invented files.
    """

    name: str
    kind: str  # "dir" | "file"


@dataclass(frozen=True)
class RepoActivity:
    """Light maintenance signals scraped from the repo root sidebar."""

    last_commit_text: str | None = None  # e.g. "3 days ago"
    open_issues_text: str | None = None  # e.g. "47"
    open_prs_text: str | None = None     # e.g. "3"
    releases_text: str | None = None     # e.g. "12 tags"


@dataclass(frozen=True)
class RepoMap:
    """Structured snapshot of a GitHub repo page.

    Populated by `browser_scout` when the URL matches a repo. The LLM gets
    this in its user message; the director validates `cue.target` against
    `anchors` for ops like `scroll_to_anchor`; the executor resolves anchor
    `selector` fresh at fire time.

    Phase 3a additions (`file_tree`, `has_docs_folder`, `has_examples_folder`,
    `package_files`, `activity`) feed the verdict-eligibility scorer and
    give the host concrete grounding for examples/docs/maintenance beats.
    All fields default to empty so older call sites still construct.
    """

    owner: str
    name: str
    about: str | None = None
    homepage_url: str | None = None
    anchors: tuple[RepoAnchor, ...] = ()
    file_tree: tuple[RepoFileTreeEntry, ...] = ()
    has_docs_folder: bool = False
    has_examples_folder: bool = False
    package_files: tuple[str, ...] = ()
    activity: RepoActivity | None = None


@dataclass(frozen=True)
class PageSnapshot:
    url: str
    title: str = ""
    visible_text: str = ""
    viewport_text: str = ""
    viewport_elements: tuple[dict, ...] = ()
    scroll_state: dict[str, object] = field(default_factory=dict)
    visible_buttons: tuple[str, ...] = ()
    repo_map: RepoMap | None = None
    trending_map: TrendingMap | None = None


@dataclass(frozen=True)
class PageAssessment:
    url: str
    tier: SiteTier
    blockers: tuple[BlockerType, ...] = ()
    action: DirectorAction = DirectorAction.PROCEED
    reason: str = ""

    @property
    def can_click(self) -> bool:
        return self.tier == SiteTier.GREEN and self.action in {DirectorAction.PROCEED, DirectorAction.DISMISS_COOKIE}

    @property
    def can_type(self) -> bool:
        return self.tier == SiteTier.GREEN and self.action == DirectorAction.PROCEED


@dataclass(frozen=True)
class CuriosityIntent:
    """LLM-emitted optional follow-up actions inside a scene.

    Each intent maps to one or two extra timed cues at the end of the
    scene's narration. The director compiles these into BrowserCues with
    matching anchor phrases so the existing word-tracker path fires them
    on the spoken beat.
    """

    kind: str  # one of: back, forward, new_tab, switch_tab
    url: str | None = None  # for new_tab: the URL to open
    tab_target: str | None = None  # for switch_tab: index or URL substring
    label: str | None = None  # short human label for narration / anchor


@dataclass(frozen=True)
class AuthoredCue:
    """One cue anchored inside an authored shot's narration."""

    cue: "BrowserCue"
    anchor: str | None = None
    occurrence: int = 1


@dataclass(frozen=True)
class AuthoredShot:
    """One spoken fragment in an LLM-authored multi-step scene.

    The primary `cue` plus optional `extra_cues` can all fire during the same
    narration fragment. This lets the browser behave like a human operator
    without forcing the LLM to create tiny narration fragments just to move the
    cursor, scroll, point, or click.
    """

    narration: str
    cue: "BrowserCue"  # forward reference; resolved at runtime
    anchor: str | None = None
    occurrence: int = 1
    extra_cues: tuple[AuthoredCue, ...] = ()


@dataclass(frozen=True)
class BrowserSceneRequest:
    url: str
    topic: str
    highlight: str | None = None
    fallback_url: str | None = None
    source_label: str = "web"
    snapshot: PageSnapshot | None = None
    desired_click: str | None = None
    desired_type_target: str | None = None
    desired_type_value: str | None = None
    curiosity_intents: tuple[CuriosityIntent, ...] = ()
    authored_shots: tuple[AuthoredShot, ...] = ()


_TEMPLATE_INTROS: tuple[str, ...] = (
    "Pulling up {topic} now",
    "Let me check out {topic}",
    "Heading over to {topic}",
    "Opening {topic} now",
    "Loading up {topic}",
    "Taking a look at {topic}",
    "Bringing up {topic}",
    "Switching over to {topic}",
)

_TEMPLATE_INSPECT: tuple[str, ...] = (
    " while I poke around.",
    " to see what's interesting.",
    " for a closer look.",
    " and walking through what's there.",
    " to read through the highlights.",
    "; the goods are usually near the top.",
)

_PADDING_CLAUSES: tuple[str, ...] = (
    "I will keep the claim visible while I separate actual evidence from confident fog.",
    "Viewers should see the receipt before I give the verdict.",
    "Then we leave one repair note and move on.",
    "No ceremony, just the page.",
)


# Per-op default lead_ms compensation. Each browser action takes a finite
# amount of time to visibly execute (cursor travel, click animation, type
# rhythm). Without compensation, a marker fires "on the spoken word" but
# the visible action lands 300-1500ms later. Negative lead_ms makes the
# marker fire BEFORE the word so the visible result lands on the word.
# Empirical estimates from BrowserExecutor; tune if real-canary observation
# shows drift in one direction.
_LEAD_MS_DEFAULTS: dict[str, int] = {
    "click": -700,
    "type": -200,
    "highlight": -300,
    "point": -300,
    "scroll": -150,
    "navigate": 0,         # narration says "opening X"; page load can take its time
    "back": 0,
    "forward": 0,
    "new_tab": 0,
    "close_tab": 0,
    "switch_tab": -50,
}


def _with_default_lead(cue: BrowserCue) -> BrowserCue:
    """Apply per-op default lead_ms compensation.

    Negative explicit leads are preserved. Positive authored leads are
    normalized away because WordTracker already schedules marker timing;
    delaying again in the browser layer makes visual actions arrive late.
    """
    if cue.lead_ms < 0:
        return cue
    default = _LEAD_MS_DEFAULTS.get(cue.op, 0)
    if default == cue.lead_ms:
        return cue
    return BrowserCue(op=cue.op, target=cue.target, value=cue.value, lead_ms=default)


def _resolve_authored_cue_target(cue: BrowserCue, snapshot: PageSnapshot | None, *, shot_index: int) -> BrowserCue:
    if snapshot is None or not cue.target:
        return cue
    # scroll_to_anchor: rewrite cue.value to carry the anchor's live-DOM
    # selector. We keep cue.target as the anchor id for logging /
    # diagnostics; the executor uses cue.value as the Playwright selector
    # at fire time and resolves it against the live DOM (no frozen coords).
    if cue.op == "scroll_to_anchor":
        if snapshot.repo_map is None:
            return cue  # validation will reject this in _validate_authored_cue
        anchor = next((a for a in snapshot.repo_map.anchors if a.id == cue.target.strip()), None)
        if anchor is None:
            return cue  # validation will reject
        return BrowserCue(op=cue.op, target=cue.target, value=anchor.selector, lead_ms=cue.lead_ms)
    # 3e scroll_to_element: same shape as scroll_to_anchor — keep
    # cue.target as `element:N` for downstream validation, write the
    # resolved selector to cue.value for the executor to use at fire
    # time. The element gets re-resolved against the live DOM in the
    # executor, not frozen at planning time.
    if cue.op == "scroll_to_element":
        try:
            selector = resolve_element_index_target(cue.target, snapshot.viewport_elements)
        except BrowserTargetError:
            return cue  # validation will reject in _validate_authored_cue
        if selector == cue.target:
            return cue  # already a selector or unresolvable; validator handles
        return BrowserCue(op=cue.op, target=cue.target, value=selector, lead_ms=cue.lead_ms)
    try:
        target = resolve_element_index_target(cue.target, snapshot.viewport_elements)
    except BrowserTargetError as e:
        raise BrowserSceneError(f"shot[{shot_index}] {e}") from e
    if target == cue.target:
        return cue
    return BrowserCue(op=cue.op, target=target, value=cue.value, lead_ms=cue.lead_ms)


def _is_snapshot_navigation_click(original_cue: BrowserCue, resolved_cue: BrowserCue, snapshot: PageSnapshot | None) -> bool:
    if resolved_cue.op != "click" or snapshot is None:
        return False
    element = find_viewport_element_for_target(original_cue.target, snapshot.viewport_elements)
    if element is None:
        element = find_viewport_element_for_target(resolved_cue.target, snapshot.viewport_elements)
    return viewport_element_is_navigation(element)


def _validate_snapshot_text_target(
    cue: BrowserCue,
    snapshot: PageSnapshot | None,
    *,
    shot_index: int,
) -> None:
    """Reject `text=...` targets that are not visible in the current snapshot.

    CSS/role selectors stay allowed because the snapshot is a compact affordance
    list, not a full DOM dump. Plain text selectors are different: if the text is
    not in the visible element map, Playwright may still find an offscreen match
    and fail with "no visible box" at cue time.
    """
    if snapshot is None or not snapshot.viewport_elements or not cue.target:
        return
    target = cue.target.strip()
    if not target.startswith("text="):
        return
    if find_viewport_element_for_target(target, snapshot.viewport_elements) is not None:
        return
    raise BrowserSceneError(
        f"shot[{shot_index}] {cue.op} target is not visible in the current viewport: {target}"
    )


def host_matches_set(url: str, hosts: frozenset[str]) -> bool:
    """Exact-or-subdomain membership of `url`'s host in `hosts`.

    Single source of truth for the "is this URL within my host
    allowlist?" check. Used by `is_public_interactive_host`,
    `is_host_locked`, and the autonomous_loop's scout-path filter so
    the lock semantics agree across surfaces. Empty `hosts` returns
    False (caller decides whether "no allowlist" means "allow all"
    or "deny all"). Missing scheme/host returns False.
    """
    if not hosts:
        return False
    parsed = urlparse(url)
    host = _normalized_host(parsed.netloc)
    if not host:
        return False
    if host in hosts:
        return True
    return any(host.endswith(f".{h}") for h in hosts)


# 3d-3: README-on-root detection.
# A repo root URL is `https://github.com/{owner}/{repo}` with no
# further path. A README blob URL is `…/{owner}/{repo}/blob/{branch}/
# README.{md,rst,txt}`. When the current page is the repo root, the
# README is rendered INLINE below the file tree — navigating to the
# blob URL is a redundant page change to view the same content with
# different chrome. The right action is `scroll`/`scroll_to_anchor`,
# not a navigate.
_REPO_ROOT_RE = re.compile(
    r"^https?://github\.com/([^/?#]+)/([^/?#]+)/?$",
    re.IGNORECASE,
)
_README_BLOB_RE = re.compile(
    r"^https?://github\.com/([^/?#]+)/([^/?#]+)/blob/[^/?#]+/README(?:\.(?:md|rst|txt|markdown))?/?$",
    re.IGNORECASE,
)


def _is_readme_blob_of_current_repo(current_url: str, target_url: str) -> bool:
    """True when current_url is a repo root AND target_url is the README
    blob of the same repo. Both paths must match; the comparison is
    case-insensitive on the host segment, case-sensitive on owner/repo
    (GitHub is case-insensitive but URLs preserve the canonical form).
    """
    if not current_url or not target_url:
        return False
    root_match = _REPO_ROOT_RE.match(current_url.strip())
    blob_match = _README_BLOB_RE.match(target_url.strip())
    if not root_match or not blob_match:
        return False
    return (
        root_match.group(1).lower() == blob_match.group(1).lower()
        and root_match.group(2).lower() == blob_match.group(2).lower()
    )


# GitHub Repo Roast Mode — file/subtree detection.
# Any github URL whose path is `/{owner}/{repo}/blob/...` (a single file
# view) or `/{owner}/{repo}/tree/...` (a subdirectory listing). Opening
# these by direct `navigate` is an off-window teleport; the avatar should
# click the visible file/folder row instead (cursor visible) or stay in
# the README. We also use this to detect file-tree exploration for the
# README-first sequencing gate.
_REPO_OWNER_NAME_RE = re.compile(
    r"^https?://github\.com/([^/?#]+)/([^/?#]+)(?:/.*)?$",
    re.IGNORECASE,
)
_REPO_FILE_OR_TREE_RE = re.compile(
    r"^https?://github\.com/([^/?#]+)/([^/?#]+)/(?:blob|tree)/[^?#]+",
    re.IGNORECASE,
)
# Owners that are GitHub product pages, not real repos (so /trending etc.
# are never mistaken for a repo's owner/name).
_NON_REPO_OWNERS = frozenset({
    "settings", "marketplace", "explore", "topics", "trending", "features",
    "pricing", "enterprise", "security", "notifications", "issues", "pulls",
    "search", "login", "join", "logout", "signup", "codespaces", "sponsors",
    "about", "contact", "orgs",
})


def _github_owner_name(url: str) -> tuple[str, str] | None:
    """(owner, repo) for a github repo URL (root / tree / blob / sub-path),
    or None if the URL isn't a real repo page."""
    if not url:
        return None
    m = _REPO_OWNER_NAME_RE.match(url.strip())
    if not m:
        return None
    owner = m.group(1)
    if owner.lower() in _NON_REPO_OWNERS:
        return None
    return owner, m.group(2)


def _is_file_or_subtree_of_current_repo(current_url: str, target_url: str) -> bool:
    """True when target_url opens a /blob/ file or /tree/ subdir of the
    SAME repo the avatar is currently on. These should be visible clicks
    in the file tree, never direct-navigate teleports.

    README blobs are EXCLUDED — they're README-focused, not tree-digging.
    The repo-root README-blob redundancy is handled separately by
    `_is_readme_blob_of_current_repo`; from a sub-page, navigating to the
    README is fine (it's getting BACK to the main exhibit, not spelunking).
    """
    if not current_url or not target_url:
        return False
    target = target_url.strip()
    if _README_BLOB_RE.match(target):
        return False
    tree_match = _REPO_FILE_OR_TREE_RE.match(target)
    cur = _github_owner_name(current_url)
    if not tree_match or cur is None:
        return False
    return (
        cur[0].lower() == tree_match.group(1).lower()
        and cur[1].lower() == tree_match.group(2).lower()
    )


def _current_repo_name(snapshot: PageSnapshot | None) -> str | None:
    """The bare repo name ("Understand-Anything") for the current page,
    from repo_map if present, else parsed from the URL. Used to reject
    ambiguous `text=<repo name>` selectors."""
    if snapshot is None:
        return None
    repo_map = getattr(snapshot, "repo_map", None)
    if repo_map is not None and getattr(repo_map, "name", None):
        return str(repo_map.name)
    owner_name = _github_owner_name(getattr(snapshot, "url", "") or "")
    return owner_name[1] if owner_name is not None else None


# 3d-4: selector-shape gate for highlight / point / click / type.
# Allowed prefixes are the ones the executor knows how to resolve
# against the live DOM at fire time. Anything else (e.g. a bare
# phrase like "Graphs that teach > graphs that impress") is rejected
# BEFORE compile + length checks so the LLM gets a clear "fix your
# selector" signal instead of length-driven repair killing the scene.
_ALLOWED_TARGET_PREFIXES: tuple[str, ...] = ("element:", "text=", "css=", "role=")


def _is_well_formed_selector(target: str | None) -> bool:
    if not isinstance(target, str):
        return False
    t = target.strip()
    if not t:
        return False
    return any(t.lower().startswith(prefix) for prefix in _ALLOWED_TARGET_PREFIXES)


def _click_target_is_benign_ui(cue: BrowserCue, snapshot: PageSnapshot | None) -> bool:
    """True if the click cue targets a known modal/onboarding button.

    Two paths:
    - `text="NEXT"` / `text=Got it` etc. → match the literal text after
      `text=` against the canonical benign-label set.
    - `element:N` → look up element N in the snapshot's viewport_elements
      and match its `text` field.

    Returns False for anything we can't verify as a benign UI control.
    Used by:
    - `_assess_authored_cue` (the director allows clicks on YELLOW
      `public_interactive_hosts` when this returns True).
    - `_check_forbidden_beat_gate` in the planner (a benign UI click is
      LOCAL — it doesn't count as moving the camera to new evidence).
    """
    target = (cue.target or "").strip()
    if not target:
        return False
    if target.lower().startswith("text="):
        literal = target[len("text="):].strip().strip("\"'")
        return literal.lower() in BENIGN_UI_BUTTON_LABELS
    if target.lower().startswith("element:"):
        try:
            idx = int(target.split(":", 1)[1])
        except ValueError:
            return False
        if snapshot is None or not snapshot.viewport_elements:
            return False
        for elem in snapshot.viewport_elements:
            if not isinstance(elem, dict):
                continue
            if elem.get("index") != idx:
                continue
            elem_text = str(elem.get("text") or "").strip().lower()
            return elem_text in BENIGN_UI_BUTTON_LABELS
    return False


def _visible_navigation_element_for_url(target_url: str, snapshot: PageSnapshot | None) -> dict | None:
    if snapshot is None or not snapshot.viewport_elements:
        return None
    target = target_url.strip()
    if not target:
        return None
    for element in snapshot.viewport_elements:
        href = str(element.get("href") or "").strip()
        if href and _same_url(href, target):
            return element
    return None


def _text_click_matches_navigation_link(target: str | None, snapshot: PageSnapshot | None) -> bool:
    """True when a `text=...` click appears to target a visible link.

    Text selectors are fine for passive reads (point/highlight), but
    navigation clicks need a stable target (`element:N` from the validated
    snapshot or `css=a[href...]`). Otherwise "click references" can resolve
    to the wrong visible/offscreen text node instead of the link row.
    """
    if snapshot is None or not target or not snapshot.viewport_elements:
        return False
    raw = target.strip()
    if not raw.lower().startswith("text="):
        return False
    needle = raw[len("text="):].strip().strip("\"'").casefold()
    if not needle:
        return False
    for element in snapshot.viewport_elements:
        if not isinstance(element, dict):
            continue
        href = str(element.get("href") or "").strip()
        affordances = {
            str(item).strip().casefold()
            for item in (element.get("affordances") or ())
            if str(item).strip()
        }
        if not href and "navigate" not in affordances:
            continue
        text = str(element.get("text") or "").strip().casefold()
        if text and (text == needle or needle in text):
            return True
    return False


@dataclass(frozen=True)
class BrowserDirector:
    policy: DirectorPolicy = field(default_factory=DirectorPolicy)
    intro_seed: int | None = None  # None = wall-clock seeded; tests pass an int for determinism

    def classify_url(self, url: str) -> SiteTier:
        parsed = urlparse(url)
        if parsed.scheme not in self.policy.allowed_schemes:
            return SiteTier.RED
        if parsed.scheme == "file":
            return SiteTier.GREEN
        host = _normalized_host(parsed.netloc)
        if not host:
            return SiteTier.RED
        if host in self.policy.red_domains:
            return SiteTier.RED
        if _path_has_any(parsed.path, self.policy.red_path_terms):
            return SiteTier.RED
        if host in self.policy.green_domains or any(host.endswith(f".{domain}") for domain in self.policy.green_domains):
            return SiteTier.GREEN
        return SiteTier.YELLOW

    def is_public_interactive_host(self, url: str) -> bool:
        """True if `url`'s host is opted into the benign-UI-click allowlist.
        Empty allowlist (default) returns False for every host.
        """
        return host_matches_set(url, self.policy.public_interactive_hosts)

    def is_host_locked(self, url: str) -> bool:
        """True if `url` is allowed under the active host-lock.

        Empty `locked_hosts` (default) means "no lock" — returns True
        for every URL. Non-empty set requires exact-or-subdomain
        membership.
        """
        if not self.policy.locked_hosts:
            return True
        return host_matches_set(url, self.policy.locked_hosts)

    def assess(self, snapshot: PageSnapshot) -> PageAssessment:
        tier = self.classify_url(snapshot.url)
        blockers = detect_blockers(snapshot)
        if tier == SiteTier.RED:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.SWITCH_SOURCE, "red-tier URL")
        # CAPTCHA / BOT_WALL on a GREEN-tier site is almost always a FALSE
        # POSITIVE from the substring detector (2026-06-03). github.com never
        # serves a real captcha wall on a public repo we navigated to — but the
        # page TEXT of a scraping / anti-bot / security repo is FULL of
        # "captcha", "verify you are human", "access denied", "unusual traffic"
        # as README CONTENT, not a challenge. Treating that as a block
        # SWITCH_SOURCEs and SKIPS the whole segment's cues — verified live:
        # D4Vinci/Scrapling (an anti-bot lib) tripped CAPTCHA on its README and
        # its reading-beat read_scan + later cues were silently dropped via
        # `skipped_blocked_segment`, killing a whole class of the show's repos.
        # Mirror the AUTH_WALL green-tier exemption below: only treat captcha/bot
        # as a real challenge OFF green-tier. (A genuine github.com rate-limit
        # page is rare, and the text detector can't tell it from README content
        # anyway; the cheap cost is talking over it until the next navigate.)
        captcha_or_bot = BlockerType.CAPTCHA in blockers or BlockerType.BOT_WALL in blockers
        if captcha_or_bot and tier != SiteTier.GREEN:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.SWITCH_SOURCE, "automation challenge")
        # AUTH_WALL on green-tier sites is almost always a false positive
        # from the substring-based detector: github.com / wikipedia.org /
        # etc. all have a "Sign in" button in their header on every page,
        # logged in or not. The whole point of the green-domains
        # whitelist is "we trust this site has safe navigation chrome."
        # Treat AUTH_WALL as a real gate only on yellow-tier sites.
        # PAYWALL is still always blocking (rare on green tier, but if
        # detected it's a real paid-content wall).
        auth_or_paywall = BlockerType.AUTH_WALL in blockers or BlockerType.PAYWALL in blockers
        is_real_gate = BlockerType.PAYWALL in blockers or (
            BlockerType.AUTH_WALL in blockers and tier != SiteTier.GREEN
        )
        if auth_or_paywall and is_real_gate:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.SWITCH_SOURCE, "gated page")
        if BlockerType.COOKIE_BANNER in blockers:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.DISMISS_COOKIE, "cookie banner")
        if BlockerType.AD_OVERLAY in blockers:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.DISMISS_OVERLAY, "ad overlay")
        if tier == SiteTier.YELLOW:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.READ_ONLY, "yellow-tier URL")
        return PageAssessment(snapshot.url, tier, blockers, DirectorAction.PROCEED, "green-tier URL")

    def build_scene(self, request: BrowserSceneRequest) -> SegmentPlan:
        snapshot = request.snapshot or PageSnapshot(url=request.url)
        assessment_snapshot = snapshot if snapshot.url == request.url else PageSnapshot(url=request.url)
        assessment = self.assess(assessment_snapshot)
        if assessment.action == DirectorAction.SWITCH_SOURCE:
            return self._switch_source_scene(request, assessment)

        # D1: if the LLM authored its own shots, take the shot-based path.
        # This keeps the safety stack (per-cue assess, narration content
        # filter) while letting the LLM compose multi-step scenes that
        # cross page navigations.
        if request.authored_shots:
            return self._build_authored_scene(request, assessment)

        cues: list[SegmentCue] = []
        url = request.url
        intro_template, inspect_template = _pick_intro_pair(request.topic, self.intro_seed)
        intro = intro_template.format(topic=request.topic)
        narration = f"{intro}{inspect_template}"
        # Anchor uses the first 4 words of the intro so the navigate cue
        # fires near the start of the scene's spoken text regardless of
        # which intro variant was selected.
        intro_anchor = _normalize_fragment(" ".join(intro.split()[:4]))
        cues.append(SegmentCue(anchor=intro_anchor, cue=_with_default_lead(BrowserCue(op="navigate", target=url))))

        cookie_target = choose_cookie_dismiss_target(snapshot)
        if assessment.action == DirectorAction.DISMISS_COOKIE and cookie_target is not None:
            narration += " First I will clear the cookie banner so the page is readable."
            cues.append(SegmentCue(anchor="cookie banner", cue=_with_default_lead(BrowserCue(op="click", target=cookie_target))))

        overlay_target = choose_overlay_dismiss_target(snapshot)
        if assessment.action == DirectorAction.DISMISS_OVERLAY:
            narration += " I see an overlay, so I will only close it if the close control is obvious."
            if overlay_target is None:
                narration += " I do not see a safe close control, so I will stop interacting with this page."
                narration = _pad_narration_to_target(narration)
                return SegmentPlan(title=f"Browse {request.topic}", narration=narration, cues=tuple(cues), source=request.source_label)
            cues.append(SegmentCue(anchor="overlay", cue=_with_default_lead(BrowserCue(op="click", target=overlay_target))))

        if request.highlight:
            narration += f" Then I will highlight {request.highlight}."
            highlight_cue = _with_default_lead(BrowserCue(op="highlight", target=f"text={request.highlight}"))
            _validate_snapshot_text_target(highlight_cue, snapshot, shot_index=0)
            cues.append(SegmentCue(anchor=f"highlight {request.highlight}", cue=highlight_cue))

        if assessment.can_click and request.desired_click:
            narration += f" I can click {request.desired_click} because this is an allowlisted source."
            click_cue = _with_default_lead(BrowserCue(op="click", target=request.desired_click))
            cues.append(SegmentCue(anchor=f"click {request.desired_click}", cue=click_cue))

        if assessment.can_type and request.desired_type_target and request.desired_type_value:
            narration += f" I can type {request.desired_type_value} into the controlled field."
            cues.append(
                SegmentCue(
                    anchor=f"type {request.desired_type_value}",
                    cue=_with_default_lead(BrowserCue(op="type", target=request.desired_type_target, value=request.desired_type_value)),
                )
            )

        for intent in request.curiosity_intents:
            narration, cues = _append_curiosity(narration, cues, intent)

        narration = _pad_narration_to_target(narration)
        return SegmentPlan(title=f"Browse {request.topic}", narration=narration, cues=tuple(cues), source=request.source_label)

    def _build_authored_scene(self, request: BrowserSceneRequest, opening_assessment: PageAssessment) -> SegmentPlan:
        """Compile a multi-shot LLM-authored scene.

        Safety stack stays intact:
        - Each cue is checked against the projected URL's safety tier.
        - The full joined narration is scanned for banned avatar-action
          phrases (let me sign in, let me purchase, etc.).
        - If any safety check fails, raise BrowserSceneError so the
          planner's failover client can produce a safe fallback.
        """
        if not request.authored_shots:
            raise BrowserSceneError("authored shots branch requires at least one shot")

        joined_narration = " ".join(_normalize_fragment(shot.narration) for shot in request.authored_shots)
        joined_narration = _normalize_fragment(joined_narration)
        _reject_unsafe_narration(joined_narration)

        cues: list[SegmentCue] = []
        # The viewer is looking at the observed snapshot, not whatever URL
        # the model put in the top-level `url` field. Use the actual browser
        # page as the starting point so a navigate away from it is treated as
        # a handoff.
        projected_url = request.snapshot.url if request.snapshot is not None else request.url
        # Scroll changes the viewport invariants. Any visual cue authored
        # against the pre-scroll snapshot will either misfire or auto-scroll
        # the page back to make its target visible (snap-back effect). The
        # rule is: scroll is the last visual cue in a scene. Only wait/wander
        # may follow because they don't touch element geometry. Anything else
        # must wait for the next planner turn to observe the new viewport.
        # `scroll_to_anchor` is treated the same way — it also mutates the
        # viewport, just to a known anchor rather than a relative offset.
        _scroll_ops = VIEWPORT_CHANGING_OPS
        # Post-scroll safe ops: ONLY ops whose effect doesn't depend on
        # the pre-scroll viewport snapshot. `wander` is a cursor drift
        # that doesn't target any element. Everything else (point,
        # highlight, click, type, navigate, etc.) would either misfire
        # against a stale snapshot or auto-scroll the viewport back.
        _post_scroll_safe_ops = {"wander"}
        prev_op_was_scroll = False
        for idx, shot in enumerate(request.authored_shots):
            fragment = _normalize_fragment(shot.narration)
            original_cue = shot.cue
            cue = _resolve_authored_cue_target(original_cue, request.snapshot, shot_index=idx)
            cue = _with_default_lead(cue)
            # Reject a click the LLM hand-wrote as `text=<visible link>` — it
            # must use `element:N` (validated snapshot index) or `css=a[href...]`
            # so the destination is classifiable. We check the AUTHORED target,
            # not the resolved one: `element:N` legitimately resolves to a
            # text= selector and must NOT be rejected (it IS the recommended form).
            if original_cue.op == "click" and _text_click_matches_navigation_link(original_cue.target, request.snapshot):
                raise BrowserSceneError(
                    f"shot[{idx}] text_navigation_click_rejected: click target {original_cue.target!r} "
                    "matches a visible navigation link. Use `element:N` from current_viewport.visible_elements "
                    "or a stable `css=a[href...]` selector so the director can classify the destination."
                )
            if prev_op_was_scroll and cue.op not in _post_scroll_safe_ops:
                raise BrowserSceneError(
                    f"shot[{idx}] cue '{cue.op}' is not allowed after a scroll changed the viewport; "
                    "make the scroll the final shot, or put only wait/wander after it, and let the "
                    "next planner turn observe the new viewport before doing anything visual"
                )
            self._validate_authored_cue(
                cue,
                projected_url=projected_url,
                fallback_url=request.fallback_url,
                snapshot=request.snapshot,
                shot_index=idx,
            )
            click_handoff = _is_snapshot_navigation_click(original_cue, cue, request.snapshot)
            if idx < len(request.authored_shots) - 1 and (
                _is_explicit_page_handoff(cue, current_url=projected_url) or click_handoff
            ):
                raise BrowserSceneError(
                    f"shot[{idx}] {cue.op} changes the page/session; it must be the final shot "
                    "so the next planner turn can observe the new page before narrating it"
                )
            anchor = _resolve_shot_anchor(fragment, shot.anchor)
            if not anchor:
                raise BrowserSceneError(f"shot[{idx}] has no usable anchor")
            cues.append(SegmentCue(anchor=anchor, cue=cue, occurrence=max(1, shot.occurrence)))
            projected_url = _project_next_url(projected_url, cue)
            prev_op_was_scroll = cue.op in _scroll_ops

        title = f"Browse {request.topic}" if request.topic else "Authored scene"
        return SegmentPlan(title=title, narration=joined_narration, cues=tuple(cues), source=request.source_label)

    def _validate_authored_cue(
        self,
        cue: "BrowserCue",
        *,
        projected_url: str,
        fallback_url: str | None,
        snapshot: PageSnapshot | None,
        shot_index: int,
    ) -> None:
        # 3d-4: selector-shape gate. Fires before any other check so
        # the LLM gets a clean "fix your selector" repair signal
        # instead of length-driven repair killing a scene that only
        # had a malformed target. Targets for these ops MUST start
        # with one of `element:`, `text=`, `css=`, `role=`. Bare
        # phrases like "Graphs that teach > graphs that impress"
        # would otherwise slip through to fire-time and fail silently.
        if cue.op in {"highlight", "point", "click", "type"}:
            raw_target = (cue.target or "").strip()
            if raw_target and not _is_well_formed_selector(raw_target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} target {raw_target!r} is not a "
                    "well-formed selector; use `element:N` from "
                    "current_viewport.visible_elements (preferred), or "
                    "`text=...` / `css=...` / `role=...`. Bare phrases are rejected."
                )
            # Roast Mode — ambiguous_repo_name_target_rejected. `text=<repo
            # name>` matches the breadcrumb, the page title, AND any link
            # whose text is the repo name, so the executor can resolve it
            # to the wrong element and mis-navigate (live failure
            # 2026-05-27: two `text=Understand-Anything` clicks bounced the
            # page between root and subdirs). To RETURN to the repo root use
            # `back`; to point, use a stable `element:N` or `css=` selector.
            repo_name = _current_repo_name(snapshot)
            if repo_name and raw_target.lower() == f"text={repo_name}".lower():
                raise BrowserSceneError(
                    f"shot[{shot_index}] ambiguous_repo_name_target_rejected: {cue.op} target "
                    f"{raw_target!r} is the bare repo name, which is ambiguous (breadcrumb, title, "
                    "and links all match). To return to the repo root use a `back` cue; otherwise "
                    "target a stable `element:N` or `css=` selector, not the repo name text."
                )
        # History/tab/read-only ops are safe (they reuse pages we already trust),
        # but highlight/point still need a target that the visible executor can
        # plausibly resolve. Long unstructured text is usually a stitched
        # viewport excerpt, not a real selectable phrase.
        if cue.op in {"highlight", "point"}:
            target = (cue.target or "").strip()
            if not target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            if len(target) > 120 and not _looks_like_explicit_selector(target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} target is too long for reliable visible selection"
                )
            _validate_snapshot_text_target(cue, snapshot, shot_index=shot_index)
            return
        if cue.op in {"back", "forward", "scroll", "wander", "close_tab", "switch_tab"}:
            return
        if cue.op == "scroll_to_anchor":
            # Enumerated-anchor cue. `target` must be an id that exists in
            # snapshot.repo_map.anchors. The executor will resolve the
            # anchor's selector against the LIVE DOM at fire time — we do
            # not freeze coordinates here. We do, however, rewrite cue.value
            # to carry the selector so the executor doesn't need to re-build
            # the repo_map at fire time. See `_resolve_authored_cue_target`
            # for where that rewrite happens (it's the same path used by
            # element:N → selector resolution).
            anchor_id = (cue.target or "").strip()
            if not anchor_id:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_anchor requires a target anchor id"
                )
            repo_map = snapshot.repo_map if snapshot is not None else None
            if repo_map is None or not repo_map.anchors:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_anchor target {anchor_id!r} cannot be used: "
                    "the current page has no repo_map; pick a different cue op"
                )
            known_ids = {a.id for a in repo_map.anchors}
            if anchor_id not in known_ids:
                available = ", ".join(sorted(known_ids)[:8])
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_anchor target {anchor_id!r} is not in repo_map.anchors "
                    f"(available: {available}); pick one of the enumerated anchor ids"
                )
            return
        if cue.op == "scroll_to_element":
            # 3e: scroll-until-element-centered. Target must be `element:N`
            # where N is an index in `snapshot.viewport_elements`. The
            # executor resolves the element fresh at fire time using
            # the captured selector (same path as `point`/`highlight`/`click`
            # on `element:N`). Viewport-changing, so the post-scroll
            # rule applies: only `wander` may follow.
            raw_target = (cue.target or "").strip()
            if not raw_target:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_element requires a target element:N"
                )
            if not raw_target.lower().startswith("element:"):
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_element target must be element:N, got {raw_target!r}"
                )
            try:
                idx = int(raw_target.split(":", 1)[1])
            except ValueError:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_element target index must be an integer, got {raw_target!r}"
                ) from None
            if snapshot is None or not snapshot.viewport_elements:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_element target {raw_target!r} cannot be used: "
                    "no viewport_elements available on the current snapshot"
                )
            valid = any(
                isinstance(e, dict) and e.get("index") == idx
                for e in snapshot.viewport_elements
            )
            if not valid:
                raise BrowserSceneError(
                    f"shot[{shot_index}] scroll_to_element target {raw_target!r} is not in "
                    "current_viewport.visible_elements; pick an element:N from the visible list"
                )
            return
        if cue.op in {"navigate", "navigate_address_bar", "google_search"}:
            target = (cue.value or cue.target or "").strip()
            if not target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            if cue.op in {"navigate", "navigate_address_bar"} and _looks_like_pdf_navigation(target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} to PDF-like URL rejected for stream-safe browser view: {target}"
                )
            # 3d-3: README-on-root rewrite signal. If the current page
            # is the repo root and the navigate target is the README
            # blob of the SAME repo, reject — the README is already
            # rendered inline below the file tree. The right action is
            # scroll / scroll_to_anchor on readme-root, NOT navigate
            # (and NOT click on the README.md file-tree entry, which
            # would also leave the inline view).
            current_page_url = snapshot.url if snapshot is not None else ""
            if cue.op in {"navigate", "navigate_address_bar"} and _is_readme_blob_of_current_repo(
                current_page_url, target
            ):
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} target is the README blob of the current repo, "
                    "but the README is already rendered inline below the file tree on the repo root; "
                    "use a `scroll_to_anchor` cue with target `readme-root` (or a `scroll` "
                    "cue with value `down`/`far_down`) instead of navigating away."
                )
            # 3d-1: host lock. ALL page-changing cues must point at a
            # locked host. google_search opens on google.com so it
            # needs google.com in the lock. navigate / navigate_address_bar
            # use their explicit target. Empty lock list = no constraint.
            host_lock_target = target if cue.op in {"navigate", "navigate_address_bar"} else "https://google.com/"
            if not self.is_host_locked(host_lock_target):
                locked = sorted(self.policy.locked_hosts) or []
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} target {host_lock_target} is outside the active host lock "
                    f"({locked}); pick a URL on the locked host(s) or stay on the current page."
                )
            if cue.op in {"navigate", "navigate_address_bar"} and not _same_url(target, projected_url):
                visible_element = _visible_navigation_element_for_url(target, snapshot)
                if visible_element is not None:
                    index = visible_element.get("index")
                    label = str(visible_element.get("text") or visible_element.get("selector") or target).strip()
                    suggestion = f"element:{index}" if index is not None else str(visible_element.get("selector") or label)
                    raise BrowserSceneError(
                        f"shot[{shot_index}] {cue.op} target is already visible as {suggestion} ({label}); "
                        "use a click cue on the visible element instead of direct navigation"
                    )
            # Roast Mode — direct_navigate_rejected: opening a /blob/ file
            # or /tree/ subdir of the CURRENT repo by direct navigate is an
            # off-window teleport. Runs AFTER the visible-link gate (which
            # gives the exact element:N when the row is on screen); this
            # catches the case where the file/folder ISN'T currently visible
            # — the avatar must scroll the file tree and click the row, or
            # stay in the README, rather than teleport. README blobs are
            # excluded (handled by the README-on-root rule). Scout handoffs
            # to OTHER repos' roots are NOT caught — only same-repo files.
            if cue.op in {"navigate", "navigate_address_bar"} and _is_file_or_subtree_of_current_repo(
                current_page_url, target
            ):
                raise BrowserSceneError(
                    f"shot[{shot_index}] direct_navigate_rejected: {cue.op} into the current repo's "
                    f"file/subdirectory ({target}) is an off-window teleport. Click the visible "
                    "file/folder row in the file tree instead (scroll to it first if needed), or stay "
                    "in the README — direct navigation into repo files is off in roast mode."
                )
            if cue.op != "google_search" and self.classify_url(target) == SiteTier.RED:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} to RED-tier URL rejected: {target}")
            return
        if cue.op == "new_tab":
            target = (cue.value or cue.target or "").strip()
            if target and _looks_like_pdf_navigation(target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] new_tab to PDF-like URL rejected for stream-safe browser view: {target}"
                )
            # 3d-1: host lock on new_tab targets. A blank-tab open
            # (no target) is fine; only constrain when a URL is set.
            if target and not self.is_host_locked(target):
                locked = sorted(self.policy.locked_hosts) or []
                raise BrowserSceneError(
                    f"shot[{shot_index}] new_tab target {target} is outside the active host lock "
                    f"({locked})."
                )
            if target and self.classify_url(target) == SiteTier.RED:
                raise BrowserSceneError(f"shot[{shot_index}] new_tab to RED-tier URL rejected: {target}")
            return
        if cue.op in {"click", "type"}:
            tier = self.classify_url(projected_url)
            if tier != SiteTier.GREEN:
                # 3c: a click on a benign UI button (NEXT / GOT IT / CLOSE
                # / DON'T SHOW AGAIN / etc.) is allowed on YELLOW-tier
                # hosts that are explicitly opted into
                # `public_interactive_hosts`. This is what lets the host
                # actually inspect a demo on camera — dismiss the
                # onboarding modal, then narrate the revealed product.
                # `type` stays GREEN-only: we don't want the avatar
                # typing into yellow-tier inputs.
                yellow_click_allowed = (
                    cue.op == "click"
                    and tier == SiteTier.YELLOW
                    and self.is_public_interactive_host(projected_url)
                    and _click_target_is_benign_ui(cue, snapshot)
                )
                if not yellow_click_allowed:
                    raise BrowserSceneError(
                        f"shot[{shot_index}] {cue.op} is only allowed on GREEN-tier pages "
                        f"(projected url is {tier.value}: {projected_url})"
                    )
            if not cue.target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            # NOTE: the text_navigation_click_rejected check moved to
            # `_build_authored_scene`, where it inspects the AUTHORED (pre-
            # resolution) target — `element:N` clicks legitimately resolve to
            # a `text=` selector here and must NOT be rejected.
            _validate_snapshot_text_target(cue, snapshot, shot_index=shot_index)
            if cue.op == "type" and not cue.value:
                raise BrowserSceneError(f"shot[{shot_index}] type cue requires value")
            return
        raise BrowserSceneError(f"shot[{shot_index}] unsupported op for authored scenes: {cue.op}")

    def _switch_source_scene(self, request: BrowserSceneRequest, assessment: PageAssessment) -> SegmentPlan:
        fallback = request.fallback_url
        blocker_label = ", ".join(blocker.value for blocker in assessment.blockers) or assessment.reason
        narration = (
            f"I found a blocker while opening {request.topic}: {blocker_label}. "
            "I will not fight the page. I am switching to a safer source instead, "
            "because viewers deserve a readable artifact, not a security hallway."
        )
        cues: list[SegmentCue] = []
        if fallback is not None:
            narration += " Opening the fallback source now."
            cues.append(SegmentCue(anchor="fallback source", cue=BrowserCue(op="navigate", target=fallback)))
        narration = _pad_narration_to_target(narration)
        return SegmentPlan(title=f"Switch Source For {request.topic}", narration=narration, cues=tuple(cues), source=request.source_label)


def _append_curiosity(narration: str, cues: list[SegmentCue], intent: CuriosityIntent) -> tuple[str, list[SegmentCue]]:
    """Add narration phrase + cue for an LLM-emitted curiosity intent.

    Each intent gets a fixed-template phrase so the word-tracker has a
    deterministic anchor to match. The LLM does NOT write these phrases;
    it just picks the intent kind. That keeps anchors stable across model
    drift and prevents narration-cue mismatches.
    """
    if intent.kind == "back":
        narration += " Let me click back and revisit what we just had."
        cues.append(SegmentCue(anchor="click back", cue=_with_default_lead(BrowserCue(op="back"))))
        return narration, cues
    if intent.kind == "forward":
        narration += " Going forward again to pick up where we were."
        cues.append(SegmentCue(anchor="forward again", cue=_with_default_lead(BrowserCue(op="forward"))))
        return narration, cues
    if intent.kind == "new_tab":
        label = intent.label or "another source"
        narration += f" Let me open a new tab and look at {label}."
        cues.append(SegmentCue(anchor="open a new tab", cue=_with_default_lead(BrowserCue(op="new_tab", target=intent.url or "about:blank"))))
        return narration, cues
    if intent.kind == "switch_tab":
        label = intent.label or "the other tab"
        narration += f" I am switching back to {label}."
        cues.append(SegmentCue(anchor="switching back", cue=_with_default_lead(BrowserCue(op="switch_tab", value=intent.tab_target or "0"))))
        return narration, cues
    return narration, cues


def detect_blockers(snapshot: PageSnapshot) -> tuple[BlockerType, ...]:
    haystack = " ".join((snapshot.title, snapshot.visible_text, " ".join(snapshot.visible_buttons))).lower()
    blockers: list[BlockerType] = []
    if _has_any(haystack, ("cookie", "cookies", "consent", "privacy preferences")):
        blockers.append(BlockerType.COOKIE_BANNER)
    if _has_any(haystack, ("sign in", "log in", "create account", "continue with google")):
        blockers.append(BlockerType.AUTH_WALL)
    if _has_any(haystack, ("captcha", "verify you are human", "i am not a robot", "turnstile")):
        blockers.append(BlockerType.CAPTCHA)
    if _has_any(haystack, ("checking your browser", "enable javascript and cookies", "unusual traffic", "access denied")):
        blockers.append(BlockerType.BOT_WALL)
    if _has_any(haystack, ("subscribe to continue", "paywall", "subscribe now", "members only")):
        blockers.append(BlockerType.PAYWALL)
    if _has_any(haystack, ("advertisement", "sponsored", "close ad")):
        blockers.append(BlockerType.AD_OVERLAY)
    return tuple(dict.fromkeys(blockers))


def choose_cookie_dismiss_target(snapshot: PageSnapshot) -> str | None:
    preferred = (
        "Reject all",
        "Reject",
        "Decline",
        "Continue without accepting",
        "Accept necessary",
        "Accept all",
        "I agree",
    )
    for wanted in preferred:
        for button in snapshot.visible_buttons:
            if button.strip().lower() == wanted.lower():
                return f"role=button:{button.strip()}"
    return None


def choose_overlay_dismiss_target(snapshot: PageSnapshot) -> str | None:
    preferred = (
        "Close",
        "Close ad",
        "Dismiss",
        "No thanks",
        "Not now",
        "Skip",
        "Skip ad",
        "×",
        "x",
    )
    for wanted in preferred:
        for button in snapshot.visible_buttons:
            if button.strip().lower() == wanted.lower():
                return f"role=button:{button.strip()}"
    return None


def _normalized_host(netloc: str) -> str:
    host = netloc.split("@")[-1].split(":")[0].strip().lower()
    return host[4:] if host.startswith("www.") else host


def _path_has_any(path: str, terms: frozenset[str]) -> bool:
    lowered = path.lower()
    return any(f"/{term}" in lowered or lowered.endswith(term) for term in terms)


def _has_any(text: str, needles: tuple[str, ...]) -> bool:
    return any(needle in text for needle in needles)


_BANNED_NARRATION_PATTERN = re.compile(
    # Verbs the avatar might use to commit to a sensitive action.
    # Handles both spaced ("i will", "i am going to") and contracted ("i'll", "i'm about to") forms.
    r"(?:let me|i\s+(?:will|am going to|am about to|need to)|i'll|i'm about to|gonna|going to)\s+"
    # The sensitive action verb + object
    r"(?:log\s+in|sign\s+in|sign\s+up|create\s+an?\s+account|register|"
    r"buy|purchase|order|pay|check\s*out|"
    r"enter (?:my )?(?:password|credit\s*card|email|address|phone)|"
    r"add (?:my )?(?:credit\s*card|payment|address)|"
    r"submit (?:this )?(?:form|review|post|comment)|"
    r"post|tweet|reply|share to|message)",
    re.IGNORECASE,
)


def _reject_unsafe_narration(narration: str) -> None:
    """Raise BrowserSceneError if the avatar would voice a banned action.

    The avatar narration is what the audience HEARS. Even if the cue is
    blocked by the safety policy, voicing "let me sign in" on stream is
    a problem. Block at the narration layer too.
    """
    match = _BANNED_NARRATION_PATTERN.search(narration)
    if match:
        raise BrowserSceneError(f"narration contains banned avatar-action phrase: {match.group(0)!r}")


def _word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


def _pad_narration_to_target(narration: str, *, min_words: int = 43, max_words: int = 50) -> str:
    """Pad fallback/template narration into a safe 17-20s band that sits
    well inside the 16-26s hard limits from segment_plan. Conservative on
    purpose — the LLM-authored path uses the wider planner-target window
    (42-60 words). This helper only fires for deterministic fallback scenes
    and keeps them from producing tiny 8s chunks.
    """
    out = _normalize_fragment(narration)
    for clause in _PADDING_CLAUSES:
        if _word_count(out) >= min_words:
            break
        if _word_count(f"{out} {clause}") <= max_words:
            out = f"{out} {clause}"
    return out


def _normalize_fragment(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_explicit_selector(target: str) -> bool:
    return target.startswith(("css=", "role=", "text=", "xpath="))


def _default_anchor_from(narration: str, *, max_words: int = 5) -> str:
    """First N words of the shot's narration. Always present, marker fires
    at the start of the shot's spoken text."""
    cleaned = _anchor_search_text(narration)
    words = cleaned.split(" ")
    return " ".join(words[:max_words])


def _resolve_shot_anchor(narration: str, authored_anchor: str | None) -> str:
    candidate = _normalize_fragment(authored_anchor or "")
    haystack = _anchor_search_text(narration).lower()
    if not candidate or candidate.lower() not in haystack:
        return _default_anchor_from(narration)
    return candidate


def _anchor_search_text(text: str) -> str:
    without_tags = re.sub(r"\[[^\]]+\]\s*", "", _normalize_fragment(text))
    return _normalize_fragment(without_tags)


def _pick_intro_pair(topic: str, seed: int | None) -> tuple[str, str]:
    """Pick an intro template + inspect-tail. Deterministic given (topic, seed)
    so the same topic doesn't accidentally re-use the same intro.

    When `seed` is None we mix in the current minute-of-day so successive
    scenes get different variants even if topics rhyme.
    """
    import hashlib
    import time as _time

    salt = seed if seed is not None else int(_time.time() // 11)  # rotates every ~11s
    h = hashlib.sha1(f"{salt}:{topic}".encode("utf-8")).digest()
    intro = _TEMPLATE_INTROS[h[0] % len(_TEMPLATE_INTROS)]
    inspect = _TEMPLATE_INSPECT[h[1] % len(_TEMPLATE_INSPECT)]
    return intro, inspect


def _project_next_url(current_url: str, cue: BrowserCue) -> str:
    """Best-effort projection of the URL the page WILL be on after this cue
    executes. Used to safety-check the next shot's cue against the right
    tier. For ops where the future URL is unknowable (back/forward), we
    return a sentinel that makes downstream classify_url() yield YELLOW
    (unknown public) — conservative.
    """
    op = cue.op
    if op in {"navigate", "navigate_address_bar", "new_tab"}:
        target = (cue.value or cue.target or "").strip()
        return target or current_url
    if op == "google_search":
        return "https://www.google.com/search"
    if op in {"back", "forward"}:
        return "https://__unknown_history__/"
    if op == "switch_tab":
        return "https://__unknown_tab__/"
    return current_url


def _looks_like_pdf_navigation(url: str) -> bool:
    parsed = urlparse(url.strip())
    path = parsed.path.lower()
    return path.endswith(".pdf") or path == "/pdf" or "/pdf/" in path


def _is_explicit_page_handoff(cue: BrowserCue, *, current_url: str | None = None) -> bool:
    if cue.op in {"navigate", "navigate_address_bar"}:
        target = (cue.value or cue.target or "").strip()
        if current_url and _same_url(target, current_url):
            return False
        return True
    if cue.op == "google_search":
        return True
    return cue.op in {"new_tab", "back", "forward", "switch_tab", "close_tab"}


def _same_url(a: str, b: str) -> bool:
    return a.strip().rstrip("/") == b.strip().rstrip("/")
