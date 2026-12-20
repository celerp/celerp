"""A received e-invoice is filed at the money its file states, or refused naming the term.

The import door (routes_share.einvoice_document) ends by holding the document it returns, the one the
booking stores, to the file: every line's net (BT-131), each rate's tax (BT-117), the tax total (BT-110)
and the total (BT-112, with the rounding amount BT-114 booked as its own line). Oracle: the file's own
terms. Shapes crossed here: a stated line net a minor unit from quantity x price less its allowance,
beside a group tax on the group's sum that differs from the sum of the per-line taxes, in a currency
with no minor unit and one with two; and an untaxed negative invoice, which the document cannot carry
(its money clamps a negative subtotal to a total of 0), so it is refused naming BT-112, never filed at 0.
"""
from decimal import Decimal as D

import pytest


def _parties():
    from celerp.exchange.en16931 import Party
    return Party("Supplier", "X1"), Party("Buyer")


def _combined(currency, scale, off_by_unit, group_tax):
    from celerp.exchange.en16931 import Invoice, Line, TaxSubtotal
    s = D(scale)
    # Line 1: 0.5 x 215 = 107.5, stated gross 108 (the supplier rounds half up), allowance 36, stated net 72
    # where the re-derived net is 71.5.
    l1 = (Line("1", D("0.5"), 72 * s, "a", "S", D("5.5"), 215 * s, allowance=36 * s) if off_by_unit
          else Line("1", D(1), 72 * s, "a", "S", D("5.5"), 108 * s, allowance=36 * s))
    l2 = Line("2", D(1), 100 * s, "b", "S", D("5.5"), 100 * s)
    net = 172 * s
    tax = (9 if group_tax else 10) * s  # 172 x 5.5% = 9.46, so 9 on the group; per line 3.96 -> 4 and 5.5 -> 6
    seller, buyer = _parties()
    return Invoice(number="SUP-R", issue_date="2026-11-01", type_code="380", currency=currency, seller=seller,
                   buyer=buyer, lines=(l1, l2), tax_subtotals=(TaxSubtotal("S", D("5.5"), net, tax),), line_total=net,
                   tax_exclusive=net, tax_total=tax, total=net + tax, payable=net + tax)


def _negative(extra):
    from celerp.exchange.en16931 import Invoice, Line, TaxSubtotal
    lines = [Line("1", D(-1), D("-45.00"), "returned goods", "Z", D(0), D("45.00"))]
    if extra:
        lines.append(Line("2", D(1), D("10.00"), "fee", "Z", D(0), D("10.00")))
    net = sum(line.net for line in lines)
    seller, buyer = _parties()
    return Invoice(number="SUP-N", issue_date="2026-11-01", type_code="380", currency="EUR", seller=seller,
                   buyer=buyer, lines=tuple(lines), tax_subtotals=(TaxSubtotal("Z", D(0), net, D(0)),), line_total=net,
                   tax_exclusive=net, tax_total=D(0), total=net, payable=net)


def _door(fmt, invoice):
    from celerp.exchange import cii, ubl
    from celerp_docs.routes_share import einvoice_document
    wire = {"ubl": ubl, "cii": cii}[fmt]
    parsed = wire.read(wire.write(invoice))
    return parsed, einvoice_document(parsed)


def _as_booked(invoice, document):
    """The returned document's figures against the file's, and the figures the booking stores (the
    returned document's money computed again, as received.book does) against the same terms."""
    from celerp_docs.doc_money import document_money
    again = document_money(document, document["line_items"], document["currency"], keep_unrated_tax=False)
    nets = [D(str(li["line_total"])) for li in document["line_items"]][:len(invoice.lines)]
    return {"BT-131": nets == [line.net for line in invoice.lines],
            "BT-110": D(str(document["tax"])) == invoice.tax_total,
            "BT-112": D(str(document["total"])) == invoice.total,
            "booked": (D(str(again["tax"])), D(str(again["total"]))) == (invoice.tax_total, invoice.total)}


SHAPES = [(off, grp) for off in (False, True) for grp in (False, True)]


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("currency", "scale"), [("JPY", "1"), ("EUR", "0.01")])
@pytest.mark.parametrize(("off_by_unit", "group_tax"), SHAPES, ids=["own", "group-tax", "net-off", "net-off+group-tax"])
def test_a_valid_file_is_filed_exactly_as_stated(fmt, currency, scale, off_by_unit, group_tax):
    invoice, document = _door(fmt, _combined(currency, scale, off_by_unit, group_tax))  # valid: never refused
    got = _as_booked(invoice, document)
    assert all(got.values()), (got, document["tax"], document["total"])


def _charged(currency, scale):
    from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, TaxSubtotal
    s = D(scale)
    # A line of 752 and a charge of 2038 at 7%: per item 52.64 -> 53 and 142.66 -> 143, on the group's sum
    # 2790 x 7% = 195.3 -> 195, so the stated tax the charge takes is not its rate of its whole amount.
    line, charge = 752 * s, 2038 * s
    net, tax = line + charge, 195 * s
    seller, buyer = _parties()
    return Invoice(number="SUP-C", issue_date="2026-11-01", type_code="380", currency=currency, seller=seller,
                   buyer=buyer, lines=(Line("1", D(1), line, "a", "S", D(7), line),),
                   tax_subtotals=(TaxSubtotal("S", D(7), net, tax),), line_total=line, tax_exclusive=net,
                   tax_total=tax, total=net + tax, payable=net + tax, charge_total=charge,
                   allowances=(AllowanceCharge(True, charge, "S", D(7)),))


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("currency", "scale"), [("JPY", "1"), ("EUR", "0.01")])
def test_a_charge_taking_part_of_a_group_tax_is_filed_whole_at_its_rate(fmt, currency, scale):
    """A document charge whose share of the group's stated tax is not its rate of its whole amount is
    still taxed whole at that rate: the filed document reads back as the file's one group (BT-116,
    BT-117), with no part of the charge moved to a 0% group."""
    invoice, document = _door(fmt, _charged(currency, scale))  # valid: never refused
    got = _as_booked(invoice, document)
    assert all(got.values()), (got, document["tax"], document["total"])


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("extra", [False, True], ids=["alone", "with-fee"])
def test_an_untaxed_negative_file_is_refused_naming_its_total_not_filed_at_zero(fmt, extra):
    from celerp.exchange import en16931
    with pytest.raises(en16931.Unreadable, match="BT-112") as refused:
        _door(fmt, _negative(extra))
    invoice = _negative(extra)
    assert str(invoice.total) in str(refused.value), refused.value


def test_the_read_back_of_a_stored_total_of_zero_is_zero():
    """from_document states the stored total, a stored 0 included; it falls back to the lines only
    when no total is stored."""
    from celerp.exchange.en16931 import _tax, from_document
    line = {"name": "returned goods", "quantity": -1.0, "unit_price": 45.0, "line_total": -45.0,
            "taxes": _tax("Z", D(0))}
    doc = {"doc_type": "invoice", "currency": "EUR", "line_items": [line], "tax": 0.0}
    assert from_document({**doc, "total": 0.0}).total == 0
    assert from_document(doc).total == D("-45.00")


@pytest.mark.parametrize(("term", "corrupt"), [
    ("BT-131", lambda doc, unit: (doc["line_items"][0].update(line_total=doc["line_items"][0]["line_total"] + unit),
                                  doc["line_items"][1].update(line_total=doc["line_items"][1]["line_total"] - unit))),
    ("BT-117", lambda doc, unit: doc["line_items"][0]["taxes"][0].update(
        amount=doc["line_items"][0]["taxes"][0]["amount"] + unit)),
    ("BT-112", lambda doc, unit: doc.update(total=doc["total"] + unit)),
    # A charge of one minor unit the file does not have: a charge group on the document's side only.
    ("BG-21", lambda doc, unit: doc.update(shipping=unit)),
    # The stored tax a minor unit off while every rate's tax agrees with the file.
    ("BT-110", lambda doc, unit: doc.update(tax=doc["tax"] + unit)),
], ids=["line-nets-shifted", "tax-off", "total-off", "charge-added", "tax-total-off"])
def test_the_exit_check_refuses_a_document_a_minor_unit_from_the_file(term, corrupt):
    """The exit check compares exactly: a returned document one minor unit from the file on any term
    is refused naming that term, even where the per-line tolerance of the recompute check allows it."""
    from celerp.exchange import en16931
    invoice, document = _door("ubl", _combined("EUR", "0.01", True, True))
    en16931.check_recomputed(invoice, document, booked=True)
    corrupt(document, 0.01)
    with pytest.raises(en16931.Unreadable, match=term):
        en16931.check_recomputed(invoice, document, booked=True)


def test_the_exit_check_refuses_a_document_allowance_a_minor_unit_from_the_file():
    """A document allowance one minor unit larger in the group the file states it in: that group's
    taxable amount stays inside its per-line tolerance and the stored tax is unchanged, so only the
    group's allowance compared to the file's exactly (BG-20) tells."""
    from celerp.exchange import en16931
    from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, TaxSubtotal
    seller, buyer = _parties()
    lines = (Line("1", D(1), D("60.00"), "a", "S", D(10), D("60.00")), Line("2", D(1), D("40.00"), "b", "S", D(10), D("40.00")))
    invoice = Invoice(number="SUP-A", issue_date="2026-11-01", type_code="380", currency="EUR", seller=seller,
                      buyer=buyer, lines=lines, tax_subtotals=(TaxSubtotal("S", D(10), D("90.00"), D("9.00")),),
                      line_total=D("100.00"), tax_exclusive=D("90.00"), tax_total=D("9.00"), total=D("99.00"),
                      payable=D("99.00"), allowance_total=D("10.00"), allowances=(AllowanceCharge(False, D("10.00"), "S", D(10)),))
    parsed, document = _door("ubl", invoice)
    en16931.check_recomputed(parsed, document, booked=True)
    entry = document["line_items"][len(invoice.lines)]
    assert entry["name"] == en16931.ALLOWANCE_LINE
    entry.update(unit_price=entry["unit_price"] - 0.01, line_total=entry["line_total"] - 0.01)
    with pytest.raises(en16931.Unreadable, match="BG-20 is 10.00 .* as 10.01"):
        en16931.check_recomputed(parsed, document, booked=True)


def test_an_own_document_stored_at_a_total_its_lines_do_not_reach_is_refused_at_export_naming_its_total():
    """An own invoice whose negative subtotal the document money stores as a total of 0 is never sent
    at another total: the export reads the stored 0 (from_document) and refuses it naming BT-112."""
    from celerp.exchange.en16931 import Unexportable, _tax, exported
    line = {"name": "returned goods", "quantity": -1.0, "unit_price": 45.0, "line_total": -45.0,
            "taxes": _tax("Z", D(0))}
    doc = {"doc_type": "invoice", "ref_id": "INV-1", "issue_date": "2026-11-01", "currency": "EUR",
           "company_name": "Seller", "contact_company_name": "Buyer", "line_items": [line], "tax": 0.0,
           "total": 0.0}
    with pytest.raises(Unexportable) as refused:
        exported(doc, "d1")
    assert "BT-112" in str(refused.value.params), refused.value.params


def test_a_received_document_books_no_code_that_would_change_its_figures(monkeypatch):
    """The door files each tax as the supplier declared it, with no company code; booking picks the
    code (received.classified) only while the document still computes the figures it was received
    with: a code that would book a line at another rate leaves that tax uncoded, the figures the
    file's, and the received document itself unchanged."""
    import copy

    from celerp import tax_regimes
    from celerp_docs.received import classified
    invoice, document = _door("ubl", _combined("EUR", "0.01", True, True))
    assert all(not tax.get("code_id") for li in document["line_items"] for tax in li["taxes"])
    received = copy.deepcopy(document)

    def at(rate):
        return lambda code, day, side: {"code": "IVA", "code_id": "c1", "rate": rate, "category": "standard",
                                        "order": 0, "is_compound": False, "amount": 0}

    monkeypatch.setattr(tax_regimes, "matching_tax", lambda *a, **k: {"id": "c1"})
    monkeypatch.setattr(tax_regimes, "line_tax", at(5.5))
    taken = classified(document, {})
    assert {tax.get("code_id") for li in taken["line_items"] for tax in li["taxes"]} == {"c1"}
    monkeypatch.setattr(tax_regimes, "line_tax", at(10.0))
    held = classified(document, {})
    assert held == document == received


@pytest.mark.parametrize("compound", [False, True], ids=["simple", "compound"])
def test_a_received_tax_takes_its_code_exactly_when_the_code_charges_the_same_figures(monkeypatch, compound):
    """Booking takes the matched purchase code for a declared tax exactly when the code charges that
    tax with the figures the file states; whether the code compounds never decides it. The 5.5% code
    comes second in order. On the line that holds the 5.5% tax alone there is nothing before it to
    compound on, so the code is taken either way. On a line holding a 10% tax before it, a compound
    code would charge 5.5% of 1.00 + 0.10 = 0.0605, so 0.06 where the file states 0.05: that tax
    stays uncoded, while a simple code charges 0.05 and is taken."""
    import copy

    from celerp import tax_regimes
    from celerp_docs.received import classified
    _invoice, document = _door("ubl", _combined("EUR", "0.01", True, True))
    first, second = document["line_items"][:2]
    assert [len(li["taxes"]) for li in (first, second)] == [1, 1] and D(str(second["line_total"])) == D("1.00")
    second["taxes"] = [{"code": "X", "rate": 10.0, "order": 0}, {**second["taxes"][0], "order": 0}]
    received = copy.deepcopy(document)
    monkeypatch.setattr(tax_regimes, "matching_tax",
                        lambda codes, name, rate, *a, **k: {"id": "c1"} if rate == 5.5 else None)
    monkeypatch.setattr(tax_regimes, "line_tax", lambda code, day, side: {
        "code": "IVA", "code_id": "c1", "rate": 5.5, "category": "standard", "order": 1,
        "is_compound": compound, "amount": 0})
    booked = classified(document, {})
    lines = booked["line_items"]
    assert [tax.get("code_id") for tax in lines[0]["taxes"]] == ["c1"]
    assert [tax.get("code_id") for tax in lines[1]["taxes"]] == [None, None if compound else "c1"]
    assert document == received

def test_the_exit_check_reads_the_bases_of_every_tax_list_the_document_holds():
    """The taxable amount a rate's stored tax entries record is read over every tax list the document
    holds (tax_regimes.doc_tax_lists: each line's, the shipping's and the document's), the lists a tax
    return reads: a document tax at a stated rate adds its base there, so a returned document carrying
    one is refused naming that rate's taxable amount (BT-116), not filed with a base the file never states."""
    from celerp.exchange import en16931
    invoice, document = _door("ubl", _combined("EUR", "0.01", True, True))
    en16931.check_recomputed(invoice, document, booked=True)
    document["doc_taxes"] = [{"code": "S", "rate": 5.5, "category": "standard", "base": 50.0, "amount": 0.0}]
    with pytest.raises(en16931.Unreadable, match="BT-116"):
        en16931.check_recomputed(invoice, document, booked=True)
