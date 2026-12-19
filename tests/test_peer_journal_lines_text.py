"""A peer journal notice names each line's amount at the books currency's own precision."""
from __future__ import annotations

import pytest

from celerp.services.peer_journals import _lines_text

_NAMES = {"6500": "Audit fees", "6200": "6200"}


@pytest.mark.parametrize("currency,amount,shown", [
    ("USD", "125", "125.00"), ("JPY", "1", "1"), ("BHD", "1.125", "1.125"), ("BHD", "1", "1.000")])
def test_each_line_reads_at_its_currency_precision(currency, amount, shown):
    lines = [{"account": "6500", "debit": amount, "credit": 0},
             {"account": "6200", "debit": 0, "credit": amount}]
    assert _lines_text(lines, _NAMES, currency) == f"6500 Audit fees Dr {shown}; 6200 Cr {shown}"
