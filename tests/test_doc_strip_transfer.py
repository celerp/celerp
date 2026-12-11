# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-016: a transfer shows the shared summary strip like every other document type: its
reference, issue date, the location its items were moved to, and its item count last as the
key fact. An empty fact reads Not set, as on the other types. A transfer has no customer, so its
reference is never called the customer's."""
from __future__ import annotations

from bs4 import BeautifulSoup
from fasthtml.common import Span, to_xml

from ui.i18n import t
from ui.routes.documents import _doc_summary_strip

_LOCATIONS = [{"id": "loc-a", "name": "Front shop"}, {"id": "loc-b", "name": "Back store"}]


def _facts(doc: dict) -> list[tuple[str, str, bool]]:
    strip = _doc_summary_strip({"doc_type": "list", "list_type": "transfer", **doc}, "USD",
                               lambda field, value: Span(value or ""), None, locations=_LOCATIONS)
    soup = BeautifulSoup(to_xml(strip), "html.parser")
    return [(f.select_one(".meta-label").get_text(strip=True), f.select_one(".meta-value").get_text(strip=True),
             "doc-summary-fact--key" in f["class"]) for f in soup.select(".doc-summary-fact")]


def test_a_moved_transfer_shows_its_facts_with_the_item_count_last():
    facts = _facts({"reference": "R-7", "issue_date": "2026-12-01", "moved_to_location_id": "loc-b",
                    "line_items": [{"name": "A"}, {"name": "B"}]})
    assert facts == [
        (t("label.reference"), "R-7", False),
        (t("doc.issue_date").rstrip(":"), "2026-12-01", False),
        (t("field.to_location_id"), "Back store", False),
        (t("th.items"), "2", True),
    ]


def test_a_draft_transfer_reads_not_set_where_nothing_is_set():
    facts = _facts({"line_items": []})
    assert [v for _, v, _ in facts] == [t("doc.not_set")] * 3 + ["0"]


def test_a_destination_that_is_no_longer_a_location_shows_no_internal_id():
    facts = _facts({"moved_to_location_id": "loc-gone", "line_items": []})
    assert facts[2][1] == t("doc.not_set")
