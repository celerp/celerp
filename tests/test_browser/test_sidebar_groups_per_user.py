# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-075: every sidebar group but the active one starts collapsed, a group a user opens stays
open for that user, and another user of the same browser does not inherit it."""
import json

import pytest

pytestmark = pytest.mark.browser


def _open_groups(page) -> list[str]:
    return page.evaluate("[...document.querySelectorAll('.sidebar-group--open')].map(g => g.dataset.group)")


def test_only_the_active_group_starts_open(page, ui_server):
    page.goto(f"{ui_server}/inventory", wait_until="domcontentloaded")
    page.wait_for_selector("#sidebar .sidebar-group")
    assert _open_groups(page) == ["inventory"]


def test_a_group_a_user_opens_stays_open_for_that_user_only(page, ui_server):
    page.goto(f"{ui_server}/inventory", wait_until="domcontentloaded")
    page.wait_for_selector("#sidebar .sidebar-group")
    user = page.locator("#sidebar").get_attribute("data-user")
    assert user
    page.locator(".sidebar-group[data-group='contacts'] .sidebar-group-arrow").click()
    assert set(_open_groups(page)) == {"inventory", "contacts"}
    assert json.loads(page.evaluate(f"localStorage.getItem('celerp_sidebar_groups:{user}')")) == {"contacts": True}
    page.reload(wait_until="domcontentloaded")
    assert set(_open_groups(page)) == {"inventory", "contacts"}
    # Someone else's choice on this browser is not this user's.
    page.evaluate(f"localStorage.setItem('celerp_sidebar_groups:someone-else', JSON.stringify({{finance: true}}))")
    page.reload(wait_until="domcontentloaded")
    assert "finance" not in _open_groups(page)
    # And this user's choice does not open a group for them when they are somebody else.
    page.evaluate(f"localStorage.removeItem('celerp_sidebar_groups:{user}')")
    page.reload(wait_until="domcontentloaded")
    assert _open_groups(page) == ["inventory"]


_HEADERS_JS = """[...document.querySelectorAll('.sidebar-group')].map(g => {
  const h = g.querySelector('.sidebar-group-header'), icon = g.querySelector('.sidebar-group-title svg'),
        arrow = g.querySelector('.sidebar-group-arrow svg'), title = g.querySelector('.sidebar-group-title');
  let label = null;
  const walker = document.createTreeWalker(title, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n && !label; n = walker.nextNode()) {
    if (n.textContent.trim()) { const r = document.createRange(); r.selectNodeContents(n); label = r.getBoundingClientRect(); }
  }
  const hr = h.getBoundingClientRect(), ir = icon.getBoundingClientRect(), ar = arrow.getBoundingClientRect();
  return {group: g.dataset.group, height: Math.round(hr.height), iconX: Math.round(ir.x), iconW: Math.round(ir.width),
          labelX: Math.round(label.x), arrowX: Math.round(ar.x),
          iconMid: Math.round(ir.y + ir.height / 2 - hr.y), arrowMid: Math.round(ar.y + ar.height / 2 - hr.y),
          stroke: icon.getAttribute('stroke-width'), arrowStroke: arrow.getAttribute('stroke-width')};
})"""


@pytest.mark.parametrize("width", [1440, 390])
def test_every_group_header_lines_up_the_same_way(page, ui_server, width):
    """The icon, the label and the chevron of every group sit in the same columns, drawn the same
    way, SUBSCRIPTIONS included."""
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/dashboard", wait_until="domcontentloaded")
    page.wait_for_selector("#sidebar .sidebar-group")
    if width < 769:
        page.locator(".sidebar-toggle").click()
    rows = page.evaluate(_HEADERS_JS)
    assert len(rows) >= 6
    for key in ("iconX", "iconW", "labelX", "arrowX", "stroke", "arrowStroke"):
        assert len({r[key] for r in rows}) == 1, (key, [(r["group"], r[key]) for r in rows])
    for r in rows:  # icon and chevron share the header's middle, whether it has one line of label or two
        assert abs(r["iconMid"] - r["arrowMid"]) <= 1, r
        assert abs(r["iconMid"] - r["height"] / 2) <= 1, r
