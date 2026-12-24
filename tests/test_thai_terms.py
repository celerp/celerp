# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-110: the Thai words a Thai reader sees on the document lists and the inventory pages.
Each key is pinned to its Thai value; a word that also means something else elsewhere
(พิมพ์ is Print) keeps that meaning on its own key."""
import json
from pathlib import Path

import pytest

_TH = json.loads((Path(__file__).parent.parent / "ui" / "locales" / "th.json").read_text())

_PINNED = {
    # The Type column and filter on every document list.
    "th.type": "ประเภท",
    # The Number column.
    "th.number": "เลขที่",
    # Inventory: the nav entry, its group, the page heading and title.
    "nav.inventory": "สินค้าคงคลัง",
    "nav.group.inventory": "สินค้าคงคลัง",
    "page.inventory": "สินค้าคงคลัง",
    # The Paid status card.
    "label.paid": "ชำระแล้ว",
    # Print stays Print.
    "btn.print": "พิมพ์",
}


@pytest.mark.parametrize("key,thai", sorted(_PINNED.items()))
def test_the_thai_term_is_pinned(key, thai):
    assert _TH[key] == thai


def test_text_that_names_the_inventory_section_uses_its_thai_name():
    """Messages that point the reader to Inventory name it as the nav does."""
    for key in ("inventory.err_unit_unknown", "notice.starter_modules_on.title",
                "notice.starter_modules_on.body"):
        assert "รายการสิ่งของ" not in _TH[key] and "สินค้าคงคลัง" in _TH[key], key
