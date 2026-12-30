# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""PUR-010: Awaiting payment is a document in a status that awaits payment AND with an amount
still outstanding. A bill whose goods went back (Partially returned, Returned) and that owes
nothing more is not awaiting payment, in the list and in the card that counts it alike."""
from __future__ import annotations

import pytest

from celerp_docs.routes import _DOC_FILTER_KEYS, _doc_display, _doc_flag_rules, _doc_summary

TODAY = "2026-12-30"


def _doc(doc_type: str, status: str, total: float, outstanding, **more) -> dict:
    return {"doc_type": doc_type, "status": status, "total": total, "amount_outstanding": outstanding,
            "currency": "USD", **more}


@pytest.mark.parametrize("state,awaiting", [
    (_doc("bill", "partial_returned", 100.0, 0), False),
    (_doc("bill", "returned", 100.0, 0.0), False),
    (_doc("bill", "partial_returned", 100.0, 40.0), True),
    (_doc("bill", "awaiting_payment", 100.0, 100.0), True),
    (_doc("bill", "received", 100.0, None), True),          # no balance recorded: owed in full
    (_doc("bill", "received", 100.0, 0.004), False),        # nothing at the currency's precision
    (_doc("bill", "received", 1.0, 0.4, currency="JPY"), False),
    (_doc("bill", "received", 100.0, None, withheld=100.0), False),
    (_doc("invoice", "sent", 100.0, 100.0), True),
    (_doc("invoice", "partial", 100.0, 0), False),
    (_doc("purchase_order", "returned", 100.0, 0), False),
    (_doc("bill", "paid", 100.0, 0), False),
    (_doc("bill", "draft", 100.0, 100.0), False),
    # An amount that cannot be read is not known to be settled: it stays listed, never dropped.
    (_doc("invoice", "sent", "N/A", None), True),
    (_doc("invoice", "sent", 100.0, "N/A"), True),
])
def test_awaiting_payment_needs_an_amount_outstanding(state, awaiting):
    assert _doc_flag_rules(TODAY)["awaiting_only"](_doc_display(state)) is awaiting


def test_the_card_counts_only_the_bills_still_owed():
    """The live case: three bills, two of them partially returned with nothing left to pay."""
    bills = [_doc("bill", "partial_returned", 120.0, 0), _doc("bill", "partial_returned", 80.0, 0),
             _doc("bill", "awaiting_payment", 50.0, 50.0)]
    summary = _doc_summary(bills, TODAY, "USD")
    assert summary["awaiting_payment_count"] == 1
    assert summary["count_by_status"] == {"partial_returned": 2, "awaiting_payment": 1}


def test_the_list_reads_what_the_rule_needs():
    """The row filter loads only these keys of a document: the balance, and what rounds it."""
    assert {"amount_outstanding", "total", "withheld", "currency"} <= set(_DOC_FILTER_KEYS)


def test_an_invoice_with_an_unreadable_amount_stays_in_the_count_and_is_named_unvalued():
    summary = _doc_summary([_doc("invoice", "sent", "N/A", None)], TODAY, "USD")
    assert summary["awaiting_payment_count"] == 1 and summary["awaiting_unvalued_count"] == 1
