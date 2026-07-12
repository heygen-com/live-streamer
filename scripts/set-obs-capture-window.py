#!/usr/bin/env python3
"""Point OBS's 'macOS Screen Capture' source at the showrunner's headed browser.

The headed Chrome the showrunner drives is relaunched on every stack restart,
so its macOS window ID changes and OBS's window-capture target goes stale (you
see the old/blank window until someone re-picks it by hand). This finds the new
window — the one Chrome window whose title shows a github.com page,
`[Google Chrome] ... GitHub ...` (every other Chrome window has an empty title)
— and sets it via obs-websocket SetInputSettings. It retries while the browser
is still launching/navigating.

OBS websocket host/port/password are read from the obs_heartbeat plist so there
is a single source of truth (no duplicated/hardcoded password).

Usage:  /usr/bin/python3 scripts/set-obs-capture-window.py
Exit:   0 = window set (or already correct) · 1 = no window found · 2 = setup error
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

SOURCE = "macOS Screen Capture"
PLIST = Path(__file__).resolve().parent / "com.heygen.livestream.obs_heartbeat.plist"
RETRY_SECONDS = 150  # one-shot mode: browser launch + first github.com nav ~30-40s
RETRY_INTERVAL = 3
KEEP_INTERVAL = 15   # --keep mode: re-verify the capture window every 15s, forever


def _creds() -> tuple[str, int, str]:
    # 1) Honor env if the caller exported it (restart-stack.sh does).
    if os.environ.get("OBS_HEARTBEAT_PASSWORD"):
        return (
            os.environ.get("OBS_HEARTBEAT_HOST", "127.0.0.1"),
            int(os.environ.get("OBS_HEARTBEAT_PORT", "4455") or 4455),
            os.environ["OBS_HEARTBEAT_PASSWORD"],
        )
    # 2) Else read the obs_heartbeat plist via `plutil` (its strict-XML quirks
    #    make stdlib plistlib choke; plutil parses it fine).
    out = subprocess.run(
        ["/usr/bin/plutil", "-convert", "json", "-o", "-", str(PLIST)],
        capture_output=True, text=True, check=True,
    ).stdout
    env = json.loads(out).get("EnvironmentVariables", {})
    return (
        env.get("OBS_HEARTBEAT_HOST", "127.0.0.1"),
        int(env.get("OBS_HEARTBEAT_PORT", "4455") or 4455),
        env.get("OBS_HEARTBEAT_PASSWORD", ""),
    )


def _is_browser_github_window(name: str) -> bool:
    n = name or ""
    return ("Google Chrome" in n or "Chromium" in n) and ("GitHub" in n or "github.com" in n)


def _ensure(client) -> tuple[bool, bool, object, str]:
    """Point OBS's screen-capture at the live showrunner GitHub window if needed.

    Returns (found, changed, window_id, title). `changed` is True only when a
    SetInputSettings was actually issued (idempotent otherwise)."""
    items = client.get_input_properties_list_property_items(SOURCE, "window").property_items
    matches = [it for it in items if _is_browser_github_window(str(it.get("itemName", "")))]
    if not matches:
        return (False, False, None, "")
    # Prefer a repo page ("GitHub - owner/repo …") over trending/other, then the
    # longest (most specific) title.
    matches.sort(key=lambda it: ("GitHub -" not in str(it.get("itemName", "")), -len(str(it.get("itemName", "")))))
    win = matches[0].get("itemValue")
    title = str(matches[0].get("itemName", ""))
    cur = client.get_input_settings(SOURCE).input_settings
    if cur.get("type") == 1 and cur.get("window") == win:
        return (True, False, win, title)
    client.set_input_settings(SOURCE, {"type": 1, "window": win}, True)
    return (True, True, win, title)


def main() -> int:
    try:
        from obsws_python import ReqClient  # type: ignore[import]
    except Exception as e:  # noqa: BLE001
        print(f"set-obs-window: obsws_python not importable: {e}", file=sys.stderr)
        return 2

    host, port, pw = _creds()

    # --keep: continuous keeper. Every KEEP_INTERVAL s, ensure OBS is pointed at
    # the live browser window. The browser is relaunched on every stack restart
    # (new macOS window ID), and its window churns during launch, so a one-shot
    # set isn't enough — this converges on the stable window and self-heals any
    # drift. Idempotent: only logs/acts on an actual change. Never exits.
    if "--keep" in sys.argv[1:]:
        last_win = object()
        while True:
            try:
                client = ReqClient(host=host, port=port, password=pw, timeout=5)
                found, changed, win, title = _ensure(client)
                if found and (changed or win != last_win):
                    print(f"keeper: window={win} :: {title[:70]}", flush=True)
                    last_win = win
            except Exception as e:  # noqa: BLE001 — OBS may be mid-restart; retry next tick
                print(f"keeper: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            time.sleep(KEEP_INTERVAL)

    # One-shot: retry while the browser is still launching.
    deadline = time.monotonic() + RETRY_SECONDS
    while True:
        try:
            client = ReqClient(host=host, port=port, password=pw, timeout=5)
            found, changed, win, title = _ensure(client)
            if found:
                print(f"set-obs-window: {'SET' if changed else 'already on'} window={win} :: {title[:70]}")
                return 0
        except Exception as e:  # noqa: BLE001 — OBS may be mid-restart; retry
            print(f"set-obs-window: attempt error: {type(e).__name__}: {e}", file=sys.stderr)
        if time.monotonic() >= deadline:
            print("set-obs-window: no [Google Chrome] GitHub window found before timeout", file=sys.stderr)
            return 1
        time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
