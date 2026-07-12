"""Visible browser executor for timed showrunner cues."""

from __future__ import annotations

import asyncio
import base64
import logging
import platform
import random
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus, urlparse

from .browser_scout import ScoutLimits, snapshot_page
from .browser_targets import BrowserTargetError, parse_element_index_target, resolve_element_index_target
from .cues import BrowserCue
from .movement_model import cursor_path, wander_targets, wheel_deltas


logger = logging.getLogger(__name__)

HeadlessMode = bool | Literal["new"]


class BrowserActionError(RuntimeError):
    """Raised when a browser cue cannot be executed."""


@dataclass(frozen=True)
class BrowserExecutorConfig:
    headless: HeadlessMode = True
    browser_channel: str | None = None
    viewport_width: int = 1920
    viewport_height: int = 1080
    use_native_viewport: bool | None = None
    # Finite by design. Playwright treats timeout=0 as INFINITE, so
    # set_default_timeout(0) let a stuck action hang the showrunner FOREVER —
    # live freeze 2026-06-06: an `op=point` → scroll_into_view_if_needed() on a
    # detached/0-box GitHub node never returned, wedging the whole loop at ~48m
    # (process alive, zero pushes, stream dark). With finite caps a stuck action
    # raises TimeoutError → execute() wraps it BrowserActionError → the cue is
    # skipped and the show continues. Override per-construction if a path needs
    # longer; do NOT set back to 0.
    nav_timeout_ms: int = 30_000
    action_timeout_ms: int = 8_000
    slow_mo_ms: int = 0
    start_maximized: bool = False
    user_data_dir: str | None = None
    # 2026-06-01: lock the emulated color scheme so GitHub doesn't flash
    # dark↔white on every nav/back (it follows prefers-color-scheme; an unlocked
    # context re-defaults each navigation). "dark" reads better on stream.
    color_scheme: str = "dark"
    cursor_speed_scale: float = 0.7  # 2026-05-31: snappier cue cursor (was 1.0) to shrink serial backlog
    scroll_step_px: int = 95
    scroll_step_delay_ms: int = 18
    scroll_settle_ms: int = 160
    cursor_wander_px: int = 10
    cursor_wander_steps: int = 3
    # Episode mode: allow `point` to smooth-scroll its target to center when
    # offscreen (mirrors `_highlight`). Default OFF keeps the reactive path's
    # "points only land on the current viewport" behavior byte-for-byte.
    point_autoscroll: bool = False


@dataclass(frozen=True)
class BrowserActionResult:
    op: str
    target: str | None
    ok: bool
    detail: str = ""
    # 2026-06-01: a point/highlight that resolved NO usable box (or a degenerate
    # zero-area box) and therefore moved the cursor nowhere. `ok` stays True (a
    # cosmetic miss must never trip the failure breaker), but the pipeline logs
    # result=skipped so silent no-ops stop hiding as result=ok. Before this, a
    # file-tree `text=AGENTS.md AGENTS.md:` point that hit a junk/no-box element
    # returned ok=True in ~7ms with zero cursor travel and looked successful.
    skipped: bool = False


class BrowserExecutor:
    """Long-lived Playwright browser controlled by showrunner cues.

    This is the first real browser-host primitive. It intentionally supports
    only deterministic operations; higher-level agents can scout pages and
    produce cues, but this executor performs the visible timed actions.
    """

    def __init__(self, config: BrowserExecutorConfig = BrowserExecutorConfig()):
        self._cfg = config
        self._pw = None
        self._browser = None
        self._context = None
        # Multi-tab state: a list of pages with one designated active index.
        # Single-tab installations have len(_pages) == 1.
        self._pages: list = []
        self._active_index: int = 0
        # Playwright doesn't expose current mouse coordinates; we track them
        # locally so we can draw Bezier paths between successive positions.
        self._cursor_pos: tuple[float, float] = _parking_position({
            "width": config.viewport_width,
            "height": config.viewport_height,
        })
        self._mouse_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._pages:
            return
        try:
            from playwright.async_api import async_playwright
        except Exception as e:  # pragma: no cover - environment dependent
            raise BrowserActionError(f"playwright is not installed: {e}") from e

        self._pw = await async_playwright().start()
        launch_args = [
            # `--disable-blink-features=AutomationControlled` was here to hide
            # navigator.webdriver from login pages, but Chrome stable lists it
            # as a "bad flag" and shows a yellow infobar — visible on the OBS
            # stream. We get the same automation-hiding effect from the
            # add_init_script call below, which has no banner.
            # Long-running window flags: without these, Chromium throttles
            # JS / timers / requestAnimationFrame on any tab it considers
            # backgrounded or occluded. When the page is only "viewed" by
            # OBS Window Capture (the OS sees no foreground user), Chromium
            # may treat the renderer as occluded and slow it down, which
            # surfaces as spurious cue lag and visible jank during the
            # stream. The last flag is macOS-specific and disables the
            # native-occlusion-detection codepath that triggers on OBS
            # captures.
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            f"--window-size={self._cfg.viewport_width},{self._cfg.viewport_height}",
            "--window-position=0,0",
            # Suppress the "Restore pages?" / session-crashed bubble Chrome shows
            # after an unclean exit (every stack restart SIGTERM/SIGKILLs the
            # browser, so Chrome thinks it crashed). The bubble lands top-right of
            # the OBS capture and can eat the first cursor click. Both flags cover
            # the Chrome version range.
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
        ]
        if self._cfg.start_maximized:
            launch_args.append("--start-maximized")
        launch_kwargs = {
            "headless": self._cfg.headless,
            "slow_mo": self._cfg.slow_mo_ms,
            "args": launch_args,
            "chromium_sandbox": True,
            # Suppresses the "Chrome is being controlled by automated test
            # software" infobar — Playwright adds --enable-automation by
            # default and that bar shows up on the OBS capture.
            "ignore_default_args": ["--enable-automation"],
        }
        if self._cfg.browser_channel:
            launch_kwargs["channel"] = self._cfg.browser_channel
        context_kwargs = {
            "no_viewport": True,
        } if self._use_native_viewport() else {
            "viewport": {
                "width": self._cfg.viewport_width,
                "height": self._cfg.viewport_height,
            }
        }
        # Lock the color scheme context-wide (applies to every page/tab) so
        # GitHub renders one theme consistently — no dark↔white flash on nav.
        if self._cfg.color_scheme:
            context_kwargs["color_scheme"] = self._cfg.color_scheme
        if self._cfg.user_data_dir:
            Path(self._cfg.user_data_dir).expanduser().mkdir(parents=True, exist_ok=True)
            self._context = await self._pw.chromium.launch_persistent_context(
                str(Path(self._cfg.user_data_dir).expanduser()),
                **launch_kwargs,
                **context_kwargs,
            )
            self._browser = self._context.browser
            pages = list(self._context.pages)
            first_page = pages[0] if pages else await self._context.new_page()
        else:
            self._browser = await self._pw.chromium.launch(**launch_kwargs)
            # Use a single shared context so cookies/storage persist across tabs.
            self._context = await self._browser.new_context(**context_kwargs)
            first_page = await self._context.new_page()
            pages = [first_page]
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        # Persist GitHub's theme so it never re-defaults to light mid-show: pin
        # the `color_mode` cookie to dark (the context's color_scheme lock above
        # already kills the prefers-color-scheme flash; this stops GitHub's own
        # server/JS from switching). Best-effort — a cookie-format drift must
        # never break startup.
        if (self._cfg.color_scheme or "").lower() == "dark":
            try:
                await self._context.add_cookies([{
                    "name": "color_mode",
                    "value": (
                        '{"color_mode":"dark",'
                        '"light_theme":{"name":"light","color_mode":"light"},'
                        '"dark_theme":{"name":"dark","color_mode":"dark"}}'
                    ),
                    "domain": ".github.com",
                    "path": "/",
                }])
            except Exception as e:  # noqa: BLE001 — theme cookie is cosmetic
                logger.info("browser_executor.color_mode_cookie_skipped error=%s", str(e)[:120])
        for page in pages:
            page.set_default_timeout(self._cfg.action_timeout_ms)
            # Belt-and-suspenders: also emulate the scheme per-page (context-level
            # already covers new tabs, but this guarantees the first page too).
            if self._cfg.color_scheme:
                try:
                    await page.emulate_media(color_scheme=self._cfg.color_scheme)
                except Exception:  # noqa: BLE001
                    pass
        self._pages = pages
        self._active_index = 0
        self._cursor_pos = _parking_position(await self.viewport_size())
        await self._reset_browser_zoom()
        await self._inject_overlay()
        logger.info("browser_executor.started")

    async def aclose(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._pw is not None:
            await self._pw.stop()
        self._pages = []
        self._active_index = 0
        self._context = None
        self._browser = None
        self._pw = None

    async def __aenter__(self) -> "BrowserExecutor":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def page(self):
        if not self._pages:
            raise BrowserActionError("browser executor is not started")
        return self._pages[self._active_index]

    @property
    def pages(self) -> list:
        return list(self._pages)

    @property
    def active_tab_index(self) -> int:
        return self._active_index

    async def execute(self, cue: BrowserCue) -> BrowserActionResult:
        await self.start()
        try:
            if cue.op != "navigate":
                await self._ensure_overlay()
            if cue.op == "navigate":
                return await self._navigate(cue)
            if cue.op == "point":
                return await self._point(cue)
            if cue.op == "highlight":
                return await self._highlight(cue)
            if cue.op == "click":
                return await self._click(cue)
            if cue.op == "scroll":
                return await self._scroll(cue)
            if cue.op == "type":
                return await self._type(cue)
            if cue.op == "navigate_address_bar":
                return await self._navigate_address_bar(cue)
            if cue.op == "google_search":
                return await self._google_search(cue)
            if cue.op == "google_visit":
                return await self._google_visit(cue)
            if cue.op == "wander":
                return await self._wander(cue)
            if cue.op == "back":
                return await self._back(cue)
            if cue.op == "forward":
                return await self._forward(cue)
            if cue.op == "new_tab":
                return await self._new_tab(cue)
            if cue.op == "close_tab":
                return await self._close_tab(cue)
            if cue.op == "switch_tab":
                return await self._switch_tab(cue)
            if cue.op == "scroll_to_anchor":
                return await self._scroll_to_anchor(cue)
            if cue.op == "scroll_to_element":
                return await self._scroll_to_element(cue)
            if cue.op == "read_scan":
                return await self._read_scan(cue)
        except BrowserActionError:
            raise
        except Exception as e:
            raise BrowserActionError(f"{cue.op} failed: {type(e).__name__}: {e}") from e
        raise BrowserActionError(f"unsupported cue op: {cue.op}")

    async def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        await self.page.screenshot(path=str(path), full_page=False)
        return path

    async def screenshot_bytes(self, *, full_page: bool = False, jpeg_quality: int | None = 70) -> bytes:
        """Return raw PNG/JPEG bytes for the current visible viewport.

        Used as the planner's vision input. We default to JPEG with
        quality=70 because Claude vision pricing is per-image-bytes-equivalent,
        and the viewport-only crop keeps token cost in check. `full_page=True`
        is mostly for debugging.
        """
        if jpeg_quality is not None:
            return await self.page.screenshot(type="jpeg", quality=int(jpeg_quality), full_page=full_page)
        return await self.page.screenshot(type="png", full_page=full_page)

    async def snapshot(self, *, limits: ScoutLimits | None = None):
        await self.start()
        return await snapshot_page(self.page, limits or ScoutLimits())

    async def _navigate(self, cue: BrowserCue) -> BrowserActionResult:
        url = cue.value or cue.target
        if not url:
            raise BrowserActionError("navigate cue requires target or value URL")
        # If we're already on this URL, do NOT call page.goto — that would
        # reload the page (visually "restart" the scene) and force a fresh
        # render. Just refresh the overlay + move the cursor. The cue still
        # counts as fired so the loop progresses.
        current = (self.page.url or "").rstrip("/")
        target = url.rstrip("/")
        if current == target:
            await self._inject_overlay()
            await self._settle_after_page_change()
            return BrowserActionResult(op=cue.op, target=url, ok=True, detail=f"already_at:{self.page.url}")
        await self.page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._settle_after_page_change()
        return BrowserActionResult(op=cue.op, target=url, ok=True, detail=self.page.url)

    async def _point(self, cue: BrowserCue) -> BrowserActionResult:
        target = await self._resolve_runtime_target(cue.target)
        locator = self._locator(target)
        # Reactive mode (point_autoscroll=False): NEVER scroll. An offscreen
        # point is a harmless no-op — spamming `point` is fine, but a page
        # yank is not (live failure 2026-05-27: `scroll far_down` then
        # `point text=About` snapped the page back to the top sidebar).
        #
        # Episode mode (point_autoscroll=True): ALWAYS smooth-scroll-to-center
        # before pointing. Even visible-at-edge targets get re-centered so
        # the cursor lands in the comfortable middle of the viewport. The
        # browser's scrollIntoView with block:'center' is a no-op when the
        # target is already centered, so there's no extra animation cost
        # for already-comfortable targets.
        if self._cfg.point_autoscroll:
            try:
                locator, box = await self._resolve_locator_and_box(
                    locator, target, scroll=True, force_center=True,
                )
            except BrowserActionError:
                return self._point_no_box_result(cue, target, "no_box")
        else:
            try:
                locator, box = await self._resolve_locator_and_box(locator, target, scroll=False)
            except BrowserActionError:
                return self._point_no_box_result(cue, target, "no_box")
        # A degenerate zero-area box (e.g. GitHub's file-row <a>, whose visible
        # text lives in a 0×0 truncate container — verified live 2026-06-01) is
        # a no-op: the cursor would "travel" to a point with no visible target.
        # Surface it as skipped, not a successful point.
        if float(box.get("width", 0)) < 1.0 or float(box.get("height", 0)) < 1.0:
            return self._point_no_box_result(cue, target, "zero_box")
        cursor = await self._cursor_for_locator(locator, fallback="default")
        await self._move_cursor(box["x"] + box["width"] * 0.84, box["y"] + box["height"] * 0.74, cursor)
        await self._idle_wander(steps=max(1, int(self._cfg.cursor_wander_steps)), cursor=cursor)
        return BrowserActionResult(op=cue.op, target=target, ok=True)

    def _point_no_box_result(self, cue: BrowserCue, target: str | None, why: str) -> BrowserActionResult:
        """A point/highlight that resolved no usable box (or a zero-area one).
        Logged as `cue_point_no_box` and returned skipped (ok=True so it never
        trips the failure breaker — a cosmetic cursor miss must not stop the
        show — but `result=skipped` in the lifecycle so it stops hiding as ok)."""
        logger.info(
            "browser_executor.cue_point_no_box op=%s target=%r reason=%s",
            cue.op, (target or "")[:80], why,
        )
        return BrowserActionResult(
            op=cue.op, target=target, ok=True, skipped=True, detail=f"point_{why}",
        )

    async def _highlight(self, cue: BrowserCue) -> BrowserActionResult:
        """Visual-highlight a target via native browser text-selection.

        The avatar's cursor drags across the target's bounding box, which
        triggers the browser's own text-selection highlight (the OS-native
        teal/blue selection color). No overlay rectangle is drawn — the
        selection itself IS the highlight.

        Fallback ladder when the locator's exact box isn't directly
        clickable (e.g., the target is an inline span inside a block
        element): try with auto-scroll, then fall back to a DOM-text box
        for the nearest matching text. In every case the cursor still
        drags across the area, so the viewer sees motion even if the
        underlying text isn't formally selectable (e.g., on an image).
        """
        target = await self._resolve_runtime_target(cue.target)
        locator = self._locator(target)
        detail = ""
        # Episode mode (point_autoscroll=True): smooth-scroll-to-center
        # the target FIRST, then do the drag-select. This keeps the
        # highlighted text in the comfortable middle band of the viewport
        # instead of at the top/bottom edge.
        if self._cfg.point_autoscroll:
            try:
                locator, box = await self._resolve_locator_and_box(
                    locator, target, scroll=True, force_center=True,
                )
                detail = "auto_scrolled_to_target"
            except BrowserActionError as original_error:
                fallback_box = await self._visible_text_box(target, scroll=True)
                if fallback_box is None:
                    raise original_error
                await self._drag_select_box(fallback_box)
                return BrowserActionResult(
                    op=cue.op,
                    target=target,
                    ok=True,
                    detail="dom_text_fallback",
                )
        else:
            try:
                locator, box = await self._resolve_locator_and_box(locator, target, scroll=False)
            except BrowserActionError:
                try:
                    locator, box = await self._resolve_locator_and_box(locator, target, scroll=True)
                    detail = "auto_scrolled_to_target"
                except BrowserActionError as original_error:
                    fallback_box = await self._visible_text_box(target, scroll=True)
                    if fallback_box is None:
                        raise original_error
                    await self._drag_select_box(fallback_box)
                    return BrowserActionResult(
                        op=cue.op,
                        target=target,
                        ok=True,
                        detail="dom_text_fallback",
                    )
        # Same zero-area guard as _point: a 0×0 box drag-selects nothing and
        # the highlight is an invisible no-op — surface it as skipped, not ok.
        if float(box.get("width", 0)) < 1.0 or float(box.get("height", 0)) < 1.0:
            return self._point_no_box_result(cue, target, "zero_box")
        await self._drag_select_box(box)
        await self._select_text(locator, target)
        return BrowserActionResult(op=cue.op, target=target, ok=True, detail=detail)

    async def _click(self, cue: BrowserCue) -> BrowserActionResult:
        target = await self._resolve_runtime_target(cue.target)
        locator = self._locator(target)
        locator, box = await self._resolve_locator_and_box(locator, target)
        before_url = self.page.url
        await self._move_cursor(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, "handpointing")
        await self._idle_wander(steps=1, cursor="handpointing")
        await self.page.evaluate("() => window.__showrunnerOverlay.clickPulse()")
        await locator.click()
        await self.page.wait_for_timeout(250)
        await self._inject_overlay()
        if not _same_url_for_executor(self.page.url, before_url):
            await self._settle_after_page_change()
            return BrowserActionResult(op=cue.op, target=target, ok=True, detail=f"navigated:{self.page.url}")
        await self._idle_wander(steps=max(1, int(self._cfg.cursor_wander_steps)), cursor="default")
        return BrowserActionResult(op=cue.op, target=target, ok=True)

    async def _scroll(self, cue: BrowserCue) -> BrowserActionResult:
        viewport = await self.viewport_size()
        amount = _parse_scroll_amount(cue.value or cue.target, viewport_height=int(viewport.get("height", 800)))
        moved_to_posture = await self._move_to_scroll_posture()
        await self._smooth_scroll(amount)
        await self.page.wait_for_timeout(max(0, int(self._cfg.scroll_settle_ms)))
        if moved_to_posture:
            await self._idle_wander(steps=1, cursor="default")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=str(amount))

    async def _scroll_to_anchor(self, cue: BrowserCue) -> BrowserActionResult:
        """Resolve a repo-map anchor against the LIVE DOM and center it.

        The director resolved the anchor_id at compile time and stored the
        live-DOM selector in `cue.value` (which is otherwise unused for
        this op). We DO NOT trust any frozen coordinates — we let
        Playwright find the element fresh each fire and scroll it into
        view. If the element is no longer present (DOM mutated, page
        navigated, anchor never existed), we fall back to a small natural
        scroll so the avatar's narration doesn't dead-air around a missing
        cue.
        """
        selector = (cue.value or "").strip()
        anchor_id = (cue.target or "").strip()
        if not selector:
            # Defensive: director should always rewrite cue.value. If it
            # didn't, treat as a no-op rather than failing the scene.
            logger.warning(
                "browser_executor.scroll_to_anchor.no_selector",
                extra={"anchor_id": anchor_id},
            )
            return BrowserActionResult(
                op=cue.op,
                target=anchor_id,
                ok=True,
                detail="no_selector",
            )
        moved_to_posture = await self._move_to_scroll_posture()
        try:
            locator = self._locator(selector).first
            # Wait briefly for the element. `scroll_into_view_if_needed`
            # has its own implicit wait, but giving it a tight cap means
            # we never block the audio for more than a moment if the
            # anchor is missing.
            await locator.wait_for(state="attached", timeout=1_500)
            await locator.evaluate(
                "(el) => el.scrollIntoView({block: 'center', behavior: 'smooth'})"
            )
            await self.page.wait_for_timeout(max(0, int(self._cfg.scroll_settle_ms)))
            if moved_to_posture:
                await self._idle_wander(steps=1, cursor="default")
            return BrowserActionResult(
                op=cue.op,
                target=anchor_id,
                ok=True,
                detail=f"resolved:{selector[:80]}",
            )
        except Exception as e:  # noqa: BLE001 — anchor missing is recoverable
            # Anchor didn't resolve. Do a gentle scroll so the avatar
            # narration still has visible motion, then return ok=True so
            # the rest of the scene doesn't get rolled back.
            logger.warning(
                "browser_executor.scroll_to_anchor.fallback",
                extra={
                    "anchor_id": anchor_id,
                    "selector": selector[:120],
                    "error_type": type(e).__name__,
                    "error": str(e)[:200],
                },
            )
            try:
                viewport = await self.viewport_size()
                fallback_amount = _parse_scroll_amount(
                    "down", viewport_height=int(viewport.get("height", 800))
                )
                await self._smooth_scroll(fallback_amount)
                await self.page.wait_for_timeout(max(0, int(self._cfg.scroll_settle_ms)))
            except Exception:
                pass
            if moved_to_posture:
                try:
                    await self._idle_wander(steps=1, cursor="default")
                except Exception:
                    pass
            return BrowserActionResult(
                op=cue.op,
                target=anchor_id,
                ok=True,
                detail=f"fallback_scroll:{type(e).__name__}",
            )

    async def _scroll_to_element(self, cue: BrowserCue) -> BrowserActionResult:
        """Scroll the viewport so the cue's target element is centered.

        Companion to `_scroll_to_anchor`. The director stores the
        resolved live-DOM selector in `cue.value` (same shape as
        scroll_to_anchor); `cue.target` keeps the original `element:N`
        for logging/diagnostics. Same live-DOM philosophy: never trust
        a frozen coordinate, always resolve fresh. Falls back to a
        small natural scroll if the element no longer resolves.
        """
        selector = (cue.value or "").strip()
        target_label = (cue.target or "").strip()
        if not selector:
            logger.warning(
                "browser_executor.scroll_to_element.no_selector",
                extra={"target": target_label},
            )
            return BrowserActionResult(op=cue.op, target=target_label, ok=True, detail="no_selector")
        moved_to_posture = await self._move_to_scroll_posture()
        try:
            locator = self._locator(selector).first
            await locator.wait_for(state="attached", timeout=1_500)
            await locator.evaluate(
                "(el) => el.scrollIntoView({block: 'center', behavior: 'smooth'})"
            )
            await self.page.wait_for_timeout(max(0, int(self._cfg.scroll_settle_ms)))
            if moved_to_posture:
                await self._idle_wander(steps=1, cursor="default")
            return BrowserActionResult(
                op=cue.op,
                target=target_label,
                ok=True,
                detail=f"resolved:{selector[:80]}",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "browser_executor.scroll_to_element.fallback",
                extra={
                    "target": target_label,
                    "selector": selector[:120],
                    "error_type": type(e).__name__,
                    "error": str(e)[:200],
                },
            )
            try:
                viewport = await self.viewport_size()
                fallback_amount = _parse_scroll_amount(
                    "down", viewport_height=int(viewport.get("height", 800))
                )
                await self._smooth_scroll(fallback_amount)
                await self.page.wait_for_timeout(max(0, int(self._cfg.scroll_settle_ms)))
            except Exception:
                pass
            if moved_to_posture:
                try:
                    await self._idle_wander(steps=1, cursor="default")
                except Exception:
                    pass
            return BrowserActionResult(
                op=cue.op,
                target=target_label,
                ok=True,
                detail=f"fallback_scroll:{type(e).__name__}",
            )

    async def _type(self, cue: BrowserCue) -> BrowserActionResult:
        if cue.value is None:
            raise BrowserActionError("type cue requires value")
        target = await self._resolve_runtime_target(cue.target)
        locator = self._locator(target)
        locator, box = await self._resolve_locator_and_box(locator, target)
        await self._move_cursor(box["x"] + min(box["width"] * 0.35, 48), box["y"] + box["height"] / 2, "textcursor")
        await self._idle_wander(steps=1, cursor="textcursor")
        await locator.click()
        await self.page.keyboard.type(cue.value, delay=random.randint(22, 48))
        return BrowserActionResult(op=cue.op, target=target, ok=True, detail=cue.value)

    async def _navigate_address_bar(self, cue: BrowserCue) -> BrowserActionResult:
        url = _normalize_navigable_url(cue.value or cue.target)
        if not url:
            raise BrowserActionError("navigate_address_bar requires a valid http(s), file, or localhost URL in target/value")
        before = self.page.url
        focus_combo = "Meta+L" if platform.system() == "Darwin" else "Control+L"
        await self.page.keyboard.press(focus_combo)
        await self.page.wait_for_timeout(90)
        await self.page.keyboard.type(url, delay=random.randint(12, 30))
        await self.page.wait_for_timeout(80)
        await self.page.keyboard.press("Enter")
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        except Exception:
            # Many modern apps keep the same document and mutate history. The
            # post-Enter visual navigation is still the behavior we wanted.
            pass
        detail = f"keyboard:{self.page.url}"
        if _same_url_for_executor(self.page.url, before) and not _same_url_for_executor(self.page.url, url):
            await self.page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
            detail = f"keyboard_unconfirmed_goto:{self.page.url}"
        await self._inject_overlay()
        await self._settle_after_page_change()
        return BrowserActionResult(op=cue.op, target=url, ok=True, detail=detail)

    async def _google_search(self, cue: BrowserCue) -> BrowserActionResult:
        query = (cue.value or cue.target or "").strip()
        if not query:
            raise BrowserActionError("google_search cue requires target or value query")
        await self._open_new_page("https://www.google.com/")
        detail = "typed_query"
        try:
            locator = self.page.locator('textarea[name="q"], input[name="q"]').first
            box = await locator.bounding_box()
            if box is None:
                raise BrowserActionError("google search input has no visible box")
            await self._move_cursor(box["x"] + min(box["width"] * 0.35, 120), box["y"] + box["height"] / 2, "textcursor")
            await self._idle_wander(steps=1, cursor="textcursor")
            await locator.click()
            await self.page.keyboard.type(query, delay=random.randint(14, 34))
            await self.page.wait_for_timeout(120)
            await self.page.keyboard.press("Enter")
            await self.page.wait_for_timeout(900)
            try:
                await self.page.wait_for_load_state("domcontentloaded", timeout=self._cfg.nav_timeout_ms)
            except Exception:
                pass
        except Exception:
            search_url = "https://www.google.com/search?q=" + quote_plus(query)
            await self.page.goto(search_url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
            detail = "fallback_search_url"
        for attempt in range(3):
            try:
                await self._reset_browser_zoom()
                await self._inject_overlay()
                await self._move_to_viewing_posture()
                break
            except Exception:
                # Search pages can still be replacing the document when Google
                # returns results. Give it one more beat, then let the next
                # action re-inject the overlay if Google is still mutating.
                if attempt == 2:
                    break
                await self.page.wait_for_timeout(220)
        return BrowserActionResult(op=cue.op, target=query, ok=True, detail=f"{detail}:{self.page.url}")

    async def _google_visit(self, cue: BrowserCue) -> BrowserActionResult:
        """Compound op: search Google for the target URL, click the first
        matching result, fall back to direct navigate if nothing matches.

        Used by chat-ack scenes so viewer-submitted repo URLs land via a
        visible search-then-click instead of a cold direct navigate.
        The audience SEES the avatar Google the repo, find it in results,
        and click — much more theatrical than a teleport.

        Result-matching strategy:
          1. Parse a github owner/repo slug from `cue.target`
          2. Build CSS selectors that match Google result `<a>` tags
             whose href contains the slug directly OR URL-encoded
             (Google wraps result links in `/url?q=https%3A%2F%2F...`)
          3. Click the first locator that resolves; on any timeout/miss
             fall through to direct `page.goto(target)`

        Always succeeds (worst case = direct navigate fallback) — chat
        acks must never fail mid-scene because the avatar already
        promised the viewer it'd go look at the repo.
        """
        target_url = (cue.target or "").strip()
        if not target_url:
            raise BrowserActionError("google_visit cue requires target URL")

        # Derive a search query — prefer cue.value if the LLM supplied one,
        # else build from the repo slug ("owner/repo github") for clean
        # ranking, else fall back to the raw URL.
        query = (cue.value or "").strip()
        repo_slug = ""
        slug_match = re.search(r"github\.com/([\w.-]+/[\w.-]+)", target_url)
        if slug_match:
            repo_slug = slug_match.group(1).rstrip("/")
        if not query:
            query = f"{repo_slug} github" if repo_slug else target_url

        # Open Google + type the query (same path as the existing
        # _google_search). Wrapped in try/except so we always have a
        # rendered results page (direct URL fallback if typing fails).
        await self._open_new_page("https://www.google.com/")
        typed_ok = False
        try:
            locator = self.page.locator('textarea[name="q"], input[name="q"]').first
            box = await locator.bounding_box()
            if box is None:
                raise BrowserActionError("google search input has no visible box")
            await self._move_cursor(
                box["x"] + min(box["width"] * 0.35, 120),
                box["y"] + box["height"] / 2,
                "textcursor",
            )
            await self._idle_wander(steps=1, cursor="textcursor")
            await locator.click()
            await self.page.keyboard.type(query, delay=random.randint(14, 34))
            await self.page.wait_for_timeout(120)
            await self.page.keyboard.press("Enter")
            await self.page.wait_for_timeout(900)
            try:
                await self.page.wait_for_load_state(
                    "domcontentloaded", timeout=self._cfg.nav_timeout_ms
                )
            except Exception:
                pass
            typed_ok = True
        except Exception:
            search_url = "https://www.google.com/search?q=" + quote_plus(query)
            await self.page.goto(
                search_url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms
            )

        # Build candidate selectors. Order matters — most specific first.
        selectors: list[str] = []
        if repo_slug:
            slug_encoded = repo_slug.replace("/", "%2F")
            # Google's actual result href patterns. Both direct and
            # /url?q= wrapped, encoded and unencoded forms.
            selectors.append(f'a[href*="github.com/{repo_slug}"]')
            selectors.append(f'a[href*="github.com%2F{slug_encoded}"]')
        # Generic: any link mentioning the full target URL.
        selectors.append(f'a[href*="{target_url}"]')

        await self.page.wait_for_timeout(400)  # let results settle
        clicked = False
        clicked_selector = ""
        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                # Brief existence check before scrolling/clicking.
                if await loc.count() == 0:
                    continue
                await loc.scroll_into_view_if_needed(timeout=2000)
                # 2026-05-29: BEFORE the click, move the avatar's visible
                # cursor overlay onto the result link. Without this, the
                # native `loc.click()` fires invisibly — the page just
                # navigates with no cursor motion. Verified live: user
                # reported "when it navigates to google and clicks on
                # the repo from search results - I don't see cursor".
                # We use the same hand-pointing cursor + center-of-bbox
                # placement as the regular `_click` op so the result-
                # click reads identically to any other visible-link
                # click in the show.
                try:
                    result_box = await loc.bounding_box()
                except Exception:
                    result_box = None
                if result_box is not None:
                    await self._move_cursor(
                        result_box["x"] + result_box["width"] / 2,
                        result_box["y"] + result_box["height"] / 2,
                        "handpointing",
                    )
                    await self._idle_wander(steps=1, cursor="handpointing")
                await loc.click(timeout=3000)
                clicked = True
                clicked_selector = sel
                break
            except Exception:
                continue

        if not clicked:
            # Last resort: direct navigate. Audience sees a brief Google
            # results flash and then the repo — not ideal but the scene
            # still completes and the chat ack's promise is honored.
            try:
                await self.page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=self._cfg.nav_timeout_ms,
                )
            except Exception:
                pass
            await self._reset_browser_zoom()
            await self._inject_overlay()
            await self._move_to_viewing_posture()
            return BrowserActionResult(
                op=cue.op,
                target=target_url,
                ok=True,
                detail=f"fallback_direct_navigate:{self.page.url}",
            )

        # Clicked the result. Wait for navigation, then settle the page.
        try:
            await self.page.wait_for_load_state(
                "domcontentloaded", timeout=self._cfg.nav_timeout_ms
            )
        except Exception:
            pass
        await self._reset_browser_zoom()
        await self._inject_overlay()
        await self._move_to_viewing_posture()
        return BrowserActionResult(
            op=cue.op,
            target=target_url,
            ok=True,
            detail=f"clicked_from_google:{clicked_selector}:{self.page.url}",
        )

    async def _wander(self, cue: BrowserCue) -> BrowserActionResult:
        duration_ms = _parse_wait_ms(cue.value or cue.target)
        await self._visible_wander(duration_ms=duration_ms or 1200)
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=str(duration_ms or 650))

    async def _read_scan(self, cue: BrowserCue) -> BrowserActionResult:
        """Reading-scan: the host READS the page top-to-bottom before reacting.

        On a fresh GitHub repo root the README sits BELOW the fold (file tree +
        About fill the first screen), so the old in-place scan swept repo
        chrome, not the README. This version (1) scrolls the README/prose body
        into view, then (2) interleaves a left→right cursor sweep across the top
        readable line(s) with a GENTLE scroll down, re-querying line boxes each
        beat so the cursor and the page move DOWN the README together. `value`/
        `target` = duration ms (default 5000, clamped 1500-12000).

        HARD wall-clock budget (2026-06-03): the scan STOPS the instant
        `duration_ms` is spent — checked before every cursor move and scroll —
        so a slow page (heavy snapshots, long bezier moves) can't blow the beat
        out to 7-8s and lag the next scene's cues. Line boxes come from a CHEAP
        per-viewport `page.evaluate` (not a full browser_scout snapshot), which
        was the dominant cost. Viewport-changing: it scrolls (so it's in
        VIEWPORT_CHANGING_OPS). Holds the mouse lock for the whole scan so
        idle_wander can't fight it. Falls back to a free in-place drift when no
        readable text lines ever appear (e.g. a virtualized code blob)."""
        import time as _time

        duration_ms = _parse_wait_ms(cue.value or cue.target) or 5000
        duration_ms = max(1500, min(int(duration_ms), 12_000))
        viewport = await self.viewport_size()
        height = max(1, int(viewport.get("height", self._cfg.viewport_height)))

        # STEP 1 — get onto the prose. The README markdown is injected AFTER
        # domcontentloaded and lives below the fold on a repo root; scroll its
        # first heading to the top so the scan reads README, not file tree.
        await self._scroll_readme_into_view()

        # STEP 2 — scroll-as-you-read, under a HARD wall-clock deadline. Each
        # beat re-queries the visible read lines (cheap), sweeps the top one or
        # two, then gently scrolls the next screenful in. The deadline (not a
        # step count) is the cap; max_steps is only a sanity/test bound so a
        # mocked-instant page can't loop unboundedly.
        deadline = _time.monotonic() + duration_ms / 1000.0
        expired = lambda: _time.monotonic() >= deadline  # noqa: E731
        max_steps = 8
        scanned = 0
        empty_streak = 0
        async with self._mouse_lock:
            for _step in range(max_steps):
                if expired():
                    break
                lines = await self._visible_read_line_boxes(max_lines=8)
                if not lines:
                    empty_streak += 1
                    # No prose here. Bail to the drift fallback only if we have
                    # found NOTHING after two probes; otherwise scroll on — the
                    # README may start lower (sparse top, big hero image, etc.).
                    if empty_streak >= 2 and scanned == 0:
                        break
                    await self._smooth_scroll(int(height * 0.5))
                    continue
                empty_streak = 0
                for (y, x, w, h) in lines[:2]:
                    if expired():
                        break
                    ty = y + h * 0.5
                    left = x + min(w * 0.06, 24.0)
                    right = x + min(w * 0.9, w - 16.0)
                    await self._move_cursor_locked(left, ty, "default")
                    await self.page.wait_for_timeout(150)
                    if expired():
                        scanned += 1
                        break
                    await self._move_cursor_locked(max(left + 8.0, right), ty, "default")
                    await self.page.wait_for_timeout(210)
                    scanned += 1
                # Gentle scroll down to bring the next lines in (unless we're
                # out of time — don't scroll past the end with no read left).
                if not expired():
                    await self._smooth_scroll(int(height * 0.42))
        if scanned == 0:
            logger.info("browser_executor.read_scan_fallback reason=no_read_lines elements=0")
            await self._visible_wander(duration_ms=duration_ms)
            return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="scan_fallback")
        logger.info("browser_executor.read_scan scanned_lines=%d budget_ms=%d", scanned, duration_ms)
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=f"scanned:{scanned}")

    # Visible text lines in the README/prose block within the current viewport,
    # cheaply (one page.evaluate — NOT a full browser_scout snapshot, which was
    # the dominant cost of the reading scan). Returns (y, x, w, h) tuples sorted
    # top→bottom, filtered to the comfortable reading band.
    _READ_LINE_BOXES_JS = r"""
    (maxLines) => {
      const block =
        document.querySelector('article.markdown-body') ||
        document.querySelector('.markdown-body') ||
        document.querySelector('#readme article') ||
        document.querySelector('#readme');
      if (!block) return [];
      const h = window.innerHeight || 800;
      const out = [];
      const els = block.querySelectorAll('p, li, h1, h2, h3, h4, blockquote, td, pre');
      for (const el of els) {
        const r = el.getBoundingClientRect();
        if (!r || r.width < 40 || r.height < 10 || r.height > h * 0.5) continue;
        if (r.top < h * 0.02 || r.top > h - 24) continue;
        const txt = (el.innerText || el.textContent || '').trim();
        if (txt.length < 2) continue;
        out.push({ x: r.left, y: r.top, width: r.width, height: r.height });
        if (out.length >= maxLines) break;
      }
      out.sort((a, b) => a.y - b.y);
      return out;
    }
    """

    async def _visible_read_line_boxes(self, *, max_lines: int = 8) -> list[tuple[float, float, float, float]]:
        try:
            rows = await self.page.evaluate(self._READ_LINE_BOXES_JS, max_lines)
        except Exception:  # noqa: BLE001 — a query hiccup must not break the beat
            return []
        out: list[tuple[float, float, float, float]] = []
        for r in rows or ():
            try:
                out.append((float(r["y"]), float(r["x"]), float(r["width"]), float(r["height"])))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def _scroll_readme_into_view(self) -> None:
        """Bring the README / prose body into view before a reading scan.

        On a GitHub repo root the README sits BELOW the file tree + About
        sidebar, so a scan of the initial viewport reads repo chrome. Scroll
        the README's first heading (or the block) to the top. Fast + best-
        effort: a short wait, then no-op off GitHub / when there's no README
        block (already in prose, e.g. a rendered doc/blob page)."""
        page = self.page
        try:
            # 1200ms: the reading beat now fires read_scan ~2s in, right as the
            # README finishes rendering (GitHub injects it ~1.5-2s after the
            # navigate). This wait lets a slightly-slow load finish so the scan
            # reads PROSE, not the file-tree/About chrome — without burning much
            # of the scan budget. The timeout only fully bites when there's no
            # README (non-repo / code blob), where we bail fast and scan in place.
            await page.wait_for_selector(
                "#readme, article.markdown-body", timeout=1200, state="attached",
            )
        except Exception:
            return  # no README block (non-repo, or a code blob) — scan in place
        for sel in (
            "#readme .markdown-heading", "#readme h1", "#readme h2",
            "article.markdown-body h1", "article.markdown-body h2",
            "#readme", "article.markdown-body",
        ):
            try:
                handle = await page.query_selector(sel)
            except Exception:  # noqa: BLE001
                handle = None
            if handle is not None:
                try:
                    # SMOOTH scroll, not an instant snap (2026-06-03). Playwright's
                    # scroll_into_view_if_needed JUMPS the README to the top — the
                    # audience sees a hard CUT, not the avatar scrolling down to
                    # the prose (operator: "when read scan starts it just cuts to
                    # the start... why not scroll"). scrollIntoView({behavior:
                    # 'smooth'}) animates it like the scroll_to_anchor op does;
                    # give it a beat to finish before the line sweep begins.
                    await handle.evaluate(
                        "(el) => el.scrollIntoView({block: 'start', behavior: 'smooth'})"
                    )
                    await page.wait_for_timeout(650)
                except Exception:  # noqa: BLE001 — best-effort; scan in place if it fails
                    logger.debug("browser_executor.readme_scroll_failed", exc_info=True)
                return

    async def _back(self, cue: BrowserCue) -> BrowserActionResult:
        """Browser back, with optional target-URL fallback.

        When `cue.target` is set, the back op carries a contract: "the
        avatar must end up on this URL." If `page.go_back()` returns
        None (no_history — happens when the current page is the first
        in the tab's history) OR lands on a URL that doesn't match the
        target, fall through to a hard navigate.

        Without the fallback, `back` from the very-first page of a
        session returns `no_history` and the page never changes — and
        downstream point/click cues then run against the wrong DOM and
        all silently `offscreen_skip`. Verified live 2026-05-28: the
        trending_browse scene fired `back` from a ruff repo page that
        had `/trending` only in the HIDDEN preflight executor's history
        (not the visible browser's). go_back returned None, the avatar
        stayed on ruff, all three trending point cues skipped, and the
        pick scene's click was eventually dropped by the divergence
        guard — losing the entire trending episode mid-stream.

        When `cue.target` is None, behaves as pure go-back (used by the
        visit_link round-trip — click external URL, then `back` to
        return to the article)."""
        target = cue.target
        response = await self.page.go_back(wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        if not target:
            # Pure go-back semantics — no URL contract to enforce. This is the
            # cutaway return (visit_link/inspect_link auto-paired back): use the
            # FAST settle so the ~3s README-await + wander don't block the next
            # scene's cues behind a 5s back (2026-06-01 cascade fix). The
            # go_back domcontentloaded wait above is the readiness guard.
            await self._settle_after_page_change(fast=True)
            if response is None:
                return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="no_history")
            return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=self.page.url)

        # Target-bearing back (e.g. trending return). Full settle — may
        # fallback-navigate to a fresh repo that needs its README awaited.
        await self._settle_after_page_change()
        # Verify we landed on the target; otherwise
        # navigate as fallback. Case-insensitive prefix match — query
        # params and trailing slashes shouldn't cause a false miss.
        current = (self.page.url or "").rstrip("/").lower()
        target_norm = target.rstrip("/").lower()
        landed_on_target = current == target_norm or current.startswith(target_norm + "?")
        if response is None or not landed_on_target:
            # go_back failed or landed somewhere else — navigate.
            await self.page.goto(target, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
            await self._inject_overlay()
            await self._settle_after_page_change()
            reason = "no_history" if response is None else f"landed_on:{self.page.url}"
            return BrowserActionResult(
                op=cue.op, target=target, ok=True,
                detail=f"fallback_navigate:{reason}",
            )
        return BrowserActionResult(op=cue.op, target=target, ok=True, detail=self.page.url)

    async def _forward(self, cue: BrowserCue) -> BrowserActionResult:
        response = await self.page.go_forward(wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._settle_after_page_change()
        if response is None:
            return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="no_history")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=self.page.url)

    async def _new_tab(self, cue: BrowserCue) -> BrowserActionResult:
        if self._context is None:
            raise BrowserActionError("browser context not available")
        await self._open_new_page()
        url = cue.value or cue.target
        if url:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._settle_after_page_change()
        return BrowserActionResult(
            op=cue.op,
            target=cue.target,
            ok=True,
            detail=f"tab_index={self._active_index} url={self.page.url}",
        )

    async def _close_tab(self, cue: BrowserCue) -> BrowserActionResult:
        if len(self._pages) <= 1:
            # Never close the last tab; the show would lose its only surface.
            return BrowserActionResult(op=cue.op, target=cue.target, ok=False, detail="only_one_tab")
        closing = self._pages.pop(self._active_index)
        await closing.close()
        self._active_index = max(0, min(self._active_index, len(self._pages) - 1))
        self._cursor_pos = _parking_position(await self.viewport_size())
        await self.page.bring_to_front()
        await self._inject_overlay()
        await self._settle_after_page_change()
        return BrowserActionResult(
            op=cue.op,
            target=cue.target,
            ok=True,
            detail=f"now_active={self._active_index} url={self.page.url}",
        )

    async def _switch_tab(self, cue: BrowserCue) -> BrowserActionResult:
        target = cue.value or cue.target or ""
        target = target.strip()
        if not target:
            raise BrowserActionError("switch_tab cue requires target or value (tab index or URL substring)")
        new_index = self._resolve_tab_index(target)
        if new_index is None:
            raise BrowserActionError(f"switch_tab could not resolve target: {target!r}")
        self._active_index = new_index
        self._cursor_pos = _parking_position(await self.viewport_size())
        await self.page.bring_to_front()
        await self._inject_overlay()
        await self._settle_after_page_change()
        return BrowserActionResult(
            op=cue.op,
            target=cue.target,
            ok=True,
            detail=f"now_active={self._active_index} url={self.page.url}",
        )

    def _resolve_tab_index(self, target: str) -> int | None:
        if target.isdigit():
            candidate = int(target)
            if 0 <= candidate < len(self._pages):
                return candidate
            return None
        lowered = target.lower()
        if lowered.startswith("tab "):
            suffix = lowered[4:].strip()
            if suffix.isdigit():
                candidate = int(suffix)
                if 0 <= candidate < len(self._pages):
                    return candidate
        for i, page in enumerate(self._pages):
            try:
                url = (page.url or "").lower()
            except Exception:  # noqa: BLE001 - page may be navigating
                continue
            if lowered in url:
                return i
        return None

    async def _open_new_page(self, url: str | None = None):
        if self._context is None:
            raise BrowserActionError("browser context not available")
        new_page = await self._context.new_page()
        new_page.set_default_timeout(self._cfg.action_timeout_ms)
        self._pages.append(new_page)
        self._active_index = len(self._pages) - 1
        self._cursor_pos = _parking_position(await self.viewport_size())
        await new_page.bring_to_front()
        if url:
            await new_page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._reset_browser_zoom()
        return new_page

    async def _resolve_runtime_target(self, target: str | None) -> str | None:
        if parse_element_index_target(target) is None:
            return target
        try:
            snapshot = await self.snapshot()
            return resolve_element_index_target(target, snapshot.viewport_elements)
        except BrowserTargetError as e:
            raise BrowserActionError(str(e)) from e

    def _locator(self, target: str | None):
        if not target:
            raise BrowserActionError("cue target is required")
        page = self.page
        if target.startswith("css="):
            return page.locator(target[len("css="):])
        if target.startswith("text="):
            return page.get_by_text(target[len("text="):], exact=False)
        if target.startswith("role="):
            role_and_name = target[len("role="):]
            role, _, name = role_and_name.partition(":")
            return page.get_by_role(role.strip(), name=name.strip() or None)
        return page.get_by_text(target, exact=False)

    async def _target_box(self, target: str | None) -> dict[str, float]:
        locator = self._locator(target)
        _, box = await self._resolve_locator_and_box(locator, target)
        return box

    async def _resolve_locator_and_box(self, locator, target: str | None, *, scroll: bool = True, force_center: bool = False):
        if scroll:
            candidate = await self._first_locator_with_box(locator, target)
            # SMOOTH scroll the target into view, not the default instant
            # scroll_into_view_if_needed. Why: IdleWander scrolls the
            # page during the seed_text playback (every 1.8-4s). By the
            # time a click cue fires ~60s later, the target anchor may
            # be far above or below the current viewport. The previous
            # instant scrollIntoView jumped the page suddenly right
            # before the cursor clicked, which (per operator feedback
            # 2026-05-26 10:33) "looked like it clicked on the header"
            # because the visible cursor was still at its old position
            # when the page snapped. Smooth scrollIntoView animates
            # over ~500-900ms (browser-native; depends on scroll
            # distance) so the audience sees the page glide to the
            # target before the click pulse fires.
            viewport = await self.viewport_size()
            box = await candidate.bounding_box()
            if force_center:
                # Episode-mode point/highlight: ALWAYS center the target,
                # even if technically visible-at-the-edge. Without this the
                # cursor lands in awkward viewport corners (operator
                # feedback 2026-05-28). When the target is already centered,
                # the browser's scrollIntoView is effectively a no-op so
                # there's no extra animation cost.
                needs_scroll = True
            else:
                needs_scroll = (
                    box is None
                    or box.get("y", 0) < 0
                    or box.get("y", 0) > int(viewport.get("height", 800)) - 20
                )
            if needs_scroll:
                try:
                    await candidate.evaluate(
                        "(el) => el.scrollIntoView({block: 'center', behavior: 'smooth'})"
                    )
                    # WAIT FOR SCROLL TO ACTUALLY FINISH before taking
                    # the bounding box. The browser's smooth-scroll
                    # animation takes 300-1000ms depending on distance;
                    # a fixed settle_ms (default 160ms) is too short, so
                    # we'd get the box MID-SCROLL, move the cursor to
                    # that mid-position, and by the time the cursor
                    # arrived the page would have scrolled past — the
                    # cursor visibly lands somewhere the box no longer
                    # is. Live observation 2026-05-26: click pulse
                    # appeared in the wrong place even though
                    # locator.click() still navigated correctly.
                    # Poll the bounding box at 60ms intervals; stop when
                    # two consecutive samples are within 1.5px of each
                    # other on both axes. Hard cap at ~1.2s so we never
                    # block the audio if the page is in continuous
                    # motion (e.g., an auto-playing gif background).
                    last_box = None
                    for _ in range(20):
                        await self.page.wait_for_timeout(60)
                        sample = await candidate.bounding_box()
                        if sample is None:
                            continue
                        if (
                            last_box is not None
                            and abs(sample.get("x", 0) - last_box.get("x", 0)) <= 1.5
                            and abs(sample.get("y", 0) - last_box.get("y", 0)) <= 1.5
                        ):
                            break
                        last_box = sample
                except Exception:
                    # If the JS smooth-scroll fails for any reason
                    # (cross-origin frame, detached element), fall
                    # back to Playwright's instant scroll so the
                    # action still completes.
                    await candidate.scroll_into_view_if_needed()
            box = await candidate.bounding_box()
            if box is None:
                raise BrowserActionError(f"target has no visible box: {target}")
            return candidate, await self._heading_text_box_or(candidate, target, _normalize_box(box))

        viewport = await self.viewport_size()
        count = await self._locator_count(locator)
        for idx in range(min(count, 30)):
            candidate = locator.nth(idx)
            box = await candidate.bounding_box()
            if box is not None and _box_intersects_viewport(box, viewport):
                return candidate, await self._heading_text_box_or(candidate, target, _normalize_box(box))
        raise BrowserActionError(f"target is not visible in current viewport: {target}")

    async def _heading_text_box_or(self, candidate, target, box):
        """Q7 (2026-06-01): a README heading cue resolves to GitHub's heading-
        link anchor (`#user-content-<slug>`) — an empty `<a class="anchor">`
        whose box is the 🔗 link-icon, so the cursor landed on the emoji, not
        the words. When the target is such an anchor, return the box of the
        heading TEXT (the enclosing/sibling h1–h6) resolved LIVE from the DOM —
        works whether the anchor sits inside the heading or as a sibling in
        `.markdown-heading`. Falls back to the original box on any miss."""
        if not _is_heading_anchor_target(target):
            return box
        try:
            hb = await candidate.evaluate(
                "(el) => {"
                "  const h = el.closest('h1,h2,h3,h4,h5,h6')"
                "    || (el.parentElement && el.parentElement.querySelector('h1,h2,h3,h4,h5,h6'))"
                "    || el.previousElementSibling || el.nextElementSibling;"
                "  if (!h) return null;"
                "  const r = h.getBoundingClientRect();"
                "  if (!r || r.width < 1 || r.height < 1) return null;"
                "  return {x: r.x, y: r.y, width: r.width, height: r.height};"
                "}"
            )
        except Exception:  # noqa: BLE001 — best-effort; fall back to the anchor box
            return box
        if not hb:
            return box
        return _normalize_box(hb)

    async def _first_locator_with_box(self, locator, target: str | None):
        count = await self._locator_count(locator)
        if count <= 0:
            raise BrowserActionError(f"target has no visible box: {target}")
        viewport = await self.viewport_size()
        for idx in range(min(count, 30)):
            candidate = locator.nth(idx)
            box = await candidate.bounding_box()
            if box is not None and _box_intersects_viewport(box, viewport):
                return candidate
        for idx in range(min(count, 30)):
            candidate = locator.nth(idx)
            if await candidate.bounding_box() is not None:
                return candidate
        return locator.first

    async def _locator_count(self, locator) -> int:
        try:
            return int(await locator.count())
        except Exception:
            return 1

    async def _cursor_for_locator(self, locator, *, fallback: str = "default") -> str:
        try:
            css_cursor = await locator.evaluate(
                """
                (el) => {
                  const tag = el.tagName.toLowerCase();
                  const role = (el.getAttribute('role') || '').toLowerCase();
                  const cursor = window.getComputedStyle(el).cursor || '';
                  if (cursor && cursor !== 'auto') return cursor;
                  if (tag === 'a' || tag === 'button' || role === 'button' || role === 'link') return 'pointer';
                  if (tag === 'input' || tag === 'textarea' || el.isContentEditable) return 'text';
                  return cursor || 'auto';
                }
                """
            )
        except Exception:
            return fallback
        return _cursor_kind_from_css(str(css_cursor), fallback=fallback)

    async def _select_text(self, locator, target: str | None) -> bool:
        needle = _text_needle(target)
        try:
            return bool(
                await locator.evaluate(
                    """
                    (root, needle) => {
                      const selection = window.getSelection();
                      if (!selection) return false;
                      selection.removeAllRanges();

                      function selectRange(range) {
                        selection.removeAllRanges();
                        selection.addRange(range);
                        return true;
                      }

                      function selectAllOfRoot() {
                        const range = document.createRange();
                        range.selectNodeContents(root);
                        const text = String(root.innerText || root.textContent || '').trim();
                        if (!text) return false;
                        return selectRange(range);
                      }

                      // Highlight overshoot fix (operator feedback 2026-05-28):
                      // the previous behavior unconditionally selected the
                      // entire root element's text via `selectNodeContents`.
                      // When the LLM cue's `text=` locator resolved to a
                      // PARENT element (e.g., the `.markdown-body` div
                      // containing the whole README), the selection
                      // covered the whole README — way past the actual
                      // phrase. Now: when we have a needle, walk text
                      // nodes inside root and select ONLY the needle's
                      // span. Fall back to whole-root when the needle is
                      // empty (css=/role= cues) or not found.
                      const wanted = String(needle || '').replace(/\\s+/g, ' ').trim();
                      if (!wanted) {
                        return selectAllOfRoot();
                      }

                      const wantedLower = wanted.toLowerCase();
                      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
                      const nodes = [];
                      let cumulative = '';
                      let node;
                      while ((node = walker.nextNode())) {
                        const t = node.textContent || '';
                        nodes.push({node, start: cumulative.length, end: cumulative.length + t.length});
                        cumulative += t;
                      }
                      if (nodes.length === 0) return selectAllOfRoot();

                      // Direct case-insensitive find first. If whitespace
                      // collapsing is needed, fall back to a fuzzier search.
                      let startIdx = cumulative.toLowerCase().indexOf(wantedLower);
                      let matchLen = wanted.length;
                      if (startIdx < 0) {
                        // Try whitespace-collapsed search by building a
                        // normalized cumulative and mapping back.
                        const norm = cumulative.replace(/\\s+/g, ' ');
                        const normIdx = norm.toLowerCase().indexOf(wantedLower);
                        if (normIdx < 0) return selectAllOfRoot();
                        // Walk the original string, counting how many
                        // normalized chars we've passed, until we hit normIdx.
                        let origPos = 0, normPos = 0;
                        let lastWasSpace = false;
                        const len = cumulative.length;
                        while (origPos < len && normPos < normIdx) {
                          const ch = cumulative[origPos];
                          if (/\\s/.test(ch)) {
                            if (!lastWasSpace) normPos++;
                            lastWasSpace = true;
                          } else {
                            normPos++;
                            lastWasSpace = false;
                          }
                          origPos++;
                        }
                        startIdx = origPos;
                        // Find the end of the match: advance origPos until
                        // wanted.length normalized chars have been consumed.
                        let consumed = 0;
                        let endPos = origPos;
                        lastWasSpace = false;
                        while (endPos < len && consumed < wanted.length) {
                          const ch = cumulative[endPos];
                          if (/\\s/.test(ch)) {
                            if (!lastWasSpace) consumed++;
                            lastWasSpace = true;
                          } else {
                            consumed++;
                            lastWasSpace = false;
                          }
                          endPos++;
                        }
                        matchLen = endPos - startIdx;
                      }
                      const endIdx = startIdx + matchLen;

                      // Map char offsets back to (node, offset) pairs.
                      let startNode = null, startOffset = 0;
                      let endNode = null, endOffset = 0;
                      for (const n of nodes) {
                        if (startNode === null && n.end > startIdx) {
                          startNode = n.node;
                          startOffset = startIdx - n.start;
                        }
                        if (n.end >= endIdx) {
                          endNode = n.node;
                          endOffset = endIdx - n.start;
                          break;
                        }
                      }
                      if (!startNode || !endNode) return selectAllOfRoot();

                      const range = document.createRange();
                      try {
                        range.setStart(startNode, Math.max(0, startOffset));
                        range.setEnd(endNode, Math.max(0, endOffset));
                      } catch (_e) {
                        return selectAllOfRoot();
                      }
                      return selectRange(range);
                    }
                    """,
                    needle,
                )
            )
        except Exception:
            return False

    async def _visible_text_box(self, target: str | None, *, scroll: bool) -> dict[str, float] | None:
        needle = _text_needle(target)
        if not needle:
            return None
        try:
            box = await self.page.evaluate(
                """
                ({needle, scroll}) => {
                  const wanted = String(needle || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                  if (!wanted) return null;
                  const vw = window.innerWidth || document.documentElement.clientWidth || 0;
                  const vh = window.innerHeight || document.documentElement.clientHeight || 0;

                  function normalizedText(el) {
                    return String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                  }
                  function visible(el) {
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  }
                  function intersects(rect) {
                    return rect.bottom > 0 && rect.right > 0 && rect.top < vh && rect.left < vw;
                  }
                  const selector = [
                    'a', 'button', '[role]', 'h1', 'h2', 'h3', 'p', 'li',
                    'td', 'th', 'summary', 'span', 'code', 'pre', 'blockquote'
                  ].join(',');
                  const matches = [];
                  for (const el of Array.from(document.querySelectorAll(selector))) {
                    if (!visible(el)) continue;
                    const text = normalizedText(el);
                    if (!text || text.length > 900) continue;
                    if (!text.toLowerCase().includes(wanted)) continue;
                    const rect = el.getBoundingClientRect();
                    matches.push({
                      el,
                      textLen: text.length,
                      visibleNow: intersects(rect),
                      area: Math.max(1, rect.width * rect.height),
                    });
                  }
                  if (!matches.length) return null;
                  matches.sort((a, b) => {
                    if (a.visibleNow !== b.visibleNow) return a.visibleNow ? -1 : 1;
                    if (a.textLen !== b.textLen) return a.textLen - b.textLen;
                    return a.area - b.area;
                  });
                  const el = matches[0].el;
                  if (scroll) el.scrollIntoView({block: 'center', inline: 'nearest'});
                  const rect = el.getBoundingClientRect();
                  if (rect.width <= 0 || rect.height <= 0) return null;
                  const x = Math.max(0, Math.min(rect.left, vw));
                  const y = Math.max(0, Math.min(rect.top, vh));
                  return {
                    x,
                    y,
                    width: Math.max(1, Math.min(rect.right, vw) - x),
                    height: Math.max(1, Math.min(rect.bottom, vh) - y),
                  };
                }
                """,
                {"needle": needle, "scroll": scroll},
            )
        except Exception:
            return None
        if not isinstance(box, dict):
            return None
        return _normalize_box(box)

    @property
    def cursor_pos(self) -> tuple[float, float]:
        return self._cursor_pos

    async def viewport_size(self) -> dict[str, int]:
        size = self.page.viewport_size
        if size:
            return {"width": int(size["width"]), "height": int(size["height"])}
        try:
            actual = await self.page.evaluate(
                "() => ({width: window.innerWidth || 0, height: window.innerHeight || 0})"
            )
            width = int(actual.get("width") or 0)
            height = int(actual.get("height") or 0)
            if width > 0 and height > 0:
                return {"width": width, "height": height}
        except Exception:
            pass
        return {"width": self._cfg.viewport_width, "height": self._cfg.viewport_height}

    def _use_native_viewport(self) -> bool:
        if self._cfg.use_native_viewport is not None:
            return bool(self._cfg.use_native_viewport)
        return self._cfg.headless is False

    async def _park_cursor(self) -> None:
        x, y = _parking_position(await self.viewport_size())
        await self._move_cursor(x, y, "default")

    async def _settle_after_page_change(self, *, fast: bool = False) -> None:
        """Land the visible cursor like a viewer, not in a dead corner.

        `fast=True` (cutaway return — the auto-paired `back` after a
        visit_link/inspect_link) skips the README-await and the idle wander.
        We're returning to a page we were on moments ago, so re-awaiting the
        README (up to 2.5s) and wandering (~0.5s) is wasted work — and because
        cues execute serially, that ~3s blocks the NEXT scene's cues (live
        2026-06-01: a 5.4s back delayed the next scroll 2.7s and its
        highlight/point then fired on a mismatched page). The caller's
        `go_back(wait_until="domcontentloaded")` is the readiness guard so a cue
        still can't fire on a half-rendered page; we only drop the long
        README-await + wander, not all readiness."""

        await self._reset_browser_zoom()
        if not fast:
            await self._await_repo_readme_if_present()
        await self._move_to_viewing_posture()
        if not fast:
            await self._visible_wander(duration_ms=random.randint(450, 850))

    async def _await_repo_readme_if_present(self) -> None:
        """On a GitHub repo root, wait briefly for the README to render.

        GitHub renders the README markdown ASYNC — it lands AFTER
        `domcontentloaded` (the state `page.goto` waits for). If we
        snapshot before it appears, `browser_scout._safe_repo_map`
        finds no `#readme` / `article.markdown-body` block, so it
        extracts ZERO README anchors. The planner then has no
        `scroll_to_anchor readme-root` target and the host can only
        roast the visible file tree + About blurb — never the actual
        README body. (Diagnosed 2026-05-26: every scene referenced
        folder names / About text, never README prose.)

        Bounded + optional: only fires on a bare `github.com/{owner}/{repo}`
        root, with a short timeout. Non-repo pages return immediately;
        a slow/absent README falls through to the same graceful
        degradation as before (snapshot whatever is in the DOM).
        """
        url = self.page.url or ""
        if "github.com/" not in url:
            return
        try:
            parts = [p for p in urlparse(url).path.split("/") if p]
        except Exception:
            return
        # Bare repo root only: owner/repo with no /issues, /tree, /blob, etc.
        if len(parts) != 2:
            return
        try:
            await self.page.wait_for_selector(
                "#readme, article.markdown-body",
                timeout=2500,
                state="attached",
            )
        except Exception:
            # README didn't render in time, or repo has none. Proceed —
            # repo_map degrades to file-tree-only, same as prior behavior.
            logger.debug("browser_executor.readme_wait_timed_out", extra={"url": url})

    async def _reset_browser_zoom(self) -> None:
        """Reset any persisted Chrome page zoom from the dedicated profile.

        The operator profile can remember per-site zoom. A zoomed GitHub page
        looks like the browser has drifted right/cropped in OBS, even when the
        Playwright viewport is exactly 1920x1080.
        """

        combo = "Meta+0" if platform.system() == "Darwin" else "Control+0"
        try:
            await self.page.keyboard.press(combo)
            await self.page.wait_for_timeout(40)
        except Exception:
            logger.debug("browser_executor.zoom_reset_failed", exc_info=True)

    async def _move_to_scroll_posture(self) -> bool:
        viewport = await self.viewport_size()
        width = max(1, int(viewport.get("width", self._cfg.viewport_width)))
        height = max(1, int(viewport.get("height", self._cfg.viewport_height)))
        if _point_in_rect(self._cursor_pos, _scroll_posture_rect(width, height)):
            await self.page.evaluate("() => window.__showrunnerOverlay.setCursor('default')")
            return False
        # People usually park the cursor around the content column before
        # wheeling, not in the bottom-left corner or directly on nav chrome.
        x = random.uniform(width * 0.42, width * 0.62)
        y = random.uniform(height * 0.42, height * 0.62)
        await self._move_cursor(x, y, "default")
        await self._idle_wander(steps=1, cursor="default")
        return True

    async def _move_to_viewing_posture(self) -> None:
        viewport = await self.viewport_size()
        width = max(1, int(viewport.get("width", self._cfg.viewport_width)))
        height = max(1, int(viewport.get("height", self._cfg.viewport_height)))
        rect = _scroll_posture_rect(width, height)
        if _point_in_rect(self._cursor_pos, rect):
            await self._idle_wander(steps=1, cursor="default")
            return
        x = random.uniform(width * 0.46, width * 0.66)
        y = random.uniform(height * 0.36, height * 0.58)
        await self._move_cursor(x, y, "default")
        await self._idle_wander(steps=1, cursor="default")

    async def _smooth_scroll(self, amount: int) -> None:
        for delta, delay_ms in _scroll_deltas(
            amount,
            max_step=max(40, abs(int(self._cfg.scroll_step_px))),
            base_delay_ms=max(0, int(self._cfg.scroll_step_delay_ms)),
        ):
            await self.page.mouse.wheel(0, delta)
            if delay_ms > 0:
                await self.page.wait_for_timeout(delay_ms)

    async def _drag_select_box(self, box: dict[str, float]) -> None:
        start_x = box["x"] + min(max(7.0, box["width"] * 0.08), 22.0)
        end_x = box["x"] + max(9.0, box["width"] * 0.92)
        y = box["y"] + box["height"] * 0.58
        await self._move_cursor(start_x, y, "textcursor")
        await self.page.mouse.down()
        await self._move_cursor(end_x, y + random.uniform(-1.5, 1.5), "textcursor")
        await self.page.mouse.up()

    async def _idle_wander(
        self,
        *,
        duration_ms: int | None = None,
        steps: int | None = None,
        cursor: str = "default",
    ) -> None:
        radius = max(0, int(self._cfg.cursor_wander_px))
        if radius <= 0:
            if duration_ms:
                await self.page.wait_for_timeout(max(0, duration_ms))
            return
        if steps is None:
            if duration_ms is not None:
                steps = max(1, min(8, int(duration_ms / 260)))
            else:
                steps = max(0, int(self._cfg.cursor_wander_steps))
        if steps <= 0:
            if duration_ms:
                await self.page.wait_for_timeout(max(0, duration_ms))
            return
        viewport = await self.viewport_size()
        width = max(1, int(viewport.get("width", self._cfg.viewport_width)))
        height = max(1, int(viewport.get("height", self._cfg.viewport_height)))
        start_x, start_y = self._cursor_pos
        sleep_total = max(0, int(duration_ms or 0))
        per_step_sleep = int(sleep_total / max(1, steps)) if sleep_total else 0
        for _ in range(steps):
            x = min(max(8.0, start_x + random.uniform(-radius, radius)), width - 8.0)
            y = min(max(8.0, start_y + random.uniform(-radius, radius)), height - 8.0)
            await self._move_cursor(x, y, cursor)
            if per_step_sleep:
                await self.page.wait_for_timeout(max(20, per_step_sleep))

    async def _visible_wander(self, *, duration_ms: int) -> None:
        duration_ms = max(250, min(int(duration_ms), 8_000))
        viewport = await self.viewport_size()
        width = max(1, int(viewport.get("width", self._cfg.viewport_width)))
        height = max(1, int(viewport.get("height", self._cfg.viewport_height)))
        left, top, right, bottom = _scroll_posture_rect(width, height)
        x, y = self._cursor_pos
        if not _point_in_rect((x, y), (left, top, right, bottom)):
            x = random.uniform(width * 0.36, width * 0.64)
            y = random.uniform(height * 0.30, height * 0.68)
            await self._move_cursor(x, y, "default")
        for nx, ny, delay_ms in wander_targets(x, y, width=width, height=height, duration_ms=duration_ms):
            await self._move_cursor(
                min(max(nx, left), right),
                min(max(ny, top), bottom),
                "default",
            )
            await self.page.wait_for_timeout(delay_ms)

    async def _move_cursor(self, x: float, y: float, cursor: str = "default") -> None:
        async with self._mouse_lock:
            await self._move_cursor_locked(x, y, cursor)

    async def _move_cursor_locked(self, x: float, y: float, cursor: str = "default") -> None:
        """Move the cursor along a humanized Bezier path.

        Why: Playwright's `mouse.move(x, y, steps=N)` linearly interpolates
        between the current position and the target. Linear paths look
        robotic. We sample a quadratic Bezier with a randomized off-axis
        control point, apply cosine ease-in-out (Fitts's Law: accelerate
        from rest, cruise, decelerate near the target), and add tiny per-
        step Gaussian jitter to simulate hand tremor.
        """
        start_x, start_y = self._cursor_pos
        # Faster cue cursor (2026-05-31): fewer Bezier steps so a point/highlight
        # move executes in ~0.1-0.2s instead of 0.2-0.7s. The pipeline runs cues
        # SERIALLY (each move is awaited before the next marker is pulled), so
        # halving per-move time roughly halves the cue_to_browser_lag backlog
        # while keeping EVERY point cue (the read-along feel). Tighter bounds
        # passed here only — the shared `_bezier_path`/`cursor_path` defaults
        # (and their tests) are untouched.
        path = _bezier_path(
            start_x,
            start_y,
            float(x),
            float(y),
            min_steps=_CUE_CURSOR_MIN_STEPS,
            max_steps=_CUE_CURSOR_MAX_STEPS,
            speed_scale=self._cfg.cursor_speed_scale,
        )
        for px, py, sleep_sec in path:
            await self.page.mouse.move(px, py)
            try:
                await self.page.evaluate(
                    """
                    ({x, y, cursor}) => window.__showrunnerOverlay.moveCursor(x, y, cursor)
                    """,
                    {"x": px, "y": py, "cursor": cursor},
                )
            except Exception:
                await self._inject_overlay()
                await self.page.evaluate(
                    """
                    ({x, y, cursor}) => window.__showrunnerOverlay.moveCursor(x, y, cursor)
                    """,
                    {"x": px, "y": py, "cursor": cursor},
                )
            if sleep_sec > 0:
                await asyncio.sleep(sleep_sec)
        self._cursor_pos = (float(x), float(y))

    async def _ensure_overlay(self) -> None:
        try:
            exists = await self.page.evaluate("() => Boolean(window.__showrunnerOverlay)")
        except Exception:
            exists = False
        if not exists:
            await self._inject_overlay()

    async def _inject_overlay(self) -> None:
        await self.page.evaluate(_OVERLAY_SCRIPT, _cursor_data_urls())


def _is_heading_anchor_target(target: str | None) -> bool:
    """True when the cue target is a GitHub README heading-link anchor
    (`#user-content-<slug>` / `css=#user-content-<slug>`). Those resolve to the
    empty `<a class="anchor">` link-icon element, not the heading words."""
    return "user-content-" in (target or "").lower()


def _normalize_box(box: dict) -> dict[str, float]:
    return {
        "x": float(box["x"]),
        "y": float(box["y"]),
        "width": float(box["width"]),
        "height": float(box["height"]),
    }


# Step bounds for CUE cursor moves (point/highlight/click/type). Fewer steps
# than the default path → ~0.1-0.2s per move instead of 0.2-0.7s, which shrinks
# the serial cue-execution backlog at the source while keeping every point cue.
_CUE_CURSOR_MIN_STEPS = 8
_CUE_CURSOR_MAX_STEPS = 16


def _bezier_path(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    min_steps: int = 14,
    max_steps: int = 32,
    speed_scale: float = 1.0,
    rng: random.Random | None = None,
) -> list[tuple[float, float, float]]:
    """Compatibility wrapper for tests and older imports."""

    return [
        (point.x, point.y, point.sleep_sec)
        for point in cursor_path(
            x0,
            y0,
            x1,
            y1,
            min_steps=min_steps,
            max_steps=max_steps,
            speed_scale=speed_scale,
            rng=rng,
        )
    ]


def _cursor_kind_from_css(css_cursor: str, *, fallback: str = "default") -> str:
    cursor = css_cursor.strip().lower()
    if not cursor or cursor == "auto":
        return fallback
    if cursor in {"pointer"}:
        return "handpointing"
    if cursor in {"text", "vertical-text"}:
        return "textcursor"
    if cursor in {"grab", "all-scroll"}:
        return "handopen"
    if cursor == "grabbing":
        return "handgrabbing"
    if cursor in {"not-allowed", "no-drop"}:
        return "notallowed"
    if cursor in {"move"}:
        return "move"
    if cursor in {"ew-resize", "e-resize", "w-resize", "col-resize"}:
        return "resizeleftright"
    if cursor in {"crosshair"}:
        return "cross"
    return fallback


def _text_needle(target: str | None) -> str:
    if not target:
        return ""
    if target.startswith("text="):
        return target[len("text="):].strip()
    if target.startswith("css=") or target.startswith("role="):
        return ""
    return target.strip()


def _parse_scroll_amount(raw: str | None, *, viewport_height: int = 800) -> int:
    """Parse a scroll target. Defaults are tuned for real-world pages —
    a single 'down' should reveal a meaningful new slice of the page with
    visual overlap. `small_down` nudges within the same section; `far_down`
    is for getting past hero/header density.
    """
    standard = max(360, int(viewport_height * 0.72))
    small = max(140, int(viewport_height * 0.28))
    far = max(720, int(viewport_height * 1.45))
    if raw is None or not raw.strip():
        return standard
    lowered = raw.strip().lower()
    if lowered in ("down", "page_down", "next", "scroll_down"):
        return standard
    if lowered in ("up", "page_up", "previous", "scroll_up"):
        return -standard
    if lowered in ("small_down", "little_down", "nudge_down", "peek_down"):
        return small
    if lowered in ("small_up", "little_up", "nudge_up", "peek_up"):
        return -small
    if lowered in ("far_down", "deep", "to_content", "past_hero"):
        return far
    if lowered in ("far_up", "to_top_section"):
        return -far
    if lowered in ("top", "to_top", "page_top", "very_top"):
        # Scroll all the way to the top of the page (the browser clamps at 0).
        # Used by the code-finale bridge to travel UP to the file tree before
        # opening a file — reliable, no fragile file-tree selector (2026-06-03).
        return -100_000
    try:
        return int(lowered)
    except ValueError:
        return standard


def _scroll_deltas(amount: int, *, max_step: int, base_delay_ms: int) -> list[tuple[int, int]]:
    """Compatibility wrapper for tests and older imports."""

    return [(item.delta, item.delay_ms) for item in wheel_deltas(amount, max_step=max_step, base_delay_ms=base_delay_ms)]


def _same_url_for_executor(a: str, b: str) -> bool:
    return a.strip().rstrip("/") == b.strip().rstrip("/")


def _normalize_navigable_url(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if value.startswith(("text=", "css=", "role=", "xpath=")):
        return ""
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https", "file"}:
        return value
    if not parsed.scheme and (
        value.startswith("localhost")
        or value.startswith("127.0.0.1")
        or "." in value.split("/", 1)[0]
    ):
        return "https://" + value
    return ""


def _parking_position(viewport: dict[str, int]) -> tuple[float, float]:
    return (24.0, float(max(24, int(viewport.get("height", 800)) - 24)))


def _scroll_posture_rect(width: int, height: int) -> tuple[float, float, float, float]:
    return (
        float(width) * 0.32,
        float(height) * 0.28,
        float(width) * 0.72,
        float(height) * 0.76,
    )


def _point_in_rect(point: tuple[float, float], rect: tuple[float, float, float, float]) -> bool:
    x, y = point
    left, top, right, bottom = rect
    return left <= x <= right and top <= y <= bottom


def _box_intersects_viewport(box: dict, viewport: dict[str, int]) -> bool:
    x = float(box["x"])
    y = float(box["y"])
    width = float(box["width"])
    height = float(box["height"])
    return (
        x + width > 0
        and y + height > 0
        and x < float(viewport.get("width", 0))
        and y < float(viewport.get("height", 0))
    )


def _parse_wait_ms(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return 500
    try:
        value = int(raw)
    except ValueError:
        return 500
    return max(0, min(value, 10_000))


_CURSOR_ASSETS = {
    "beachball": "beachball.svg",
    "cross": "cross.svg",
    "default": "default.svg",
    "handgrabbing": "handgrabbing.svg",
    "handopen": "handopen.svg",
    "handpointing": "handpointing.svg",
    "move": "move.svg",
    "notallowed": "notallowed.svg",
    "resizeleftright": "resizeleftright.svg",
    "textcursor": "textcursor.svg",
}


@lru_cache(maxsize=1)
def _cursor_data_urls() -> dict[str, str]:
    cursor_dir = Path(__file__).resolve().parent / "assets" / "cursors"
    data_urls: dict[str, str] = {}
    for kind, filename in _CURSOR_ASSETS.items():
        raw = (cursor_dir / filename).read_bytes()
        encoded = base64.b64encode(raw).decode("ascii")
        data_urls[kind] = f"data:image/svg+xml;base64,{encoded}"
    return data_urls


_OVERLAY_SCRIPT = """
(cursorAssets) => {
  if (window.__showrunnerOverlay) {
    window.__showrunnerOverlay.setCursorAssets(cursorAssets);
    return;
  }

  const root = document.createElement('div');
  root.id = '__showrunner_overlay';
  root.style.cssText = [
    'position:fixed',
    'inset:0',
    'z-index:2147483647',
    'pointer-events:none',
    'contain:layout style paint',
  ].join(';');

  const cursor = document.createElement('div');
  cursor.id = '__showrunner_cursor';
  cursor.style.cssText = [
    'position:absolute',
    'left:0',
    'top:0',
    'width:32px',
    'height:32px',
    'opacity:0',
    'transform:translate(64px,64px)',
    'transition:opacity 100ms ease, transform 220ms cubic-bezier(.2,.8,.2,1)',
  ].join(';');

  const cursorImage = document.createElement('img');
  cursorImage.alt = '';
  cursorImage.draggable = false;
  cursorImage.style.cssText = [
    'display:block',
    'width:32px',
    'height:32px',
    'filter:drop-shadow(0 1px 1px rgba(0,0,0,.35))',
    'user-select:none',
  ].join(';');
  cursor.appendChild(cursorImage);

  root.appendChild(cursor);
  document.documentElement.appendChild(root);

  const hotspots = {
    beachball: {x: 16, y: 16},
    cross: {x: 16, y: 16},
    default: {x: 2, y: 2},
    handgrabbing: {x: 11, y: 10},
    handopen: {x: 11, y: 10},
    handpointing: {x: 11, y: 6},
    move: {x: 16, y: 16},
    notallowed: {x: 16, y: 16},
    resizeleftright: {x: 16, y: 16},
    textcursor: {x: 16, y: 16},
  };
  let assets = cursorAssets || {};

  function setCursor(kind) {
    const nextKind = assets[kind] ? kind : 'default';
    const hotspot = hotspots[nextKind] || hotspots.default;
    cursor.dataset.kind = nextKind;
    cursorImage.src = assets[nextKind] || '';
    cursorImage.style.transform = `translate(${-hotspot.x}px, ${-hotspot.y}px)`;
  }

  setCursor('default');

  window.__showrunnerOverlay = {
    setCursorAssets(nextAssets) {
      assets = nextAssets || assets;
      setCursor(cursor.dataset.kind || 'default');
    },
    setCursor(kind) {
      setCursor(kind);
    },
    moveCursor(x, y, kind) {
      if (kind) setCursor(kind);
      cursor.style.opacity = '1';
      cursor.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
    },
    clickPulse() {
      const ring = document.createElement('div');
      ring.style.cssText = [
        'position:absolute',
        'left:9px',
        'top:12px',
        'width:32px',
        'height:32px',
        'border:2px solid rgba(26,115,232,.65)',
        'border-radius:50%',
        'transform:translate(-50%,-50%) scale(1)',
        'animation:__showrunner_click 360ms ease-out forwards',
      ].join(';');
      cursor.appendChild(ring);
      window.setTimeout(() => ring.remove(), 420);
    },
  };

  const style = document.createElement('style');
  style.textContent = '@keyframes __showrunner_click{to{opacity:0;transform:translate(-50%,-50%) scale(2)}}';
  document.head.appendChild(style);
}
"""


async def execute_cues(executor: BrowserExecutor, cues: list[BrowserCue]) -> list[BrowserActionResult]:
    results: list[BrowserActionResult] = []
    for cue in cues:
        if cue.lead_ms > 0:
            await asyncio.sleep(cue.lead_ms / 1000)
        results.append(await executor.execute(cue))
    return results
