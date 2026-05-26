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
from .cues import BrowserCue
from .segment_plan import SegmentCue, SegmentPlan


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
class RepoMap:
    """Structured snapshot of a GitHub repo page.

    Populated by `browser_scout` when the URL matches a repo. The LLM gets
    this in its user message; the director validates `cue.target` against
    `anchors` for ops like `scroll_to_anchor`; the executor resolves anchor
    `selector` fresh at fire time.
    """

    owner: str
    name: str
    about: str | None = None
    homepage_url: str | None = None
    anchors: tuple[RepoAnchor, ...] = ()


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
    "wait": 0,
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

    def assess(self, snapshot: PageSnapshot) -> PageAssessment:
        tier = self.classify_url(snapshot.url)
        blockers = detect_blockers(snapshot)
        if tier == SiteTier.RED:
            return PageAssessment(snapshot.url, tier, blockers, DirectorAction.SWITCH_SOURCE, "red-tier URL")
        if BlockerType.CAPTCHA in blockers or BlockerType.BOT_WALL in blockers:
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
        _scroll_ops = {"scroll", "scroll_to_anchor"}
        _post_scroll_safe_ops = {"wait", "wander"}
        prev_op_was_scroll = False
        for idx, shot in enumerate(request.authored_shots):
            fragment = _normalize_fragment(shot.narration)
            original_cue = shot.cue
            cue = _resolve_authored_cue_target(original_cue, request.snapshot, shot_index=idx)
            cue = _with_default_lead(cue)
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
        if cue.op in {"back", "forward", "scroll", "wait", "wander", "close_tab", "switch_tab"}:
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
        if cue.op in {"navigate", "navigate_address_bar", "google_search"}:
            target = (cue.value or cue.target or "").strip()
            if not target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            if cue.op in {"navigate", "navigate_address_bar"} and _looks_like_pdf_navigation(target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} to PDF-like URL rejected for stream-safe browser view: {target}"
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
            if cue.op != "google_search" and self.classify_url(target) == SiteTier.RED:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} to RED-tier URL rejected: {target}")
            return
        if cue.op == "new_tab":
            target = (cue.value or cue.target or "").strip()
            if target and _looks_like_pdf_navigation(target):
                raise BrowserSceneError(
                    f"shot[{shot_index}] new_tab to PDF-like URL rejected for stream-safe browser view: {target}"
                )
            if target and self.classify_url(target) == SiteTier.RED:
                raise BrowserSceneError(f"shot[{shot_index}] new_tab to RED-tier URL rejected: {target}")
            return
        if cue.op in {"click", "type", "press", "hotkey"}:
            tier = self.classify_url(projected_url)
            if tier != SiteTier.GREEN:
                raise BrowserSceneError(
                    f"shot[{shot_index}] {cue.op} is only allowed on GREEN-tier pages "
                    f"(projected url is {tier.value}: {projected_url})"
                )
            if cue.op in {"click", "type"} and not cue.target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            if cue.op in {"click", "type"}:
                _validate_snapshot_text_target(cue, snapshot, shot_index=shot_index)
            if cue.op == "type" and not cue.value:
                raise BrowserSceneError(f"shot[{shot_index}] type cue requires value")
            if cue.op in {"press", "hotkey"} and not (cue.value or cue.target):
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires value or target")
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
    """Pad fallback/template narration into the 17-20s target band.

    The LLM-authored path has its own tighter planner budget. This helper keeps
    deterministic fallback scenes from producing tiny 8s chunks.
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
