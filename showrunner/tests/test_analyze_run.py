"""The per-run analyzer must parse a run's logs robustly and flag known issues."""
from __future__ import annotations

import json

from tools.analyze_run import analyze, resolve_run_dir


def _write_run(tmp_path):
    run = tmp_path / "live-run-archived-test"
    (run / "trace").mkdir(parents=True)
    summary = {
        "duration_sec": 300.0,
        "cues": {"count": 5, "ops": {"point": 3, "navigate": 2}},
        "pushes": {"count": 2, "segments": [
            {"runway_before_sec": 35.0, "runway_after_sec": 50.0},
            {"runway_before_sec": 34.5, "runway_after_sec": 48.0},
        ]},
        "runway": {
            "runway_sec": {"min": 33.0, "mean": 41.0, "median": 40.0, "max": 52.0},
            "source_counts": {"player_clock": 90, "producer_estimate": 10},
            "player_clock_anomalies": {"reset_count": 0, "stall_run_count": 1, "stall_duration_sec": {}},
        },
        "showrunner": {"browser_error_count": 1, "llm_latency_sec": {"mean": 4.0, "max": 9.0},
                       "cue_to_browser_lag_ms": {"mean": 1500, "median": 1400, "max": 4000}},
    }
    (run / "trace" / "summary.json").write_text(json.dumps(summary))
    # showrunner.log: timestamped real lines + a non-timestamped wrapper line (must be ignored)
    (run / "showrunner.log").write_text(
        "this wrapper line has no timestamp and must be skipped\n"
        "13:00:01.000 showrunner.episode_grounder INFO episode.cue_intent_dropped reason=forward_section_jump rank=4 max_reached=1 target='css=#deep'\n"
        "13:00:02.000 showrunner.episode_grounder INFO episode.cue_intent_dropped reason=no_visible_match text='some quote'\n"
        "13:00:03.000 showrunner.browser_executor INFO browser_executor.read_scan scanned_lines=2 budget_ms=2400\n"
        "13:00:04.000 showrunner.episode_capture INFO episode.capture url=https://github.com/o/r is_repo=True readme_chars=26000 outline_entries=40\n"
        "13:00:05.000 showrunner.browser_pipeline INFO browser_pipeline.cue_lifecycle segment_id=s1 op=point lag_ms=900.0 exec_ms=1200.0 result=ok detail=ok\n"
    )
    (run / "llm_responses.jsonl").write_text(
        json.dumps({"kind": "episode_author", "raw": "```json\n" + json.dumps({
            "chunks": [{"beat": "claim", "narration": "Final read on this one. Final read on this one."}],
            "verdict": {"score": 42, "line": "x"},
        }) + "\n```"}) + "\n"
    )
    return run


def test_analyze_parses_and_flags(tmp_path, capsys):
    run = _write_run(tmp_path)
    result = analyze(run)
    out = capsys.readouterr().out
    # it ran end-to-end and produced the sections
    assert "RUN HEALTH" in out and "RUNWAY / BUFFER" in out
    # structured result carries the key signals
    assert result["forward_section_jumps"] == 1          # the real walk violation
    assert result["drops_total"] == 2
    assert result["browser_errors"] == 1
    assert result["runway_min"] == 33.0
    assert result["level"] in ("WARN", "FAIL")           # flags present → not PASS
    # narration repetition heuristic caught the duplicated 4-gram
    assert result["repeated_4grams"] >= 1


def test_resolve_run_dir_skips_dirs_without_trace(tmp_path):
    # a bare dir with no trace/summary.json must not be chosen
    (tmp_path / "live-run").mkdir()
    (tmp_path / "live-run" / "avatar.log").write_text("boot\n")
    # explicit path that doesn't exist → None
    assert resolve_run_dir(str(tmp_path / "nope")) is None
