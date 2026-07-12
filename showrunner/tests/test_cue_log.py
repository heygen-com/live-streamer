import json
import sqlite3

from showrunner.cue_log import CueLog


def test_cue_log_records_authored_and_result(tmp_path):
    db = tmp_path / "obs.sqlite"
    log = CueLog(db)
    markers = [
        {
            "type": "CUE",
            "char_offset": 42,
            "payload": json.dumps({"op": "point", "target": "README", "lead_ms": 250}),
        }
    ]

    log.record_authored("seg-1", json.dumps(markers))
    log.record_result(
        "seg-1",
        op="point",
        target="README",
        fired_wall_ms=1000.0,
        exec_started_wall_ms=1100.0,
        exec_ended_wall_ms=1250.0,
        lag_ms=100.0,
        exec_ms=150.0,
        result="ok",
        detail="fake",
    )
    log.close()

    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT segment_id, op, target, char_offset, lead_ms, result, detail FROM cues"
    ).fetchone()

    assert row == ("seg-1", "point", "README", 42, 250.0, "ok", "fake")


def test_cue_log_unmatched_result_inserts_row(tmp_path):
    db = tmp_path / "obs.sqlite"
    log = CueLog(db)

    log.record_result(
        "seg-late",
        op="click",
        target="role=button:Start",
        fired_wall_ms=None,
        exec_started_wall_ms=2000.0,
        exec_ended_wall_ms=2200.0,
        lag_ms=None,
        exec_ms=200.0,
        result="fail",
        detail="missing",
    )
    log.close()

    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT segment_id, op, target, result, detail FROM cues").fetchone()

    assert row == ("seg-late", "click", "role=button:Start", "fail", "missing")
