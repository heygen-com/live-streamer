"""Compact page scouting for the browser director."""

from __future__ import annotations

from dataclasses import dataclass

from .browser_director import PageSnapshot


@dataclass(frozen=True)
class ScoutLimits:
    max_text_chars: int = 4_000
    max_viewport_text_chars: int = 2_000
    max_viewport_elements: int = 32
    max_buttons: int = 24


async def snapshot_page(page, limits: ScoutLimits = ScoutLimits()) -> PageSnapshot:
    title = await page.title()
    visible_text = await _safe_body_text(page)
    viewport_text = await _safe_viewport_text(page)
    viewport_elements = await _safe_viewport_elements(page, limits.max_viewport_elements)
    buttons = await _safe_button_texts(page, limits.max_buttons)
    return PageSnapshot(
        url=str(page.url),
        title=_clean_text(title),
        visible_text=_truncate(_clean_text(visible_text), limits.max_text_chars),
        viewport_text=_truncate(_clean_text(viewport_text), limits.max_viewport_text_chars),
        viewport_elements=tuple(viewport_elements),
        visible_buttons=tuple(_limit_unique((_clean_text(button) for button in buttons), limits.max_buttons)),
    )


async def _safe_body_text(page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=1_500)
    except Exception:
        return ""


async def _safe_viewport_text(page) -> str:
    try:
        return await page.evaluate(
            """
            () => {
              const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;
              const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
              const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
              const pieces = [];
              while (walker.nextNode()) {
                const el = walker.currentNode;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none') continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                if (rect.bottom < 0 || rect.right < 0 || rect.top > viewportHeight || rect.left > viewportWidth) continue;
                const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                if (!text) continue;
                if (text.length > 220) continue;
                pieces.push(text);
                if (pieces.join(' ').length > 3000) break;
              }
              return pieces.join(' ');
            }
            """
        )
    except Exception:
        return ""


async def _safe_viewport_elements(page, max_elements: int) -> list[dict]:
    try:
        return await page.evaluate(
            """
            (maxElements) => {
              const vw = window.innerWidth || document.documentElement.clientWidth || 0;
              const vh = window.innerHeight || document.documentElement.clientHeight || 0;
              const candidates = Array.from(document.querySelectorAll(
                'a, button, [role], h1, h2, h3, p, li, code, pre, article, main, section'
              ));
              function region(rect) {
                const cx = rect.left + rect.width / 2;
                const cy = rect.top + rect.height / 2;
                const vertical = cy < vh * 0.25 ? 'top' : (cy > vh * 0.75 ? 'bottom' : 'middle');
                const horizontal = cx < vw * 0.33 ? 'left' : (cx > vw * 0.66 ? 'right' : 'center');
                return `${vertical}-${horizontal}`;
              }
              function roleFor(el) {
                const explicit = el.getAttribute('role');
                if (explicit) return explicit;
                const tag = el.tagName.toLowerCase();
                if (tag === 'a') return 'link';
                if (tag === 'button') return 'button';
                if (/^h[1-3]$/.test(tag)) return 'heading';
                if (tag === 'pre' || tag === 'code') return 'code';
                return tag;
              }
              function selectorFor(el, text) {
                const tag = el.tagName.toLowerCase();
                if (el.id) return `css=#${CSS.escape(el.id)}`;
                if (tag === 'a' || tag === 'button') return `text=${text.slice(0, 80)}`;
                return `text=${text.slice(0, 80)}`;
              }
              const out = [];
              const seen = new Set();
              for (const el of candidates) {
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none') continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                if (rect.bottom < 0 || rect.right < 0 || rect.top > vh || rect.left > vw) continue;
                const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                if (!text || text.length > 180) continue;
                const key = `${roleFor(el)}:${text.toLowerCase()}`;
                if (seen.has(key)) continue;
                seen.add(key);
                out.push({
                  role: roleFor(el),
                  text,
                  selector: selectorFor(el, text),
                  region: region(rect),
                });
                if (out.length >= maxElements) break;
              }
              return out;
            }
            """,
            max_elements,
        )
    except Exception:
        return []


async def _safe_button_texts(page, max_buttons: int) -> list[str]:
    try:
        return await page.locator("button, [role='button'], input[type='button'], input[type='submit']").evaluate_all(
            """
            (nodes, maxButtons) => nodes
              .map((node) => {
                if (node instanceof HTMLInputElement) return node.value || node.getAttribute("aria-label") || "";
                return node.innerText || node.textContent || node.getAttribute("aria-label") || "";
              })
              .map((text) => text.replace(/\\s+/g, " ").trim())
              .filter(Boolean)
              .slice(0, maxButtons)
            """,
            max_buttons,
        )
    except Exception:
        return []


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _truncate(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max(0, max_chars - 1)].rstrip() + "..."


def _limit_unique(values, limit: int) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(value)
        if len(items) >= limit:
            break
    return items
