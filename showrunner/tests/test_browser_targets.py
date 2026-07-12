import pytest

from showrunner.browser_targets import (
    BrowserTargetError,
    find_viewport_element_for_target,
    parse_element_index_target,
    resolve_element_index_target,
    target_for_viewport_element,
    viewport_element_is_navigation,
)


def test_parse_element_index_target_accepts_human_short_forms() -> None:
    assert parse_element_index_target("element:4") == 4
    assert parse_element_index_target("index=12") == 12
    assert parse_element_index_target("# 7") == 7
    assert parse_element_index_target("text=element:4") is None


def test_resolve_element_index_target_prefers_selector() -> None:
    elements = [{"index": 4, "selector": "css=#install", "text": "Install"}]

    assert resolve_element_index_target("element:4", elements) == "css=#install"


def test_resolve_element_index_target_falls_back_to_text() -> None:
    elements = [{"index": 2, "text": "Visible Heading"}]

    assert target_for_viewport_element(elements[0]) == "text=Visible Heading"
    assert resolve_element_index_target("#2", elements) == "text=Visible Heading"


def test_resolve_element_index_target_rejects_missing_index() -> None:
    with pytest.raises(BrowserTargetError, match="not present"):
        resolve_element_index_target("element:9", [{"index": 1, "selector": "css=#one"}])


def test_find_viewport_element_for_target_matches_indexes_and_selectors() -> None:
    elements = [
        {"index": 1, "selector": "css=#search", "text": "Search"},
        {"index": 2, "selector": "text=Docs", "text": "Docs", "affordances": ["navigate"]},
    ]

    assert find_viewport_element_for_target("element:2", elements) == elements[1]
    assert find_viewport_element_for_target("css=#search", elements) == elements[0]
    assert find_viewport_element_for_target("text=Docs", elements) == elements[1]
    assert viewport_element_is_navigation(elements[1]) is True
