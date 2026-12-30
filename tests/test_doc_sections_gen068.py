# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-068: a document's History reads without noise (no-change updates and repeated rows left
out, never removed from the ledger) and counts what it shows; Terms & notes and Internal name
who sees them."""
from __future__ import annotations

from ui.components.activity import quiet_history
from ui.components.table import EMPTY


def _row(event_type="doc.updated", field_key="", old=EMPTY, new=EMPTY, who="Ann", event="Updated", rid=1):
    return {"id": rid, "event_type": event_type, "who": who, "event": event, "field_key": field_key,
            "old": old, "new": new, "first": True}


def test_an_update_that_changed_no_field_is_left_out():
    assert quiet_history([_row()]) == []


def test_an_update_that_changed_a_field_stays():
    row = _row(field_key="reference", old="A", new="B")
    assert quiet_history([row]) == [row]


def test_a_lifecycle_event_without_a_field_stays():
    row = _row(event_type="doc.finalized", event="Finalized")
    assert quiet_history([row]) == [row]


def test_a_repeated_row_is_left_out_but_not_a_different_one():
    a = _row(field_key="reference", old="A", new="B", rid=1)
    again = _row(field_key="reference", old="A", new="B", rid=2)
    other = _row(field_key="reference", old="B", new="C", rid=3)
    assert quiet_history([a, again, other]) == [a, other]


def test_the_input_is_not_changed():
    rows = [_row(), _row(field_key="x", old="1", new="2")]
    quiet_history(rows)
    assert len(rows) == 2


def test_rows_that_read_differently_are_not_repeats():
    """A module's field can read as one sentence with no old or new value (a subscription's
    period billed, then skipped): each sentence is its own change, never a repeat of the last."""
    billed = {**_row(field_key="periods", rid=1), "field": "Billed 1 Jan 2026 to 31 Jan 2026 on INV-1."}
    skipped = {**_row(field_key="periods", rid=2), "field": "Skipped 1 Feb 2026 to 28 Feb 2026."}
    again = {**_row(field_key="periods", rid=3), "field": "Skipped 1 Feb 2026 to 28 Feb 2026."}
    assert quiet_history([billed, skipped, again]) == [billed, skipped]


def test_the_same_event_twice_is_two_events():
    """Two equal payments in a row are two payments; only a repeated edit is noise."""
    paid = [_row(event_type="doc.payment.received", event="Payment", new="50.00", rid=i) for i in (1, 2)]
    assert quiet_history(paid) == paid
