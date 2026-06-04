import json

from showrunner.browser_director import (
    BlockerType,
    BrowserDirector,
    BrowserSceneRequest,
    DirectorAction,
    PageSnapshot,
    SiteTier,
    choose_cookie_dismiss_target,
    choose_overlay_dismiss_target,
    detect_blockers,
)
from showrunner.segment_plan import compile_segment


def test_classify_url_tiers() -> None:
    director = BrowserDirector()

    assert director.classify_url("file:///tmp/show.html") == SiteTier.GREEN
    assert director.classify_url("https://docs.browserbase.com/welcome/introduction") == SiteTier.GREEN
    assert director.classify_url("https://example.com/article") == SiteTier.YELLOW
    assert director.classify_url("https://example.com/login") == SiteTier.RED
    assert director.classify_url("javascript:alert(1)") == SiteTier.RED


def test_detect_blockers_from_visible_page_state() -> None:
    snapshot = PageSnapshot(
        url="https://example.com",
        title="Just a moment",
        visible_text="Checking your browser. Verify you are human. Subscribe to continue. We use cookies.",
        visible_buttons=("Accept all",),
    )

    blockers = detect_blockers(snapshot)

    assert BlockerType.BOT_WALL in blockers
    assert BlockerType.CAPTCHA in blockers
    assert BlockerType.PAYWALL in blockers
    assert BlockerType.COOKIE_BANNER in blockers


def test_assess_ignores_captcha_text_on_green_tier_sites() -> None:
    """2026-06-03 (inverts the old 'captcha-even-for-green' rule): a CAPTCHA /
    BOT_WALL substring on a GREEN-tier page is almost always README CONTENT, not
    a real challenge — github.com doesn't captcha-wall a public repo we
    navigated to, but anti-bot / scraping / security repos say 'captcha',
    'verify you are human', 'access denied' all over their READMEs. Verified
    live: D4Vinci/Scrapling tripped CAPTCHA on its README and its whole segment
    (reading-beat read_scan + later cues) was silently skipped. Green tier must
    NOT SWITCH_SOURCE on a text-detected captcha/bot."""
    director = BrowserDirector()
    assessment = director.assess(
        PageSnapshot(
            url="https://github.com/D4Vinci/Scrapling",
            visible_text=(
                "Scrapling bypasses Cloudflare, solves captcha, and handles "
                "'verify you are human' anti-bot walls automatically."
            ),
        )
    )
    assert assessment.tier == SiteTier.GREEN
    # CAPTCHA is still IN the blocker tuple (the detector saw the words), but the
    # assessment must NOT SWITCH_SOURCE — it's README content on a trusted site.
    assert BlockerType.CAPTCHA in assessment.blockers
    assert assessment.action != DirectorAction.SWITCH_SOURCE


def test_assess_still_blocks_captcha_on_non_green_tier() -> None:
    """A real captcha challenge on an unknown (yellow-tier) site still blocks —
    the green-tier exemption is scoped to our trusted whitelist only."""
    director = BrowserDirector()
    assessment = director.assess(
        PageSnapshot(
            url="https://unknown-demo.example.org/app",
            visible_text="Verify you are human before continuing. I am not a robot.",
        )
    )
    assert assessment.tier != SiteTier.GREEN
    assert BlockerType.CAPTCHA in assessment.blockers
    assert assessment.action == DirectorAction.SWITCH_SOURCE
    assert assessment.reason == "automation challenge"


def test_assess_ignores_auth_wall_on_green_tier_sites() -> None:
    """Regression: github.com (and every green-domain whitelisted site)
    has a 'Sign in' button in the global header on every public page.
    The substring-based detect_blockers picks that up as AUTH_WALL,
    which used to flip the assessment to SWITCH_SOURCE and skip every
    subsequent CUE in the segment. We trust green-tier sites' headers —
    auth_wall on green tier is a false positive."""
    director = BrowserDirector()
    assessment = director.assess(
        PageSnapshot(
            url="https://github.com/colbymchenry/codegraph",
            visible_text=(
                "Sign in. Sign up. README.md. Pre-indexed code knowledge graph "
                "for AI coding tools. About cookies. Privacy."
            ),
            visible_buttons=("Sign in", "Sign up", "Star"),
        )
    )

    assert assessment.tier == SiteTier.GREEN
    # AUTH_WALL is still IN the blocker tuple (the detector saw "sign in"),
    # but the assessment must NOT SWITCH_SOURCE because we're on green tier.
    assert BlockerType.AUTH_WALL in assessment.blockers
    assert assessment.action != DirectorAction.SWITCH_SOURCE


def test_assess_still_blocks_auth_wall_on_yellow_tier_sites() -> None:
    """A 'Sign in to continue' prompt on an unknown (yellow-tier) site IS
    a real signal — the page is gating content behind auth. Keep the
    SWITCH_SOURCE behavior in that case."""
    director = BrowserDirector()
    assessment = director.assess(
        PageSnapshot(
            url="https://news.example.com/article/123",
            visible_text="Sign in to continue reading this article.",
        )
    )

    assert assessment.tier == SiteTier.YELLOW
    assert BlockerType.AUTH_WALL in assessment.blockers
    assert assessment.action == DirectorAction.SWITCH_SOURCE
    assert assessment.reason == "gated page"


def test_assess_still_blocks_paywall_on_green_tier() -> None:
    """PAYWALL is the OTHER blocker the old code grouped with AUTH_WALL.
    Unlike auth_wall, paywall on a green-tier site IS a real signal —
    the site has gated this specific URL behind a subscription. Keep
    the SWITCH_SOURCE behavior."""
    director = BrowserDirector()
    assessment = director.assess(
        PageSnapshot(
            url="https://docs.github.com/some/private/article",
            visible_text="Subscribe to continue reading. Members only.",
        )
    )

    assert assessment.tier == SiteTier.GREEN
    assert BlockerType.PAYWALL in assessment.blockers
    assert assessment.action == DirectorAction.SWITCH_SOURCE


def test_choose_cookie_dismiss_target_prefers_reject() -> None:
    snapshot = PageSnapshot(
        url="https://example.com",
        visible_text="We use cookies.",
        visible_buttons=("Accept all", "Reject all"),
    )

    assert choose_cookie_dismiss_target(snapshot) == "role=button:Reject all"


def test_choose_overlay_dismiss_target_requires_obvious_close_button() -> None:
    snapshot = PageSnapshot(
        url="https://example.com",
        visible_text="Advertisement",
        visible_buttons=("Learn more", "Close"),
    )

    assert choose_overlay_dismiss_target(snapshot) == "role=button:Close"


def test_build_scene_for_green_source_allows_click_and_type() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://playwright.dev/docs/locators",
            topic="Playwright locators",
            highlight="Locators",
            desired_click="role=button:Docs",
            desired_type_target="css=#topic-box",
            desired_type_value="agent browser",
        )
    )

    compiled = compile_segment(plan)
    payloads = [json.loads(marker.payload) for marker in compiled.markers]

    assert [payload["op"] for payload in payloads] == ["navigate", "highlight", "click", "type"]
    assert "[CUE:" not in compiled.spoken_text


def test_build_scene_for_green_source_does_not_navigate_to_fallback() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://playwright.dev/docs/locators",
            topic="Playwright locators",
            fallback_url="https://docs.github.com",
            highlight="Locators",
        )
    )

    payloads = [json.loads(marker.payload) for marker in compile_segment(plan).markers]

    assert payloads[0]["target"] == "https://playwright.dev/docs/locators"


def test_build_scene_for_yellow_source_is_read_only() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://example.com/article",
            topic="unknown article",
            highlight="Example Domain",
            desired_click="role=button:Subscribe",
            desired_type_target="css=input",
            desired_type_value="hello",
        )
    )

    payloads = [json.loads(marker.payload) for marker in compile_segment(plan).markers]

    assert [payload["op"] for payload in payloads] == ["navigate", "highlight"]


def test_build_scene_switches_to_fallback_for_red_or_blocked_source() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://example.com/login",
            topic="private account page",
            fallback_url="https://docs.github.com",
        )
    )

    compiled = compile_segment(plan)
    payloads = [json.loads(marker.payload) for marker in compiled.markers]

    assert "I will not fight the page" in compiled.spoken_text
    assert payloads == [{"lead_ms": 0, "op": "navigate", "target": "https://docs.github.com"}]


def test_build_scene_can_dismiss_cookie_banner_before_highlighting() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://docs.browserbase.com",
            topic="Browserbase docs",
            highlight="Browser automation",
            snapshot=PageSnapshot(
                url="https://docs.browserbase.com",
                visible_text="We use cookies for analytics.",
                visible_buttons=("Accept all", "Reject all"),
            ),
        )
    )

    payloads = [json.loads(marker.payload) for marker in compile_segment(plan).markers]

    assert [payload["op"] for payload in payloads] == ["navigate", "click", "highlight"]
    assert payloads[1]["target"] == "role=button:Reject all"


def test_build_scene_can_close_safe_overlay_before_highlighting() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://playwright.dev/docs/locators",
            topic="Playwright docs",
            highlight="Locators",
            snapshot=PageSnapshot(
                url="https://playwright.dev/docs/locators",
                visible_text="Advertisement",
                visible_buttons=("Close",),
            ),
            desired_click="role=button:Docs",
        )
    )

    payloads = [json.loads(marker.payload) for marker in compile_segment(plan).markers]

    assert [payload["op"] for payload in payloads] == ["navigate", "click", "highlight"]
    assert payloads[1]["target"] == "role=button:Close"


def test_build_scene_stops_after_navigation_when_overlay_has_no_safe_close() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://playwright.dev/docs/locators",
            topic="Playwright docs",
            highlight="Locators",
            snapshot=PageSnapshot(
                url="https://playwright.dev/docs/locators",
                visible_text="Advertisement",
                visible_buttons=("Learn more",),
            ),
        )
    )

    payloads = [json.loads(marker.payload) for marker in compile_segment(plan).markers]

    assert [payload["op"] for payload in payloads] == ["navigate"]
    assert "I do not see a safe close control" in plan.narration
