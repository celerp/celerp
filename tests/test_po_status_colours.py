# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Each purchase order status reads in one colour: its list card, its list badge and the
badge in the document's header resolve to the same colour family in app.css."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fasthtml.common import to_xml

_CSS = (Path(__file__).resolve().parent.parent / "ui" / "static" / "app.css").read_text(encoding="utf-8")
# The colour variables of app.css, by the family a reader sees. --c-green holds the accent's
# teal, a different colour from --c-green-dark.
_FAMILY = {"c-accent": "teal", "c-yellow": "yellow", "c-green": "teal", "c-green-dark": "green",
           "c-blue": "blue", "c-blue-dark": "blue", "c-amber-dark": "yellow", "c-text2": "gray", "c-draft": "gray", "c-slate": "gray", "c-red": "red", "c-orange": "orange"}


def _rule_family(selector: str, prop_order: tuple[str, ...]) -> str | None:
    """The colour family of the last rule naming ``selector`` (the one the cascade keeps),
    read from the first of ``prop_order`` that holds a colour variable."""
    rules = [body for sels, body in re.findall(r"([^{}]+)\{([^{}]*)\}", _CSS)
             if selector in [s.strip() for s in sels.split(",")]]
    if not rules:
        return None
    for prop in prop_order:
        if m := re.search(rf"(?:^|;)\s*{prop}\s*:[^;]*var\(--([a-z0-9-]+)\)", rules[-1]):
            return _FAMILY.get(m.group(1), m.group(1))
    return None


def _badge_family(html: str) -> str | None:
    key = re.search(r'class="badge badge--([a-z0-9-]+)"', html).group(1)
    # A solid badge is white text on its colour, so its colour is its background.
    return _rule_family(f".badge--{key}", ("color", "background"))


def _po_statuses():
    from ui.routes.documents import _DOC_CARDS

    return [kind for kind in _DOC_CARDS["purchase_order"][0] if kind != "all"]  # no document is "all"


@pytest.mark.parametrize("status", _po_statuses())
def test_po_status_card_and_badges_share_one_colour(status):
    from ui.components.table import doc_status_badge
    from ui.routes.documents import _DOC_CARDS, _doc_detail, _doc_status_cards

    # The card as the list renders it, one per status in _DOC_CARDS order.
    cards = re.findall(r'status-card--(?!active)([a-z-]+)', to_xml(_doc_status_cards({}, "purchase_order")))
    colour = cards[_DOC_CARDS["purchase_order"][0].index(status)]
    card = _rule_family(f".status-card--{colour}", ("border-left",))
    badge_html = to_xml(doc_status_badge("purchase_order", status))
    assert card is not None, status
    assert _badge_family(badge_html) == card, (status, badge_html)
    header = to_xml(_doc_detail({"entity_id": "doc:PO-1", "doc_type": "purchase_order", "status": status,
                                 "ref_id": "PO-1"}, role="owner"))
    assert badge_html in header, status
