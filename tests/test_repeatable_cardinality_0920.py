"""METHOD grid (DIAGNOSIS-20261222-0920): the axes of a decision come from its contract's own
input space, not from the cells a finding cited. EN 16931 lets a received file repeat an
element the readers read (BG-27 line allowance 0..n; BT-110/BT-111 tax totals 1..2 in either
order); a valid file imports whatever the repetition or order. Each cell writes our own valid
file, repeats or reorders one element, and asserts the file still reads and checks at the
same figures."""
import re
from decimal import Decimal as D

import pytest

from celerp.exchange import cii, ubl
from celerp.exchange.en16931 import Invoice, Line, Party, TaxSubtotal, check

FMT = {"ubl": ubl, "cii": cii}
ALLOWANCE = {"ubl": r"<cac:AllowanceCharge>.*?</cac:AllowanceCharge>",
             "cii": r"<ram:SpecifiedTradeAllowanceCharge>.*?</ram:SpecifiedTradeAllowanceCharge>"}
TAX_TOTAL = {"ubl": (r"<cac:TaxTotal>.*?</cac:TaxTotal>",
                     '<cac:TaxTotal><cbc:TaxAmount currencyID="GBP">16.00</cbc:TaxAmount></cac:TaxTotal>'),
             "cii": (r"<ram:TaxTotalAmount[^>]*>[^<]*</ram:TaxTotalAmount>",
                     '<ram:TaxTotalAmount currencyID="GBP">16.00</ram:TaxTotalAmount>')}


def _invoice() -> Invoice:
    return Invoice(
        "SUP-1", "2026-10-05", "380", "EUR", Party("Proveedor Fixture SL", "ESB12345678"), Party("Buyer", None),
        (Line("1", D(1), D("90.00"), "Item", "S", D(21), D("100.00"), allowance=D("10.00")),),
        (TaxSubtotal("S", D(21), D("90.00"), D("18.90")),), D("90.00"), D("90.00"), D("18.90"), D("108.90"),
        D("108.90"), due_date="2026-11-04")


def _read(fmt, text):
    inv = FMT[fmt].read(text.encode())
    check(inv)
    return inv


@pytest.mark.parametrize("fmt", list(FMT))
@pytest.mark.parametrize("cell", ["line-allowance-x1", "line-allowance-x2", "tax-total-tax-currency-after",
                                  "tax-total-tax-currency-before"])
def test_a_valid_file_reads_whatever_its_repetition_and_order(fmt, cell):
    text = FMT[fmt].write(_invoice()).decode()
    if cell.startswith("line-allowance"):
        block = re.search(ALLOWANCE[fmt], text, re.S).group(0)
        if cell.endswith("x2"):
            text = text.replace(block, block.replace("10.00", "5.00") * 2, 1)
        assert _read(fmt, text).lines[0].allowance == D("10.00")
    else:
        pat, extra = TAX_TOTAL[fmt]
        own = re.search(pat, text, re.S).group(0)
        text = text.replace(own, own + extra if cell.endswith("after") else extra + own, 1)
        assert _read(fmt, text).tax_total == D("18.90")
