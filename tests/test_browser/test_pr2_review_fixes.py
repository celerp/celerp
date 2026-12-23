# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The side menu by keyboard, and field grids outside a document."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser


def test_a_menu_group_opens_by_keyboard_and_a_closed_one_is_skipped(page, ui_server):
    page.goto(f"{ui_server}/dashboard", wait_until="load")
    key = page.locator(".sidebar-group:not(.sidebar-group--open)").first.get_attribute("data-group")
    group = page.locator(f".sidebar-group[data-group='{key}']")
    arrow = group.locator(".sidebar-group-arrow")
    link = group.locator(".sidebar-group-items a").first
    assert arrow.get_attribute("aria-expanded") == "false" and arrow.get_attribute("aria-label")
    assert not link.is_visible()
    arrow.focus()
    page.keyboard.press("Enter")
    link.wait_for(state="visible")
    assert arrow.get_attribute("aria-expanded") == "true"


def test_empty_fields_and_single_grids_keep_their_look_outside_documents(page, ui_server):
    page.goto(f"{ui_server}/dashboard", wait_until="load")
    got = page.evaluate("""() => {
      document.querySelector('.main-content').insertAdjacentHTML('beforeend',
        '<div class="detail-grid detail-grid--single" style="width:600px"><span class="cell-empty">--</span></div>');
      const g = document.querySelector('.detail-grid--single'), e = g.firstChild;
      return [getComputedStyle(g).gridTemplateColumns.split(' ').length, parseFloat(getComputedStyle(e).fontSize)];
    }""")
    assert got[0] == 1 and got[1] > 0
