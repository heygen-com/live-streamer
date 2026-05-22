from showrunner.scripted_show import demo_surface_path, expected_action_count, scripted_demo_plans
from showrunner.segment_plan import compile_segment


def test_demo_surface_exists_and_has_scripted_targets():
    html = demo_surface_path().read_text(encoding="utf-8")

    assert "id=\"topic-box\"" in html
    assert "id=\"latency-timeline\"" in html
    assert "id=\"word-stream-card\"" in html
    assert "id=\"operator-checklist\"" in html


def test_scripted_demo_plans_compile_to_browser_cues():
    plans = scripted_demo_plans()
    compiled = [compile_segment(plan) for plan in plans]

    assert len(plans) == 3
    assert expected_action_count(plans) == 7
    assert compiled[0].markers[0].payload is not None
    assert "live_research_surface.html" in compiled[0].markers[0].payload
    assert all(marker.type == "CUE" for segment in compiled for marker in segment.markers)
    assert all("[CUE:" not in segment.spoken_text for segment in compiled)
