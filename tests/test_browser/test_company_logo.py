# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The company's own logo in the side menu: beside the Celerp logo, which never moves, inside the
menu at every shape, following an upload, a company switch and a removal."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from .conftest import answer_in_app, set_session_cookies

pytestmark = pytest.mark.browser

_SHAPES = {"square": (400, 400), "wide": (1600, 160), "tall": (120, 1200), "tiny": (16, 16)}


def _picture(size) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (20, 120, 80)).save(out, "PNG")
    return out.getvalue()


def _open(page, ui_server, path="/dashboard", width=1280):
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{ui_server}{path}", wait_until="load")


def _company_logo(page):
    return page.locator("#sidebar .company-logo")


def _celerp_box(page):
    return page.locator("#sidebar .sidebar-logo").bounding_box()


def _wrap_box(page):
    return page.locator("#sidebar-logos").bounding_box()


@pytest.mark.parametrize("width", [1280, 1470])
def test_every_shape_fits_and_the_celerp_logo_never_moves(page, ui_server, fresh_company, width):
    _open(page, ui_server, width=width)
    assert _company_logo(page).count() == 0
    celerp, wrap = _celerp_box(page), _wrap_box(page)
    for shape, size in _SHAPES.items():
        assert fresh_company.post("/companies/me/logo", files={"file": ("l.png", _picture(size), "image/png")}).status_code == 200
        _open(page, ui_server, width=width)
        logo = _company_logo(page)
        page.wait_for_function("document.querySelector('#sidebar .company-logo').naturalWidth > 0")
        box = logo.bounding_box()
        assert _celerp_box(page) == celerp and _wrap_box(page) == wrap, shape
        assert 0 < box["width"] <= 120 and 0 < box["height"] <= 32, (shape, box)
        assert box["x"] > celerp["x"] + celerp["width"] and box["x"] + box["width"] <= wrap["x"] + wrap["width"], (shape, box)
        # Drawn at its own proportions, never stretched.
        assert abs(box["width"] / box["height"] - size[0] / size[1]) < 0.15 * size[0] / size[1], (shape, box)
        assert page.locator("#sidebar").evaluate("e => e.scrollWidth <= e.clientWidth")
    divider = page.locator("#sidebar .sidebar-company").evaluate(
        "e => [getComputedStyle(e).borderLeftWidth, getComputedStyle(e).borderLeftColor,"
        " getComputedStyle(document.querySelector('#sidebar-logos')).borderBottomColor]")
    assert divider[0] == "1px" and divider[1] == divider[2]


def test_upload_replace_and_remove_from_company_details(page, ui_server, fresh_company):
    _open(page, ui_server, "/finance/company-details")
    celerp, card = _celerp_box(page), page.locator("#company-logo-card")
    picker = card.locator("input[type=file]")
    picker.focus()
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    assert card.locator("label").evaluate("e => getComputedStyle(e).outlineStyle") == "solid"
    picker.set_input_files({"name": "a.png", "mimeType": "image/png", "buffer": _picture((300, 200))})
    card.get_by_text("Replace").wait_for()
    first = _company_logo(page).get_attribute("src")
    assert card.locator("img").get_attribute("src") == first and _celerp_box(page) == celerp

    card.locator("input[type=file]").set_input_files({"name": "x.svg", "mimeType": "image/svg+xml", "buffer": b"<svg/>"})
    assert "PNG" in card.get_by_role("alert").inner_text()
    assert _company_logo(page).get_attribute("src") == first

    card.locator("input[type=file]").set_input_files({"name": "b.png", "mimeType": "image/png", "buffer": _picture((200, 200))})
    page.wait_for_function("old => document.querySelector('#sidebar .company-logo').getAttribute('src') !== old", arg=first)

    card.get_by_role("button", name="Remove").click()
    answer_in_app(page, True)
    card.get_by_text("Upload").wait_for()
    assert _company_logo(page).count() == 0 and _celerp_box(page) == celerp
    assert page.evaluate("document.activeElement.id") == "company-logo-file"


def test_each_company_shows_its_own_logo(page, ui_server, browser_context, api, fresh_company):
    fresh_company.post("/companies/me/logo", files={"file": ("l.png", _picture((100, 100)), "image/png")})
    _open(page, ui_server)
    name = fresh_company.get("/companies/me").json()["name"]
    assert _company_logo(page).get_attribute("alt") == name
    other = api.post("/companies", json={"name": "Plain Co"}).json()
    set_session_cookies(browser_context, other["access_token"], other["refresh_token"])
    _open(page, ui_server)
    assert _company_logo(page).count() == 0
