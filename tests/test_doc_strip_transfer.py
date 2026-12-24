# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-016, INV-034: a transfer, a stock count and a write-off share one summary strip: the
document number, the issue date, where the goods are (From and To on a transfer, Location on a
count or a write-off), its reference (never the customer's: a stock list has no reason field,
so it shows no Reason; QA review) and the item count last as the key fact. An empty fact
reads Not set, as on the other types. The status shows once, beside the title, never in the page."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Span, to_xml

from ui import i18n
from ui.i18n import t
from ui.routes.documents import _doc_detail, _doc_summary_strip

_LOCATIONS = [{"id": "loc-a", "name": "Front shop"}, {"id": "loc-b", "name": "Back store"}]
_NUMBER, _ISSUED = t("doc.doc").rstrip(":"), t("doc.issue_date").rstrip(":")


def _strip(doc: dict, list_type: str = "transfer", **kw):
    return _doc_summary_strip({"doc_type": "list", "list_type": list_type, **doc}, "USD",
                              lambda field, value: Span(value or ""), None, locations=_LOCATIONS, **kw)


def _facts(doc: dict, list_type: str = "transfer", **kw) -> list[tuple[str, str, bool]]:
    soup = BeautifulSoup(to_xml(_strip(doc, list_type, **kw)), "html.parser")
    return [(f.select_one(".meta-label").get_text(strip=True), f.select_one(".meta-value").get_text(strip=True),
             "doc-summary-fact--key" in f["class"]) for f in soup.select(".doc-summary-fact")]


def test_a_moved_transfer_shows_from_and_to_with_the_item_count_last():
    facts = _facts({"ref_id": "TRF-1", "reference": "Restock", "issue_date": "2026-12-01",
                    "moved_from_location_ids": ["loc-a"], "moved_to_location_id": "loc-b",
                    "line_items": [{"name": "A"}, {"name": "B"}]}, item_locations=["loc-b"])
    assert facts == [
        (_NUMBER, "TRF-1", False),
        (_ISSUED, "2026-12-01", False),
        (t("field.from"), "Front shop", False),
        (t("field.to"), "Back store", False),
        (t("label.reference"), "Restock", False),
        (t("th.items"), "2", True),
    ]


def test_a_transfer_not_moved_yet_leaves_from_where_its_items_are():
    facts = _facts({"ref_id": "TRF-2", "line_items": [{"name": "A"}]}, item_locations=["loc-b", "loc-a"])
    assert facts[2:4] == [(t("field.from"), "Back store, Front shop", False), (t("field.to"), t("doc.not_set"), False)]


@pytest.mark.parametrize("list_type", ["audit", "writeoff"])
def test_a_count_and_a_write_off_show_their_location(list_type):
    doc = {"ref_id": "S-1", "issue_date": "2026-12-02", "location_id": "loc-a", "line_items": [{"name": "A"}]}
    facts = _facts(doc, list_type, item_locations=["loc-a"])
    assert [label for label, _, _ in facts] == [_NUMBER, _ISSUED, t("th.location"), t("label.reference"), t("th.items")]
    assert facts[2][1] == "Front shop"
    assert facts[-1] == (t("th.items"), "1", True)


def test_a_draft_stock_list_reads_not_set_where_nothing_is_set():
    facts = _facts({"ref_id": "TRF-3", "line_items": []})
    assert [v for _, v, _ in facts] == ["TRF-3"] + [t("doc.not_set")] * 4 + ["0"]


def test_a_destination_that_is_no_longer_a_location_shows_no_internal_id():
    facts = _facts({"moved_to_location_id": "loc-gone", "line_items": []})
    assert facts[3][1] == t("doc.not_set")


def test_the_item_count_counts_lines_off_the_page_and_is_redrawn_with_the_lines():
    """A long list shows one page of lines: the count is the whole list's, and the page redraws it
    from its own rows plus the lines on other pages when a line is added (_celerpMirrorStrip)."""
    strip = BeautifulSoup(to_xml(_strip({"line_items": [{"name": "A"}] * 3}, line_count=250)), "html.parser")
    count = strip.select(".doc-summary-fact")[-1].select_one(".meta-value")
    assert count.get_text(strip=True) == "250"
    assert (count["data-mirror"], count["data-off-page"]) == ("line-count", "247")


@pytest.mark.parametrize("status", ["draft", "finalized", "closed"])
@pytest.mark.parametrize("list_type", ["transfer", "audit", "writeoff"])
def test_a_stock_list_page_has_one_strip_and_no_status_inside(list_type, status):
    i18n.set_lang("en")
    doc = {"entity_id": "list:S-1", "id": "list:S-1", "doc_type": "list", "list_type": list_type, "status": status,
           "ref_id": "S-1", "result": "written_off" if status == "closed" else None, "line_items": [{"name": "A"}]}
    soup = BeautifulSoup(to_xml(_doc_detail(doc)), "html.parser")
    assert len(soup.select(".doc-summary-strip")) == 1
    # The document number lives in the strip; nothing is left for a meta bar.
    assert soup.select(".doc-meta-bar") == []
    assert [label.get_text(strip=True) for label in soup.select(".doc-summary-strip .meta-label")][0] == _NUMBER
    assert soup.select(".status-chip, .badge--closed") == []
    assert t("doc.status").rstrip(":") not in [el.get_text(strip=True).rstrip(":") for el in soup.select(".form-label")]


def test_a_transfer_moved_before_it_kept_its_source_shows_no_from():
    """QA review: such a transfer's items are where they went; the destination is never its From."""
    facts = _facts({"moved_to_location_id": "loc-b", "line_items": [{"name": "A"}]}, item_locations=["loc-b"])
    assert facts[2:4] == [(t("field.from"), t("doc.not_set"), False), (t("field.to"), "Back store", False)]
