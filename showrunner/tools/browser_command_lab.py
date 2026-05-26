"""Manual browser-command lab for the headed Chrome executor.

Starts a tiny local control UI and a real BrowserExecutor. The UI lets the
operator fire every cue type, tune cursor/scroll settings, and watch the
headed Chrome window react.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from showrunner.browser_executor import BrowserActionError, BrowserExecutor, BrowserExecutorConfig
from showrunner.cues import BrowserCue, parse_payload


class BrowserLab:
    def __init__(self, *, config: BrowserExecutorConfig, screenshot_dir: Path):
        self._config = config
        self._screenshot_dir = screenshot_dir
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="browser-lab-loop", daemon=True)
        self._executor: BrowserExecutor | None = None
        self._action_lock: asyncio.Lock | None = None
        self._log: list[dict[str, Any]] = []

    def start(self) -> None:
        self._thread.start()
        if not self._ready.wait(timeout=15):
            raise RuntimeError("browser lab event loop did not start")
        self.call(self._ensure_started())

    def close(self) -> None:
        try:
            self.call(self._close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)

    def call(self, coro):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    async def _ensure_started(self) -> None:
        if self._executor is not None:
            return
        self._executor = BrowserExecutor(self._config)
        self._action_lock = asyncio.Lock()
        await self._executor.start()

    async def _close(self) -> None:
        if self._executor is not None:
            await self._executor.aclose()
            self._executor = None

    async def restart(self, *, url: str | None = None) -> dict[str, Any]:
        await self._close()
        await self._ensure_started()
        if url:
            await self.execute(BrowserCue(op="navigate", target=url))
        record = {
            "at": time.strftime("%H:%M:%S"),
            "cue": {"op": "restart_browser", "url": url or ""},
            "ok": True,
            "detail": "headed browser relaunched",
            "state": await self.state(include_log=False),
        }
        self._log.append(record)
        self._log = self._log[-80:]
        return record

    async def focus_browser(self) -> dict[str, Any]:
        detail = "focus is only implemented for macOS Google Chrome"
        ok = False
        if platform.system() == "Darwin":
            try:
                subprocess.run(
                    ["osascript", "-e", 'tell application "Google Chrome" to activate'],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                ok = True
                detail = "Google Chrome activated"
            except Exception as e:  # noqa: BLE001 - lab should report focus failures
                detail = f"{type(e).__name__}: {e}"
        record = {
            "at": time.strftime("%H:%M:%S"),
            "cue": {"op": "focus_browser"},
            "ok": ok,
            "detail": detail,
            "state": await self.state(include_log=False),
        }
        self._log.append(record)
        self._log = self._log[-80:]
        return record

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    async def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_started()
        current = self._executor._cfg  # noqa: SLF001 - this is a manual lab
        changes: dict[str, Any] = {}
        for key in (
            "cursor_speed_scale",
            "scroll_step_px",
            "scroll_step_delay_ms",
            "scroll_settle_ms",
            "cursor_wander_px",
            "cursor_wander_steps",
        ):
            if key not in patch:
                continue
            value = patch[key]
            if key == "cursor_speed_scale":
                changes[key] = max(0.25, min(float(value), 4.0))
            else:
                changes[key] = max(0, int(value))
        if changes:
            self._executor._cfg = replace(current, **changes)  # noqa: SLF001
        return await self.state()

    async def execute(self, cue: BrowserCue) -> dict[str, Any]:
        await self._ensure_started()
        assert self._executor is not None
        assert self._action_lock is not None
        async with self._action_lock:
            return await self._execute_locked(cue)

    async def _execute_locked(self, cue: BrowserCue) -> dict[str, Any]:
        assert self._executor is not None
        started = time.perf_counter()
        record: dict[str, Any] = {
            "at": time.strftime("%H:%M:%S"),
            "cue": cue.to_payload(),
            "ok": False,
        }
        try:
            result = await self._executor.execute(cue)
            record.update({
                "ok": bool(result.ok),
                "detail": result.detail,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            })
        except Exception as e:  # noqa: BLE001 - lab should report failures in UI
            record.update({
                "ok": False,
                "error": f"{type(e).__name__}: {e}",
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            })
        record["state"] = await self.state(include_log=False)
        self._log.append(record)
        self._log = self._log[-80:]
        return record

    async def screenshot(self) -> dict[str, Any]:
        await self._ensure_started()
        assert self._executor is not None
        assert self._action_lock is not None
        async with self._action_lock:
            path = self._screenshot_dir / f"browser_lab_{int(time.time() * 1000)}.png"
            await self._executor.screenshot(path)
        record = {
            "at": time.strftime("%H:%M:%S"),
            "cue": {"op": "screenshot"},
            "ok": True,
            "path": str(path),
        }
        self._log.append(record)
        self._log = self._log[-80:]
        return record

    async def state(self, *, include_log: bool = True) -> dict[str, Any]:
        await self._ensure_started()
        assert self._executor is not None
        try:
            page = self._executor.page
            viewport = await self._executor.viewport_size()
            snapshot = await self._executor.snapshot()
            runtime = await page.evaluate(
                """
                () => {
                  const cursor = document.getElementById('__showrunner_cursor');
                  const cursorRect = cursor ? cursor.getBoundingClientRect() : null;
                  const cursorStyle = cursor ? window.getComputedStyle(cursor) : null;
                  const selection = String(window.getSelection ? window.getSelection() : '');
                  return {
                    url: location.href,
                    title: document.title,
                    scrollX: Math.round(window.scrollX || 0),
                    scrollY: Math.round(window.scrollY || 0),
                    innerWidth: window.innerWidth,
                    innerHeight: window.innerHeight,
                    cursor: cursor ? {
                      exists: true,
                      kind: cursor.dataset.kind || 'default',
                      opacity: Number(cursorStyle.opacity || 0),
                      x: Math.round(cursorRect.left),
                      y: Math.round(cursorRect.top),
                    } : {exists: false},
                    selection,
                  };
                }
                """
            )
            state = {
                "ok": True,
                "runtime": runtime,
                "viewport": viewport,
                "active_tab_index": self._executor.active_tab_index,
                "tabs": [{"index": i, "url": p.url} for i, p in enumerate(self._executor.pages)],
                "config": asdict(self._executor._cfg),  # noqa: SLF001
                "snapshot": {
                    "url": snapshot.url,
                    "title": snapshot.title,
                    "viewport_text": snapshot.viewport_text,
                    "scroll_state": snapshot.scroll_state,
                    "visible_buttons": list(snapshot.visible_buttons),
                    "viewport_elements": list(snapshot.viewport_elements),
                },
            }
        except Exception as e:  # noqa: BLE001
            state = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if include_log:
            state["log"] = list(reversed(self._log))
        return state


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--initial-url", default="https://github.com/microsoft/playwright")
    parser.add_argument("--headless", action="store_true", help="Use headless Chromium. Default is headed Chrome.")
    parser.add_argument("--browser-channel", default="auto")
    parser.add_argument("--viewport-width", type=int, default=1280)
    parser.add_argument("--viewport-height", type=int, default=720)
    parser.add_argument("--native-viewport", action="store_true", help="Use native viewport when headed.")
    parser.add_argument(
        "--user-data-dir",
        default=os.environ.get("SHOWRUNNER_BROWSER_USER_DATA_DIR"),
        help="Optional dedicated Chrome profile directory. Use this for manual Google sign-in that persists across lab/autonomous runs.",
    )
    parser.add_argument("--screenshot-dir", default="/tmp/showrunner_browser_lab")
    return parser


def _resolve_browser_channel(value: str, *, headless: bool) -> str | None:
    normalized = value.strip().lower()
    if normalized in {"", "none", "bundled", "chromium"}:
        return None
    if normalized == "auto":
        return None if headless else "chrome"
    return value.strip()


def _make_handler(lab: BrowserLab):
    class Handler(BaseHTTPRequestHandler):
        server_version = "BrowserCommandLab/0.1"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/":
                self._send_html(_HTML)
                return
            if parsed.path == "/fixture":
                self._send_html(_FIXTURE_HTML)
                return
            if parsed.path == "/api/state":
                self._send_json(lab.call(lab.state()))
                return
            if parsed.path == "/api/screenshot":
                self._send_json(lab.call(lab.screenshot()))
                return
            self._send_json({"ok": False, "error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                body = self._read_json()
                if parsed.path == "/api/action":
                    cue = parse_payload(json.dumps(body))
                    self._send_json(lab.call(lab.execute(cue)))
                    return
                if parsed.path == "/api/config":
                    self._send_json(lab.call(lab.update_config(body)))
                    return
                if parsed.path == "/api/navigate":
                    cue = BrowserCue(op="navigate", target=str(body.get("url") or "about:blank"))
                    self._send_json(lab.call(lab.execute(cue)))
                    return
                if parsed.path == "/api/restart":
                    self._send_json(lab.call(lab.restart(url=str(body.get("url") or "") or None)))
                    return
                if parsed.path == "/api/focus":
                    self._send_json(lab.call(lab.focus_browser()))
                    return
            except Exception as e:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": False, "error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write("[browser-lab] " + fmt % args + "\n")

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            data = json.loads(raw or "{}")
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _send_html(self, html: str) -> None:
            encoded = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _send_json(self, data: Any, *, status: HTTPStatus = HTTPStatus.OK) -> None:
            encoded = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return Handler


_HTML = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Browser Command Lab</title>
  <style>
    :root { color-scheme: light; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    body { margin: 0; background: #f6f8fa; color: #1f2328; }
    main { display: grid; grid-template-columns: 420px 1fr; gap: 0; min-height: 100vh; }
    aside { background: #fff; border-right: 1px solid #d0d7de; padding: 14px; overflow: auto; }
    section { padding: 14px; overflow: auto; }
    h1 { font-size: 16px; margin: 0 0 12px; }
    h2 { font-size: 13px; margin: 18px 0 8px; color: #57606a; text-transform: uppercase; letter-spacing: .02em; }
    label { display: block; font-size: 12px; color: #57606a; margin: 10px 0 4px; }
    input, select, textarea { box-sizing: border-box; width: 100%; border: 1px solid #d0d7de; border-radius: 6px; padding: 7px 8px; font: inherit; background: #fff; }
    textarea { min-height: 76px; resize: vertical; }
    button { border: 1px solid #d0d7de; background: #fff; color: #24292f; border-radius: 6px; padding: 7px 9px; font: inherit; cursor: pointer; }
    button:hover { background: #f3f4f6; }
    button.primary { background: #0969da; color: white; border-color: #0969da; }
    .grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .grid3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
    .row { display: flex; gap: 8px; align-items: center; }
    .row > * { flex: 1; }
    .status { background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 12px; margin-bottom: 12px; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
    .log { display: grid; gap: 8px; }
    .entry { background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 10px; }
    .ok { color: #1a7f37; font-weight: 700; }
    .bad { color: #cf222e; font-weight: 700; }
    .pill { display: inline-block; border: 1px solid #d0d7de; border-radius: 999px; padding: 2px 7px; margin: 2px; font-size: 12px; background: #fff; }
  </style>
</head>
<body>
<main>
  <aside>
    <h1>Browser Command Lab</h1>
    <label>URL</label>
    <div class="row">
      <input id="url" value="https://github.com/microsoft/playwright" />
      <button class="primary" onclick="navigate()">Go</button>
    </div>
    <div class="grid" style="margin-top:8px">
      <button onclick="restartBrowser()">Relaunch Headed Chrome</button>
      <button onclick="focusBrowser()">Bring Chrome To Front</button>
    </div>
    <button style="margin-top:8px;width:100%" onclick="goFixture()">Open Lab Fixture Page</button>

    <label>Target</label>
    <input id="target" placeholder="text=README.md or visible text" />
    <label>Visible Target Suggestions</label>
    <select id="suggestions" onchange="useSuggestion()"></select>
    <label>Value</label>
    <input id="value" placeholder="scroll direction, typed text, tab index, URL" />

    <h2>Actions</h2>
    <div class="grid3">
      <button onclick="act('point')">Point</button>
      <button onclick="act('highlight')">Highlight</button>
      <button onclick="act('click')">Click</button>
      <button onclick="act('type')">Type</button>
      <button onclick="act('wait', null, valueOr('500'))">Wait</button>
      <button onclick="act('wander', null, valueOr('1200'))">Wander</button>
      <button onclick="shot()">Screenshot</button>
    </div>
    <h2>Scroll</h2>
    <div class="grid3">
      <button onclick="act('scroll', null, 'small_up')">Little Up</button>
      <button onclick="act('scroll', null, 'small_down')">Little Down</button>
      <button onclick="act('scroll', null, 'up')">Page Up</button>
      <button onclick="act('scroll', null, 'down')">Page Down</button>
      <button onclick="act('scroll', null, 'far_down')">Far Down</button>
      <button onclick="act('scroll', null, '-350')">-350</button>
      <button onclick="act('scroll', null, '350')">350</button>
      <button onclick="act('scroll', null, 'far_up')">Far Up</button>
    </div>
    <h2>Keyboard</h2>
    <div class="grid3">
      <button onclick="act('press', null, 'Enter')">Enter</button>
      <button onclick="act('press', null, 'Backspace')">Backspace</button>
      <button onclick="act('press', null, 'Delete')">Delete</button>
      <button onclick="act('hotkey', null, navigator.platform.includes('Mac') ? 'Meta+L' : 'Control+L')">Focus URL Field</button>
      <button onclick="act('navigate_address_bar', urlValue())">URL Shortcut / Go</button>
      <button onclick="act('google_search', null, valueOr($('target').value.trim() || 'Browser Use agent'))">Google Search</button>
    </div>
    <h2>Navigation And Tabs</h2>
    <div class="grid3">
      <button onclick="act('back')">Back</button>
      <button onclick="act('forward')">Forward</button>
      <button onclick="act('new_tab')">New Blank Tab</button>
      <button onclick="act('new_tab', null, urlValue())">New Tab URL</button>
      <button onclick="act('switch_tab', valueOr('0'))">Switch Tab</button>
      <button onclick="act('close_tab')">Close Tab</button>
    </div>

    <h2>Motion Config</h2>
    <label>Cursor speed scale</label>
    <input id="cursor_speed_scale" type="number" step="0.05" min="0.25" max="4" value="1" />
    <label>Scroll step px</label>
    <input id="scroll_step_px" type="number" step="5" min="30" value="95" />
    <label>Scroll step delay ms</label>
    <input id="scroll_step_delay_ms" type="number" step="1" min="0" value="18" />
    <label>Scroll settle ms</label>
    <input id="scroll_settle_ms" type="number" step="10" min="0" value="160" />
    <label>Cursor wander px</label>
    <input id="cursor_wander_px" type="number" step="1" min="0" max="36" value="10" />
    <label>Cursor wander steps</label>
    <input id="cursor_wander_steps" type="number" step="1" min="0" max="10" value="3" />
    <button onclick="saveConfig()">Apply Motion Config</button>
  </aside>
  <section>
    <div class="status">
      <div id="summary" class="mono">loading...</div>
    </div>
    <h2>Viewport Elements</h2>
    <div id="elements"></div>
    <h2>Recent Action Log</h2>
    <div id="log" class="log"></div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
function targetOrUrl() { return $('target').value.trim() || $('url').value.trim(); }
function targetOrValue() { return $('target').value.trim() || $('value').value.trim(); }
function urlValue() { return $('url').value.trim(); }
function valueOr(fallback) { return $('value').value.trim() || fallback || ''; }
function bodyFor(op, target, value) {
  const body = {op};
  if (target !== undefined && target !== null && String(target).trim()) body.target = String(target).trim();
  if (value !== undefined && value !== null && String(value).trim()) body.value = String(value).trim();
  return body;
}
async function request(path, body) {
  const res = await fetch(path, {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body || {})});
  const json = await res.json();
  await refresh();
  return json;
}
async function navigate() { await request('/api/navigate', {url: $('url').value.trim()}); }
async function restartBrowser() {
  const url = $('url').value.trim() || location.origin + '/fixture';
  await request('/api/restart', {url});
}
async function focusBrowser() { await request('/api/focus', {}); }
async function goFixture() {
  $('url').value = location.origin + '/fixture';
  await navigate();
}
async function act(op, target, value) {
  if (target === undefined) target = $('target').value.trim();
  if (value === undefined && op === 'type') value = $('value').value.trim();
  await request('/api/action', bodyFor(op, target, value));
}
async function shot() {
  const res = await fetch('/api/screenshot');
  await res.json();
  await refresh();
}
async function saveConfig() {
  await request('/api/config', {
    cursor_speed_scale: Number($('cursor_speed_scale').value),
    scroll_step_px: Number($('scroll_step_px').value),
    scroll_step_delay_ms: Number($('scroll_step_delay_ms').value),
    scroll_settle_ms: Number($('scroll_settle_ms').value),
    cursor_wander_px: Number($('cursor_wander_px').value),
    cursor_wander_steps: Number($('cursor_wander_steps').value),
  });
}
function useSuggestion() {
  const value = $('suggestions').value;
  if (value) $('target').value = value;
}
function setTarget(value) { $('target').value = value; }
async function refresh() {
  const res = await fetch('/api/state');
  const state = await res.json();
  render(state);
}
function render(state) {
  if (!state.ok) {
    $('summary').textContent = state.error || 'state failed';
    return;
  }
  const r = state.runtime || {};
  const tabs = state.tabs || [];
  const scrollState = state.snapshot?.scroll_state || {};
  $('summary').textContent =
    `url: ${r.url}\n` +
    `title: ${r.title}\n` +
    `scroll: ${r.scrollX}, ${r.scrollY}   viewport: ${r.innerWidth}x${r.innerHeight}\n` +
    `page depth: ${scrollState.vertical_percent ?? '?'}%   above: ${scrollState.pages_above ?? '?'} pages   below: ${scrollState.pages_below ?? '?'} pages\n` +
    `cursor: ${r.cursor?.kind || 'none'} @ ${r.cursor?.x ?? '?'} ${r.cursor?.y ?? '?'} opacity=${r.cursor?.opacity ?? '?'}\n` +
    `selection: ${r.selection || '(none)'}\n` +
    `active tab: ${state.active_tab_index}   tabs: ${tabs.map(t => `${t.index}:${t.url}`).join(' | ')}\n` +
    `tab switching: click a tab pill below, or type an index in Value then press Switch Tab`;

  const cfg = state.config || {};
  for (const key of ['cursor_speed_scale', 'scroll_step_px', 'scroll_step_delay_ms', 'scroll_settle_ms', 'cursor_wander_px', 'cursor_wander_steps']) {
    const el = $(key);
    if (el && cfg[key] !== undefined && document.activeElement !== el) el.value = cfg[key];
  }

  const options = ['<option value="">Select visible target...</option>'];
  const elements = dedupeElements(state.snapshot?.viewport_elements || []);
  for (const el of elements) {
    const value = el.index ? `element:${el.index}` : (el.selector || (el.text ? `text=${el.text}` : ''));
    if (!value) continue;
    const affordances = (el.affordances || []).join('/');
    options.push(`<option value="${escapeHtml(value)}">#${escapeHtml(el.index || '')} ${escapeHtml(el.region || '')} ${escapeHtml(el.role || '')}${affordances ? ' [' + escapeHtml(affordances) + ']' : ''}: ${escapeHtml((el.text || '').slice(0, 90))}</option>`);
  }
  $('suggestions').innerHTML = options.join('');
  const tabPills = tabs.map(t => `<button class="pill" onclick="switchTab('${escapeAttr(String(t.index))}')">${t.index === state.active_tab_index ? '● ' : ''}tab ${t.index}: ${escapeHtml((t.url || '').slice(0, 62))}</button>`).join('');
  $('elements').innerHTML = `<div style="margin-bottom:10px">${tabPills}</div>` + elements.map(el => {
    const value = el.index ? `element:${el.index}` : (el.selector || (el.text ? `text=${el.text}` : ''));
    const affordances = (el.affordances || []).join('/');
    return `<button class="pill" onclick="setTarget('${escapeAttr(value)}')">#${escapeHtml(el.index || '')} ${escapeHtml(el.region || '')} ${escapeHtml(el.role || '')}${affordances ? ' [' + escapeHtml(affordances) + ']' : ''}: ${escapeHtml((el.text || '').slice(0, 70))}</button>`;
  }).join('');

  $('log').innerHTML = (state.log || []).map(entry => {
    const status = entry.ok ? '<span class="ok">OK</span>' : '<span class="bad">FAIL</span>';
    return `<div class="entry mono">${status} ${escapeHtml(entry.at || '')} ${escapeHtml(JSON.stringify(entry.cue || {}))}\n${escapeHtml(entry.detail || entry.error || entry.path || '')}\n${entry.duration_ms ? escapeHtml(String(entry.duration_ms)) + 'ms' : ''}</div>`;
  }).join('');
}
async function switchTab(index) {
  $('value').value = String(index);
  await act('switch_tab', null, String(index));
}
function dedupeElements(elements) {
  const byKey = new Map();
  const score = (el) => {
    const aff = el.affordances || [];
    return (aff.includes('type') ? 100 : 0) + (aff.includes('click') ? 80 : 0) + (aff.includes('navigate') ? 15 : 0) + (el.role === 'heading' ? 50 : 0);
  };
  for (const el of elements) {
    const key = String(el.text || '').trim().toLowerCase();
    if (!key) continue;
    const existing = byKey.get(key);
    if (!existing || score(el) > score(existing)) byKey.set(key, el);
  }
  return Array.from(byKey.values());
}
function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[c]));
}
function escapeAttr(s) {
  return escapeHtml(s).replace(/\\/g, '\\\\');
}
refresh();
setInterval(refresh, 1200);
</script>
</body>
</html>
"""


_FIXTURE_HTML = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Browser Lab Fixture</title>
  <style>
    body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: #24292f; background: #fff; }
    header { position: sticky; top: 0; z-index: 2; background: #fff; border-bottom: 1px solid #d0d7de; padding: 16px 28px; }
    main { max-width: 980px; margin: 0 auto; padding: 28px; }
    h1 { margin: 0 0 8px; font-size: 32px; }
    h2 { margin-top: 42px; font-size: 24px; }
    p { font-size: 18px; line-height: 1.55; }
    button, input, a.action { font: inherit; border-radius: 6px; padding: 10px 12px; }
    button { border: 1px solid #0969da; background: #0969da; color: #fff; cursor: pointer; }
    input { border: 1px solid #d0d7de; min-width: 320px; }
    a { color: #0969da; cursor: pointer; }
    .panel { border: 1px solid #d0d7de; border-radius: 8px; padding: 18px; margin: 18px 0; background: #f6f8fa; }
    .spacer { height: 760px; border-left: 3px solid #d0d7de; margin-left: 12px; }
    #lab-status { font-weight: 700; color: #1a7f37; }
  </style>
</head>
<body>
  <header>
    <strong>Browser Lab Fixture</strong>
    <a href="#deep-section" style="margin-left:18px">Jump to deep section</a>
  </header>
  <main>
    <h1 id="headline">Browser command fixture</h1>
    <p id="lab-highlight">This exact sentence is here for native text selection and overlay highlight testing.</p>
    <div class="panel">
      <button id="lab-button" onclick="document.getElementById('lab-status').textContent='Button clicked at '+new Date().toLocaleTimeString()">Click target button</button>
      <span id="lab-status">Not clicked yet</span>
    </div>
    <div class="panel">
      <label for="lab-input">Typing target input</label><br />
      <input id="lab-input" placeholder="Type into this fixture input" />
    </div>
    <p>
      <a id="lab-link" class="action" href="#deep-section">Fixture anchor link</a>
    </p>
    <div class="spacer"></div>
    <h2 id="deep-section">Deep section for scroll and anchor tests</h2>
    <p id="lab-deep">Deep section receipt: if you can see this text, scroll and anchor navigation worked.</p>
  </main>
</body>
</html>
"""


def _open_browser(url: str) -> None:
    if os.environ.get("SHOWRUNNER_LAB_NO_OPEN"):
        return
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        return


def main() -> int:
    args = _parser().parse_args()
    headless = bool(args.headless)
    config = BrowserExecutorConfig(
        headless=headless,
        browser_channel=_resolve_browser_channel(args.browser_channel, headless=headless),
        viewport_width=args.viewport_width,
        viewport_height=args.viewport_height,
        use_native_viewport=True if args.native_viewport and not headless else False,
        nav_timeout_ms=0,
        action_timeout_ms=0,
        user_data_dir=args.user_data_dir,
        cursor_speed_scale=1.0,
        scroll_step_px=95,
        scroll_step_delay_ms=18,
        scroll_settle_ms=160,
        cursor_wander_px=10,
        cursor_wander_steps=3,
        start_maximized=not headless,
    )
    lab = BrowserLab(config=config, screenshot_dir=Path(args.screenshot_dir))
    lab.start()
    if args.initial_url:
        lab.call(lab.execute(BrowserCue(op="navigate", target=args.initial_url)))
    handler = _make_handler(lab)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{args.port}/"
    print(json.dumps({"ok": True, "url": url, "headed_chrome": not headless}, indent=2), flush=True)
    _open_browser(url)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        lab.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
