from showrunner.browser_executor import _CURSOR_ASSETS, _cursor_data_urls, _parking_position, _parse_scroll_amount, _parse_wait_ms


def test_parse_scroll_amount_named_directions():
    assert _parse_scroll_amount("down") > 0
    assert _parse_scroll_amount("up") < 0


def test_parse_scroll_amount_accepts_integer_string():
    assert _parse_scroll_amount("-250") == -250


def test_parse_wait_ms_bounds_values():
    assert _parse_wait_ms("250") == 250
    assert _parse_wait_ms("-10") == 0
    assert _parse_wait_ms("999999") == 10_000


def test_cursor_assets_are_embedded_as_svg_data_urls():
    data_urls = _cursor_data_urls()

    assert set(data_urls) == set(_CURSOR_ASSETS)
    assert data_urls["default"].startswith("data:image/svg+xml;base64,")
    assert data_urls["handpointing"].startswith("data:image/svg+xml;base64,")
    assert data_urls["textcursor"].startswith("data:image/svg+xml;base64,")


def test_parking_position_avoids_top_navigation_hover_zone():
    x, y = _parking_position({"width": 1280, "height": 800})

    assert x == 24
    assert y == 776
