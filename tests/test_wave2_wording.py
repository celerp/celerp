# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""GEN-075 wording: the MRP explainer is two short sentences in every language, and an empty
subscriptions list names the page it is on (sales or purchasing)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.subscriptions import _list_state, _sub_table

_LOCALES = Path(__file__).parent.parent / "ui" / "locales"


@pytest.mark.parametrize("path", sorted(_LOCALES.glob("*.json")), ids=lambda p: p.stem)
def test_the_mrp_explainer_is_short_in_every_language(path):
    text = json.loads(path.read_text(encoding="utf8"))["manufacturing.demand_intro"]
    assert len(text) <= (130 if path.stem in {"ja", "th"} else 220), len(text)


@pytest.mark.parametrize("direction,key", [("sales", "subscriptions.empty_sales"),
                                           ("purchasing", "subscriptions.empty_purchasing")])
def test_an_empty_subscriptions_list_names_its_own_page(direction, key):
    state = _list_state({"direction": direction})
    html = to_xml(_sub_table([], state, any_exist=False))
    assert t(key) in html and "empty-state-cta" in html
    assert "No subscriptions found" not in html
