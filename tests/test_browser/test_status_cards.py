# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-070): the shared status card reads as the design says on every list. A dot and an
uppercase label, the count at 24px, the value at 13px, a 3px bar in the card's colour; the selected card
is green-bordered on mint, keeping its bar; a card with a zero count is still a link."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .test_doc_header import _doc

pytestmark = pytest.mark.browser

_LISTS = ["/docs?type=invoice", "/docs?type=bill", "/docs?type=credit_note", "/docs?type=memo",
          "/docs?type=consignment_in", "/docs?type=purchase_order", "/lists?type=quotation", "/inventory"]


@pytest.mark.parametrize("url", _LISTS)
def test_every_card_is_a_link_with_the_designed_type_sizes(page, ui_server, api, url):
    _doc(api, "invoice", "issued")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{ui_server}{url}", wait_until="load")
    cards = page.locator(".status-cards a.status-card")
    assert cards.count() >= 3
    for i in range(cards.count()):
        assert cards.nth(i).get_attribute("href"), url
    sizes = page.evaluate("""() => [...document.querySelectorAll('.status-card')].map(c => ({
        count: getComputedStyle(c.querySelector('.status-card-count')).fontSize,
        total: c.querySelector('.status-card-total') ? getComputedStyle(c.querySelector('.status-card-total')).fontSize : null,
        bar: getComputedStyle(c).borderLeftWidth,
        label: getComputedStyle(c.querySelector('.status-card-label')).textTransform}))""")
    assert {s["count"] for s in sizes} == {"24px"}, sizes
    assert {s["total"] for s in sizes} <= {None, "13px"}, sizes
    assert {s["bar"] for s in sizes} == {"3px"}, sizes
    assert {s["label"] for s in sizes} == {"uppercase"}, sizes


def test_the_selected_card_is_green_on_mint_and_keeps_its_bar(page, ui_server, api):
    _doc(api, "invoice", "issued")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice&awaiting_only=1", wait_until="load")
    page.evaluate("""() => { const p = document.createElement('i'); p.id = 'probe';
        p.style.color = 'var(--c-accent)'; document.body.appendChild(p); }""")
    accent = page.evaluate("getComputedStyle(document.getElementById('probe')).color")
    selected = page.locator(".status-card[aria-current=true]")
    expect(selected).to_have_count(1)
    style = selected.evaluate("""c => { const s = getComputedStyle(c); return {top: s.borderTopColor, right: s.borderRightColor,
        left: s.borderLeftColor, bg: s.backgroundColor}; }""")
    assert style["top"] == accent and style["right"] == accent, (style, accent)
    assert style["left"] != accent, "the bar keeps the card's own colour (awaiting payment is not green)"
    assert re.match(r"rgba\(\d+, \d+, \d+, 0\.\d+\)", style["bg"]), style


def test_a_card_with_a_zero_count_filters_when_clicked(page, ui_server, fresh_company):
    # A company of its own: the shared one may hold invoices other tests voided.
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{ui_server}/docs?type=invoice", wait_until="load")
    void = page.locator(".status-cards a.status-card", has_text="Void").first
    expect(void.locator(".status-card-count")).to_have_text("0")
    void.click()
    page.wait_for_url(re.compile(r"status=void"))
    expect(page.locator(".status-card[aria-current=true]")).to_contain_text("Void")
