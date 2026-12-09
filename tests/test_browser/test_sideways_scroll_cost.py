# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-015: scrolling a wide table sideways does not re-lay-out the page on every scroll event.
The scroll cue's --scroll-x is a registered, non-inherited property, so writing it restyles the box
and not every cell in it."""
import pytest

pytestmark = pytest.mark.browser

_SCROLL = """async () => {
  const box = document.querySelector('.table-scroll-wrap');
  const max = box.scrollWidth - box.clientWidth;
  for (let i = 1; i <= 60; i++) { box.scrollLeft = max * i / 60; await new Promise(r => requestAnimationFrame(r)); }
  return max;
}"""


def _metrics(cdp) -> dict:
    return {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}


def test_sideways_scroll_does_not_lay_out_the_table_each_frame(page, ui_server, api):
    for i in range(30):
        api.post("/items", json={"sku": f"SCR-{i:02d}", "name": f"Scroll {i}", "quantity": 1, "sell_by": "piece"})
    page.set_viewport_size({"width": 900, "height": 800})
    page.goto(f"{ui_server}/inventory", wait_until="load")
    page.wait_for_selector(".table-scroll-wrap table.data-table tbody tr")
    page.wait_for_timeout(500)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Performance.enable")
    before = _metrics(cdp)
    assert page.evaluate(_SCROLL) > 100, "the table must be wider than its box for this to measure anything"
    after = _metrics(cdp)
    assert after["LayoutCount"] - before["LayoutCount"] <= 10, after["LayoutCount"] - before["LayoutCount"]
