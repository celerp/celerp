# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-070: each document list's status cards, on statuses that exist, valued over every
matching document in the company currency."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from ui.routes.documents import _doc_status_cards

_EXPECTED = {
    "invoice": ["Pro forma", "All issued", "Awaiting payment", "Overdue", "Unfulfilled", "Paid", "Void"],
    "memo": ["All", "Draft", "Out", "Partially returned", "Overdue", "Closed", "Void"],
    "credit_note": ["All", "Draft", "All issued", "Unapplied", "Applied", "Void"],
    "purchase_order": ["All", "Draft", "Sent", "Partially received", "Received", "Partially returned", "Returned",
                       "Void"],
    "bill": ["All", "Draft", "Awaiting payment", "Overdue", "Paid", "Void"],
    "consignment_in": ["All", "Draft", "In", "Partially returned", "Closed", "Void"],
}


def _labels(html: str) -> list[str]:
    return re.findall(r'class="status-card-label">([^<]*)<', html)


@pytest.mark.parametrize("doc_type", list(_EXPECTED))
def test_the_card_set_of_each_list(doc_type):
    html = to_xml(_doc_status_cards({}, doc_type, {}, currency="USD"))
    assert [x.lower() for x in _labels(html)] == [x.lower() for x in _EXPECTED[doc_type]]


def test_cards_are_valued_by_status_and_unapplied_by_what_is_left():
    summary = {"total_count": 3, "count_by_status": {"draft": 1, "final": 1, "paid": 1, "void": 1},
               "total_by_status": {"draft": 5.0, "final": 40.0, "paid": 60.0, "void": 7.0},
               "open_credit_total": 25.0}
    html = to_xml(_doc_status_cards(summary, "credit_note", {}, currency="USD"))
    by = {}
    for card in re.findall(r'<a [^>]*class="status-card[^"]*"[^>]*>(.*?)</a>', html, re.S):
        label = re.search(r'status-card-label">([^<]*)<', card).group(1)
        total = re.search(r'status-card-total">([^<]*)<', card)
        by[label] = total.group(1) if total else None
    assert by["All"] == "$107.00"  # every listed document but the drafts
    assert by["Unapplied"] == "$25.00"  # what is left to apply, not the face total
    assert by["Applied"] == "$60.00"


def test_a_flag_card_on_a_bill_list_shows_no_invoice_money():
    summary = {"awaiting_payment_count": 2, "awaiting_payment_total": 999.0, "count_by_status": {}, "total_by_status": {}}
    html = to_xml(_doc_status_cards(summary, "bill", {}, currency="USD"))
    assert "999" not in html


@pytest.mark.parametrize("doc_type", ["credit_note", "debit_note"])
def test_all_issued_is_valued_under_the_status_rule(doc_type):
    """GEN-082: under the status totals rule every card that counts shows a total, All issued too:
    the documents it opens (neither draft nor void), in the company currency."""
    summary = {"total_count": 3, "all_issued_count": 2,
               "count_by_status": {"draft": 1, "final": 1, "paid": 1, "void": 1},
               "total_by_status": {"draft": 5.0, "final": 40.0, "paid": 60.0, "void": 7.0}}
    html = to_xml(_doc_status_cards(summary, doc_type, {}, currency="USD"))
    by = {}
    for card in re.findall(r'<a [^>]*class="status-card[^"]*"[^>]*>(.*?)</a>', html, re.S):
        label = re.search(r'status-card-label">([^<]*)<', card).group(1)
        total = re.search(r'status-card-total">([^<]*)<', card)
        by[label.lower()] = total.group(1) if total else None
    assert by["all issued"] == "$100.00"
    assert by["all"] == "$107.00" and by["draft"] == "$5.00"
