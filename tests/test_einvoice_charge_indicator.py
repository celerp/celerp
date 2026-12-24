# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A document allowance or charge (BG-20, BG-21) is told apart by its ChargeIndicator, an
xsd:boolean: "true" or "1" is a charge and "false" or "0" an allowance, in UBL and CII alike. Any
other value, or none, is refused naming the indicator: a charge is never read as an allowance."""
from __future__ import annotations

import re
from decimal import Decimal

import pytest

from test_einvoice_category_conservation import _invoice, _written

_INVOICE = _invoice((("100.00", "S", 21),), charges=(("10.00", "S", 21),), allowances=(("5.00", "S", 21),))
# The indicator's text in each element the writer states (prefix-agnostic, UBL and CII).
_INDICATOR = re.compile(r"(ChargeIndicator>(?:<\w+:Indicator>)?)(true|false)(</)")


def _stating(fmt: str, charge: str, allowance: str) -> bytes:
    text = _written(fmt, _INVOICE).decode()
    swapped, n = _INDICATOR.subn(lambda m: m[1] + (charge if m[2] == "true" else allowance) + m[3], text)
    assert n == 2, text
    return swapped.encode()


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("charge,allowance", [("true", "false"), ("1", "0"), ("1", "false"), (" true ", " 0 ")])
def test_an_indicator_reads_as_its_xsd_boolean(fmt, charge, allowance):
    from celerp.exchange import read

    invoice = read(_stating(fmt, charge, allowance))
    assert sorted((a.charge, a.amount) for a in invoice.allowances) == [(False, Decimal("5.00")), (True, Decimal("10.00"))]
    assert (invoice.charge_total, invoice.allowance_total) == (Decimal("10.00"), Decimal("5.00"))


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("value", ["yes", "TRUE", "2", ""])
def test_an_indicator_that_is_no_xsd_boolean_is_refused(fmt, value):
    from celerp.exchange import read
    from celerp.exchange.en16931 import Unreadable

    with pytest.raises(Unreadable) as refused:
        read(_stating(fmt, value, "false"))
    expected = "exchange.unreadable.missing" if not value else "exchange.unreadable.not_indicator"
    assert refused.value.refusal["message_key"] == expected
    assert refused.value.refusal["params"]["term"] == "ChargeIndicator"
