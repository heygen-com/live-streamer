"""Tests for /overlay/score_stamp(_data) + the `_read_score_reveal` reader.

Mirrors test_show_stats_overlay.py discipline:
1. The HTML exists and references the data endpoint (+ has the POLL_MS slot).
2. The reader is FAIL-SAFE (missing/corrupt/stale → idle, reveal_id=null).
3. A fresh write is returned; a stale one is the IDLE RESET (so a verdict can't
   re-fire on an overlay reload).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from stream_orchestrator.http_server import _read_score_reveal

_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "score_stamp.html"


def _write(p: Path, payload: dict) -> None:
    p.write_text(json.dumps(payload), encoding="utf-8")


def test_html_exists_and_wires_the_data_endpoint() -> None:
    assert _HTML.is_file()
    html = _HTML.read_text(encoding="utf-8")
    assert "/overlay/score_stamp_data" in html      # polls the data endpoint
    assert "{{POLL_MS}}" in html                     # POLL_MS substitution slot
    assert "reveal_id" in html                       # fires once per new reveal


def test_read_score_reveal_fresh_returns_reveal(tmp_path) -> None:
    p = tmp_path / "score_reveal.json"
    _write(p, {"schema_version": 1, "reveal_id": "auto-v-9", "repo": "owner/name",
               "score": 72, "set_at": "2026-06-01T00:00:00+00:00"})
    out = _read_score_reveal(str(p), max_age_sec=60.0)
    assert out == {"reveal_id": "auto-v-9", "repo": "owner/name", "score": 72}


def test_read_score_reveal_stale_is_idle(tmp_path) -> None:
    """Past the freshness window → idle (reveal_id null): the idle reset that
    stops a stale verdict re-firing on overlay reload."""
    p = tmp_path / "score_reveal.json"
    _write(p, {"schema_version": 1, "reveal_id": "old", "repo": "o/r", "score": 50,
               "set_at": "2026-06-01T00:00:00+00:00"})
    os.utime(p, (time.time() - 30, time.time() - 30))   # 30s old > 8s window
    assert _read_score_reveal(str(p), max_age_sec=8.0)["reveal_id"] is None


def test_read_score_reveal_missing_and_corrupt_are_idle(tmp_path) -> None:
    assert _read_score_reveal(str(tmp_path / "nope.json"))["reveal_id"] is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert _read_score_reveal(str(bad))["reveal_id"] is None
    wrong = tmp_path / "wrong.json"
    _write(wrong, {"schema_version": 1, "reveal_id": "", "repo": "o/r", "score": 1})
    assert _read_score_reveal(str(wrong), max_age_sec=60.0)["reveal_id"] is None   # empty id → idle
