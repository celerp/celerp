"""A received e-invoice's amount due (BT-115) is BT-112 - BT-113 + BT-114 exactly, else the import refuses it
naming the term and both amounts. The three terms are the file's own and nothing is recomputed from them, so the
one-minor-unit-per-line slack of the BG-22 totals does not apply: a file asking one cent more than its total, with
no paid or rounding amount, would otherwise book a bill owing the total, not what the supplier asks.
Driven through the import door's own steps (routes_share.einvoice_document), both syntaxes."""
from decimal import Decimal as D

import pytest


def _invoice(lines: int, over: str = "0", prepaid: str = "0", rounding: str = "0"):
    from celerp.exchange.en16931 import Invoice, Line, Party, TaxSubtotal
    net = D("100.00") * lines
    tax = net * D("0.20")
    return Invoice(
        number="SUP-115", issue_date="2026-11-01", type_code="380", currency="EUR", seller=Party("Supplier", "X1"),
        buyer=Party("Buyer"),
        lines=tuple(Line(id=str(n), quantity=D(1), net=D("100.00"), name=f"item {n}", category="S", rate=D(20),
                         price=D("100.00")) for n in range(1, lines + 1)),
        tax_subtotals=(TaxSubtotal("S", D(20), net, tax),), line_total=net, tax_exclusive=net, tax_total=tax,
        total=net + tax, prepaid=D(prepaid), rounding=D(rounding),
        payable=net + tax - D(prepaid) + D(rounding) + D(over))


def _door(fmt, invoice):
    from celerp.exchange import cii, ubl
    from celerp_docs.routes_share import einvoice_document
    wire = {"ubl": ubl, "cii": cii}[fmt]
    invoice = wire.read(wire.write(invoice))
    return invoice, einvoice_document(invoice, {})


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("lines", "over", "prepaid", "rounding"),
                         [(2, "0.01", "0", "0"), (30, "0.30", "0", "0"), (2, "-0.01", "0", "0"),
                          (3, "0.01", "50.00", "0.02")])
def test_amount_due_off_its_formula_is_refused(fmt, lines, over, prepaid, rounding):
    from celerp.exchange import en16931
    invoice = _invoice(lines, over, prepaid, rounding)
    with pytest.raises(en16931.Unreadable) as refused:
        _door(fmt, invoice)
    params = refused.value.refusal["params"]
    expected = invoice.total - D(prepaid) + D(rounding)
    assert (params["term"], D(params["stated"]), D(params["computed"])) == ("BT-115", invoice.payable, expected)


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("prepaid", "rounding"), [("0", "0"), ("50.00", "0"), ("0", "-0.02"), ("50.00", "0.03")])
def test_amount_due_on_its_formula_books(fmt, prepaid, rounding):
    """The same file with BT-115 on its formula imports, a stated rounding amount booked as its own line and a
    stated paid amount kept but never booked, so the bill owes BT-112 + BT-114."""
    from celerp.exchange.en16931 import ROUNDING_LINE
    invoice, document = _door(fmt, _invoice(2, prepaid=prepaid, rounding=rounding))
    assert D(str(document["total"])) == invoice.total + D(rounding)
    assert [li.get("name") for li in document["line_items"]].count(ROUNDING_LINE) == (1 if D(rounding) else 0)
