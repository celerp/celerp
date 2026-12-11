"""A stored doc line of any age renders in the extended journal, never raises.

A unit price or quantity the books hold that is not a number (an old import, a hand
edit) shows as no figure in its cell; the postings beside it still show.
"""
from __future__ import annotations

import pytest
from fasthtml.common import to_xml

from ui.components.journal import EMPTY, journal_table


def _line(**over) -> dict:
    row = {"kind": "line", "ts": "2026-01-02", "source": "INV-1", "je_id": "je1",
           "account": "4000", "name": "Sales", "memo": "", "debit": 0, "credit": "100.00",
           "quantity": "2", "unit_price": "50"}
    row.update(over)
    return row


@pytest.mark.parametrize("field,value", [("unit_price", "n/a"), ("unit_price", "NaN"),
                                         ("quantity", "two"), ("quantity", "inf")])
def test_a_stored_line_value_that_is_no_number_shows_no_figure(field, value):
    html = to_xml(journal_table([_line(**{field: value})], items=True, currency="USD"))
    assert value.lower()[:3] not in html.lower()
    assert EMPTY in html
    assert "$100.00" in html


def test_a_stored_line_with_numbers_shows_them():
    html = to_xml(journal_table([_line()], items=True, currency="USD"))
    assert "$50.00" in html and ">2<" in html
