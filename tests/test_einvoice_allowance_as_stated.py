"""A received EN 16931 file books each document allowance (BG-20) and charge (BG-21) in the VAT group (category and
rate) the file states it in, never one header discount the booking spreads again: a supplier may state an allowance
in any group, and no spread of ours reproduces the supplier's placement. Our own export of a tax-inclusive invoice
with a header discount is then a file our own import books at the issued money."""
from decimal import Decimal as D

import pytest

from celerp.exchange import cii, en16931, ubl
from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, Party, TaxSubtotal

import test_einvoice_own_export as own


def _supplier(lines, subs, allowances=(), charges=()):
    stated = (*(AllowanceCharge(False, D(a), c, D(r)) for a, c, r in allowances),
              *(AllowanceCharge(True, D(a), c, D(r)) for a, c, r in charges))
    line_total = sum(line.net for line in lines)
    allowed, charged = sum(D(a) for a, _, _ in allowances), sum(D(a) for a, _, _ in charges)
    tax = sum(sub.tax for sub in subs)
    exclusive = line_total - allowed + charged
    return Invoice(number="R1", issue_date="2026-11-01", type_code="380", currency="EUR", seller=Party("Sup", "X1"),
                   buyer=Party("Buy"), lines=tuple(lines), tax_subtotals=tuple(subs), line_total=line_total,
                   tax_exclusive=exclusive, tax_total=tax, total=exclusive + tax, payable=exclusive + tax,
                   allowance_total=allowed, charge_total=charged, allowances=stated)


def _line(n, net, category, rate):
    return Line(str(n), D(1), D(net), f"line {n}", category, D(rate), D(net))


def _rates(document) -> dict[str, tuple[D, D]]:
    """Each rate's taxable amount and tax over every tax entry the booked document holds (the bases a tax return
    reads, doc_tax_holders)."""
    from celerp.tax_regimes import doc_tax_holders, tax_entries

    out: dict[str, tuple[D, D]] = {}
    for _, taxes in doc_tax_holders(document):
        for tax in tax_entries(taxes):
            key = f"{D(str(tax.get('rate') or 0)).normalize():f}"
            base, amount = out.get(key, (D(0), D(0)))
            out[key] = (base + D(str(tax.get("base") or 0)), amount + D(str(tax.get("amount") or 0)))
    return {key: (base.quantize(D("0.01")), amount.quantize(D("0.01"))) for key, (base, amount) in out.items()}


def _booked(wire, invoice) -> dict:
    from celerp_docs.routes_share import einvoice_document

    en16931.check(invoice)  # the file is a valid EN 16931 invoice
    return einvoice_document(wire.read(wire.write(invoice)), {})


PLACED = {
    # Two S groups of 100.00; the supplier states a 10.00 allowance in the 21% group only.
    "an allowance in one of two groups": (
        _supplier([_line(1, "100.00", "S", 21), _line(2, "100.00", "S", 10)],
                  [TaxSubtotal("S", D(21), D("90.00"), D("18.90")), TaxSubtotal("S", D(10), D("100.00"), D("10.00"))],
                  allowances=[("10.00", "S", 21)]),
        {"21": (D("90.00"), D("18.90")), "10": (D("100.00"), D("10.00"))}, D("218.90")),
    # The same allowance stated in the 10% group, which our own spread would never put there alone.
    "an allowance in the other group": (
        _supplier([_line(1, "100.00", "S", 21), _line(2, "100.00", "S", 10)],
                  [TaxSubtotal("S", D(21), D("100.00"), D("21.00")), TaxSubtotal("S", D(10), D("90.00"), D("9.00"))],
                  allowances=[("10.00", "S", 10)]),
        {"21": (D("100.00"), D("21.00")), "10": (D("90.00"), D("9.00"))}, D("220.00")),
    # A charge in each of two rated groups, which a single shipping with one tax cannot carry.
    "a charge in each of two groups": (
        _supplier([_line(1, "100.00", "S", 21), _line(2, "100.00", "S", 10)],
                  [TaxSubtotal("S", D(21), D("110.00"), D("23.10")), TaxSubtotal("S", D(10), D("105.00"), D("10.50"))],
                  charges=[("10.00", "S", 21), ("5.00", "S", 10)]),
        {"21": (D("110.00"), D("23.10")), "10": (D("105.00"), D("10.50"))}, D("248.60")),
    # An allowance and a charge in the same group, beside a group with neither.
    "an allowance and a charge in one group": (
        _supplier([_line(1, "100.00", "S", 21), _line(2, "50.00", "S", 10)],
                  [TaxSubtotal("S", D(21), D("97.00"), D("20.37")), TaxSubtotal("S", D(10), D("50.00"), D("5.00"))],
                  allowances=[("5.00", "S", 21)], charges=[("2.00", "S", 21)]),
        {"21": (D("97.00"), D("20.37")), "10": (D("50.00"), D("5.00"))}, D("172.37")),
}


@pytest.mark.parametrize("wire", [ubl, cii], ids=["ubl", "cii"])
@pytest.mark.parametrize("case", list(PLACED))
def test_a_received_allowance_or_charge_books_in_the_group_the_file_states(wire, case):
    invoice, groups, total = PLACED[case]
    document = _booked(wire, invoice)
    assert D(str(document["total"])) == total
    assert D(str(document["tax"])) == invoice.tax_total
    assert _rates(document) == groups


@pytest.mark.parametrize("second", [(1, 22.5, "reduced", 10.0), (1, 15.0, "exempt", 0.0)], ids=["reduced", "exempt"])
def test_an_issued_inclusive_invoice_with_a_flat_discount_is_exported_and_booked_at_the_issued_money(second):
    """EUR, prices include tax, a flat discount of 1.00 over two VAT groups: issued, exported as UBL and CII, imported
    and booked at the issued total and tax."""
    first = (10, 250.0, "standard", 21.0) if second[2] == "reduced" else (1, 2994.0, "standard", 21.0)
    state = own._priced([own._line(*first), own._line(*second)], "EUR",
                        prices_include_tax=True, discount_type="flat", discount=1)
    assert state["line_items"][0]["taxes"][0]["inclusive"] is True
    assert own._round_trips(state) == []
