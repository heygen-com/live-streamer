"""Visible browser executor for timed showrunner cues."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from .browser_scout import snapshot_page
from .cues import BrowserCue


logger = logging.getLogger(__name__)

HeadlessMode = bool | Literal["new"]


class BrowserActionError(RuntimeError):
    """Raised when a browser cue cannot be executed."""


@dataclass(frozen=True)
class BrowserExecutorConfig:
    headless: HeadlessMode = True
    viewport_width: int = 1280
    viewport_height: int = 800
    nav_timeout_ms: int = 12_000
    action_timeout_ms: int = 4_000
    slow_mo_ms: int = 0
    start_maximized: bool = False


@dataclass(frozen=True)
class BrowserActionResult:
    op: str
    target: str | None
    ok: bool
    detail: str = ""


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
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            f"--window-size={self._cfg.viewport_width},{self._cfg.viewport_height}",
            "--window-position=0,0",
        ]
        if self._cfg.start_maximized:
            launch_args.append("--start-maximized")
        self._browser = await self._pw.chromium.launch(
            headless=self._cfg.headless,
            slow_mo=self._cfg.slow_mo_ms,
            args=launch_args,
        )
        # Use a single shared context so cookies/storage persist across tabs.
        self._context = await self._browser.new_context(
            viewport={
                "width": self._cfg.viewport_width,
                "height": self._cfg.viewport_height,
            }
        )
        first_page = await self._context.new_page()
        first_page.set_default_timeout(self._cfg.action_timeout_ms)
        self._pages = [first_page]
        self._active_index = 0
        await self._inject_overlay()
        logger.info("browser_executor.started")

    async def aclose(self) -> None:
        if self._browser is not None:
            await self._browser.close()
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
            if cue.op == "wait":
                return await self._wait(cue)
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
        except BrowserActionError:
            raise
        except Exception as e:
            raise BrowserActionError(f"{cue.op} failed: {type(e).__name__}: {e}") from e
        raise BrowserActionError(f"unsupported cue op: {cue.op}")

    async def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        await self.page.screenshot(path=str(path), full_page=True)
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

    async def snapshot(self):
        await self.start()
        return await snapshot_page(self.page)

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
            await self._park_cursor()
            return BrowserActionResult(op=cue.op, target=url, ok=True, detail=f"already_at:{self.page.url}")
        await self.page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._park_cursor()
        return BrowserActionResult(op=cue.op, target=url, ok=True, detail=self.page.url)

    async def _point(self, cue: BrowserCue) -> BrowserActionResult:
        box = await self._target_box(cue.target)
        await self._move_cursor(box["x"] + box["width"] * 0.84, box["y"] + box["height"] * 0.74, "default")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True)

    async def _highlight(self, cue: BrowserCue) -> BrowserActionResult:
        locator = self._locator(cue.target)
        box = await self._locator_box(locator, cue.target, scroll=False)
        await self._move_cursor(box["x"] + box["width"] * 0.84, box["y"] + box["height"] * 0.74, "default")
        await self.page.evaluate(
            """
            ({x, y, width, height}) => window.__showrunnerOverlay.highlight({x, y, width, height})
            """,
            box,
        )
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True)

    async def _click(self, cue: BrowserCue) -> BrowserActionResult:
        locator = self._locator(cue.target)
        box = await self._locator_box(locator, cue.target)
        await self._move_cursor(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, "handpointing")
        await self.page.evaluate("() => window.__showrunnerOverlay.clickPulse()")
        await locator.click()
        await self._inject_overlay()
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True)

    async def _scroll(self, cue: BrowserCue) -> BrowserActionResult:
        viewport = self.page.viewport_size or {"height": self._cfg.viewport_height}
        amount = _parse_scroll_amount(cue.value or cue.target, viewport_height=int(viewport.get("height", 800)))
        await self.page.evaluate("() => window.__showrunnerOverlay.setCursor('handopen')")
        # Multi-step wheel events spaced with brief pauses so the page scrolls
        # smoothly instead of teleporting. A single mouse.wheel jump looks
        # mechanical and modern browsers also clamp it on some sites.
        remaining = amount
        step = 220 if amount >= 0 else -220
        guard = 0
        while remaining != 0 and guard < 40:
            this_step = step if abs(remaining) > abs(step) else remaining
            await self.page.mouse.wheel(0, this_step)
            await self.page.wait_for_timeout(40)
            remaining -= this_step
            guard += 1
        await self.page.wait_for_timeout(120)
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=str(amount))

    async def _type(self, cue: BrowserCue) -> BrowserActionResult:
        if cue.value is None:
            raise BrowserActionError("type cue requires value")
        locator = self._locator(cue.target)
        box = await self._locator_box(locator, cue.target)
        await self._move_cursor(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, "textcursor")
        await locator.click()
        await self.page.keyboard.type(cue.value, delay=18)
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=cue.value)

    async def _wait(self, cue: BrowserCue) -> BrowserActionResult:
        duration_ms = _parse_wait_ms(cue.value or cue.target)
        await self.page.evaluate("() => window.__showrunnerOverlay.setCursor('beachball')")
        await self.page.wait_for_timeout(duration_ms)
        await self.page.evaluate("() => window.__showrunnerOverlay.setCursor('default')")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=str(duration_ms))

    async def _back(self, cue: BrowserCue) -> BrowserActionResult:
        response = await self.page.go_back(wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._park_cursor()
        if response is None:
            return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="no_history")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=self.page.url)

    async def _forward(self, cue: BrowserCue) -> BrowserActionResult:
        response = await self.page.go_forward(wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._park_cursor()
        if response is None:
            return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="no_history")
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail=self.page.url)

    async def _new_tab(self, cue: BrowserCue) -> BrowserActionResult:
        if self._context is None:
            raise BrowserActionError("browser context not available")
        new_page = await self._context.new_page()
        new_page.set_default_timeout(self._cfg.action_timeout_ms)
        self._pages.append(new_page)
        self._active_index = len(self._pages) - 1
        self._cursor_pos = _parking_position(await self.viewport_size())
        url = cue.value or cue.target
        if url:
            await new_page.goto(url, wait_until="domcontentloaded", timeout=self._cfg.nav_timeout_ms)
        await self._inject_overlay()
        await self._park_cursor()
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
        await self._inject_overlay()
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
        await self._inject_overlay()
        await self._park_cursor()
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
        for i, page in enumerate(self._pages):
            try:
                url = (page.url or "").lower()
            except Exception:  # noqa: BLE001 - page may be navigating
                continue
            if lowered in url:
                return i
        return None

    def _locator(self, target: str | None):
        if not target:
            raise BrowserActionError("cue target is required")
        page = self.page
        if target.startswith("css="):
            return page.locator(target[len("css="):]).first
        if target.startswith("text="):
            return page.get_by_text(target[len("text="):], exact=False).first
        if target.startswith("role="):
            role_and_name = target[len("role="):]
            role, _, name = role_and_name.partition(":")
            return page.get_by_role(role.strip(), name=name.strip() or None).first
        return page.get_by_text(target, exact=False).first

    async def _target_box(self, target: str | None) -> dict[str, float]:
        locator = self._locator(target)
        return await self._locator_box(locator, target)

    async def _locator_box(self, locator, target: str | None, *, scroll: bool = True) -> dict[str, float]:
        if scroll:
            await locator.scroll_into_view_if_needed()
        box = await locator.bounding_box()
        if box is None:
            raise BrowserActionError(f"target has no visible box: {target}")
        if not scroll:
            viewport = await self.viewport_size()
            if not _box_intersects_viewport(box, viewport):
                raise BrowserActionError(f"target is not visible in current viewport: {target}")
        return {
            "x": float(box["x"]),
            "y": float(box["y"]),
            "width": float(box["width"]),
            "height": float(box["height"]),
        }

    @property
    def cursor_pos(self) -> tuple[float, float]:
        return self._cursor_pos

    async def viewport_size(self) -> dict[str, int]:
        size = self.page.viewport_size
        if size:
            return {"width": int(size["width"]), "height": int(size["height"])}
        return {"width": self._cfg.viewport_width, "height": self._cfg.viewport_height}

    async def _park_cursor(self) -> None:
        x, y = _parking_position(await self.viewport_size())
        await self._move_cursor(x, y, "default")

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
        path = _bezier_path(start_x, start_y, float(x), float(y))
        for px, py, sleep_sec in path:
            await self.page.mouse.move(px, py)
            await self.page.evaluate(
                """
                ({x, y, cursor}) => window.__showrunnerOverlay.moveCursor(x, y, cursor)
                """,
                {"x": px, "y": py, "cursor": cursor},
            )
            if sleep_sec > 0:
                await asyncio.sleep(sleep_sec)
        self._cursor_pos = (float(x), float(y))

    async def _inject_overlay(self) -> None:
        await self.page.evaluate(_OVERLAY_SCRIPT, _cursor_data_urls())


def _bezier_path(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    min_steps: int = 14,
    max_steps: int = 32,
    rng: random.Random | None = None,
) -> list[tuple[float, float, float]]:
    """Quadratic Bezier path from (x0,y0) to (x1,y1) with cosine ease-in-out
    and per-step Gaussian jitter. Returns (x, y, sleep_after_sec) tuples.

    Step count scales with distance so short hops stay snappy and long
    sweeps stay smooth. The control point sits perpendicular to the line
    at the midpoint, with a randomized side and a distance-scaled offset.
    """
    r = rng or random
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 4.0:
        # Tiny moves don't need a curve.
        return [(x1, y1, 0.012)]
    steps = max(min_steps, min(max_steps, int(min_steps + dist / 48.0)))
    # Perpendicular unit vector, randomized side.
    perp_x = -dy / dist
    perp_y = dx / dist
    side = r.choice((-1.0, 1.0))
    offset = max(18.0, min(140.0, dist * 0.18)) * side
    mx = (x0 + x1) / 2.0 + perp_x * offset
    my = (y0 + y1) / 2.0 + perp_y * offset

    points: list[tuple[float, float, float]] = []
    for i in range(steps):
        t_raw = i / (steps - 1) if steps > 1 else 1.0
        # Cosine ease-in-out: slow at the endpoints, fast in the middle.
        t = 0.5 - 0.5 * math.cos(math.pi * t_raw)
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * mx + t ** 2 * x1
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * my + t ** 2 * y1
        bx += r.gauss(0.0, 0.55)
        by += r.gauss(0.0, 0.55)
        # Faster between sleeps in the middle of the move (cruise),
        # slower at the endpoints (precision).
        cruise = math.sin(math.pi * t_raw)
        sleep_sec = 0.005 + 0.018 * (1 - cruise) + r.uniform(0.0, 0.004)
        points.append((bx, by, sleep_sec))
    # Ensure final point exactly hits the target.
    points[-1] = (float(x1), float(y1), 0.008)
    return points


def _parse_scroll_amount(raw: str | None, *, viewport_height: int = 800) -> int:
    """Parse a scroll target. Defaults are tuned for real-world pages —
    a single 'down' should reveal the next major section, not nudge by a
    paragraph. 'far_down' / 'far_up' jump roughly two viewport heights
    for getting past hero sections to the actual content (e.g. README
    install snippets).
    """
    # 85% viewport = standard page-down with overlap so the eye can track.
    one_page = max(420, int(viewport_height * 0.85))
    if raw is None or not raw.strip():
        return one_page
    lowered = raw.strip().lower()
    if lowered in ("down", "page_down", "next", "scroll_down"):
        return one_page
    if lowered in ("up", "page_up", "previous", "scroll_up"):
        return -one_page
    if lowered in ("far_down", "deep", "to_content", "past_hero"):
        return one_page * 2
    if lowered in ("far_up", "to_top_section"):
        return -one_page * 2
    try:
        return int(lowered)
    except ValueError:
        return one_page


def _parking_position(viewport: dict[str, int]) -> tuple[float, float]:
    return (24.0, float(max(24, int(viewport.get("height", 800)) - 24)))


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

  const focus = document.createElement('div');
  focus.id = '__showrunner_focus';
  focus.style.cssText = [
    'position:absolute',
    'left:0',
    'top:0',
    'width:1px',
    'height:1px',
    'border:3px solid #1a73e8',
    'background:rgba(26,115,232,0.10)',
    'box-shadow:0 0 0 9999px rgba(255,255,255,0.02)',
    'opacity:0',
    'transition:opacity 130ms ease, transform 180ms ease, width 180ms ease, height 180ms ease',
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

  root.appendChild(focus);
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
    highlight(box) {
      focus.style.opacity = '1';
      focus.style.width = `${Math.max(8, Math.round(box.width))}px`;
      focus.style.height = `${Math.max(8, Math.round(box.height))}px`;
      focus.style.transform = `translate(${Math.round(box.x)}px, ${Math.round(box.y)}px)`;
      window.clearTimeout(window.__showrunnerHighlightTimer);
      window.__showrunnerHighlightTimer = window.setTimeout(() => {
        focus.style.opacity = '0';
      }, 1800);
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
