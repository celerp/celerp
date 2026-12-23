# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The side menu by keyboard, and field grids outside a document."""
from __future__ import annotations

import pytest

from ui.i18n import t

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


def test_single_grids_keep_their_look_outside_documents_and_an_empty_field_reads_not_set(page, ui_server):
    """A single grid keeps one column outside documents; an empty field there reads "Not set" too,
    as it does on every page (GEN-097)."""
    page.goto(f"{ui_server}/dashboard", wait_until="load")
    got = page.evaluate("""() => {
      document.querySelector('.main-content').insertAdjacentHTML('beforeend',
        '<div class="detail-grid detail-grid--single" style="width:600px"><span class="cell-empty">--</span></div>');
      const g = document.querySelector('.detail-grid--single'), e = g.firstChild;
      return [getComputedStyle(g).gridTemplateColumns.split(' ').length, parseFloat(getComputedStyle(e).fontSize),
              getComputedStyle(e, '::after').content];
    }""")
    assert got[0] == 1 and got[1] == 0 and got[2] == f'"{t("doc.not_set")}"', got
