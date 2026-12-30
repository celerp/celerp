# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-012: the item's Manufacturing tab lines its cards up and leaves no bare "--" in a heading."""
import pytest

from .conftest import open_tab

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("width", [1280, 1440, 390])
def test_manufacturing_cards_share_one_column(page, ui_server, api, width):
    item = api.post("/items", json={"sku": f"LAY-{width}", "name": "Layout", "quantity": 1, "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/inventory/{item}?tab=manufacturing&recipe=new", wait_until="domcontentloaded")
    page.wait_for_selector("#recipe-cost-card")
    sid = item.replace(":", "-")
    boxes = [page.locator(sel).bounding_box() for sel in
             ("#recipe-form .doc-section >> nth=1", "#recipe-cost-card", "#wf-gallery")]
    assert all(boxes)
    assert len({round(b["x"]) for b in boxes}) == 1 and len({round(b["width"]) for b in boxes}) == 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    # The files card moved to its own tab (GEN-025); it lines up with the same column there.
    open_tab(page, "files")
    files = page.locator(f"#files-section-{sid}").bounding_box()
    assert files and round(files["x"]) == round(boxes[0]["x"])
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#recipe-form .section-header .recipe-section-total").count() == 0
