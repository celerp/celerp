"""A received e-invoice line books at the net the file states.

A received line's money crosses the import as the net the file states (BT-131),
never as a percentage re-derived against a gross and then recomputed by the share-bundle sanitizer
(_sanitize_bundle_doc rebuilds line_total from quantity x price less discount_pct). Oracle: after the
import door's own steps, EVERY booked line amount equals that line's BT-131, and the booked total equals
BT-115, for own exports whose discounted gross ends on half a minor unit and for a supplier file whose
stated allowance is not a whole percentage of the gross."""
from decimal import Decimal

import pytest

OWN = [("EUR", 0.5, 219.15, 33.33), ("JPY", 0.5, 263, 5), ("EUR", 3, 0.35, 12.5), ("BHD", 0.5, 1.001, 10)]


def _door(invoice):
    from celerp_docs.routes_share import einvoice_document
    return einvoice_document(invoice)


def _assert_as_stated(invoice, document):
    from celerp.services.money import document_line_amount
    booked = [document_line_amount(li, document["currency"]) for li in document["line_items"]][:len(invoice.lines)]
    stated = [line.net for line in invoice.lines]
    assert booked == stated, f"line nets booked {booked} stated {stated}"
    assert Decimal(str(document["total"])) == invoice.payable, f"total booked {document['total']} payable {invoice.payable}"


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("currency", "quantity", "price", "pct"), OWN)
def test_own_export_lines_import_at_the_stated_net(fmt, currency, quantity, price, pct):
    from celerp.exchange import cii, en16931, ubl
    from celerp_docs.doc_money import money_from_lines
    issued = money_from_lines({
        "doc_type": "invoice", "ref_id": "I1", "issue_date": "2026-11-01", "currency": currency, "status": "final",
        "company_name": "A", "contact_company_name": "B",
        "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
        "line_items": [{"description": "x", "quantity": quantity, "unit_price": price, "discount_pct": pct, "taxes": []},
                       {"description": "y", "quantity": 1, "unit_price": price, "discount_pct": 0, "taxes": []}]},
        currency)
    wire = {"ubl": ubl, "cii": cii}[fmt]
    invoice = wire.read(wire.write(en16931.exported(issued, "d1")))
    _assert_as_stated(invoice, _door(invoice))


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
def test_supplier_allowance_amount_books_as_stated(fmt):
    """A supplier states 0.5 x 219.15 = 109.575 less an allowance of 36.53: net 73.05 (not a whole percentage;
    the gross less the allowance re-derived as a percentage books 73.04)."""
    import dataclasses
    from celerp.exchange import cii, en16931, ubl
    from celerp_docs.doc_money import money_from_lines
    issued = money_from_lines({
        "doc_type": "invoice", "ref_id": "I2", "issue_date": "2026-11-01", "currency": "EUR", "status": "final",
        "company_name": "A", "contact_company_name": "B",
        "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
        "line_items": [{"description": "x", "quantity": 0.5, "unit_price": 219.15, "discount_pct": 0, "taxes": []}]}, "EUR")
    base = en16931.exported(issued, "d1")
    line = dataclasses.replace(base.lines[0], net=Decimal("73.05"), allowance=Decimal("36.53"))
    q = Decimal("73.05")
    invoice = dataclasses.replace(base, lines=(line,), line_total=q, tax_exclusive=q, total=q, payable=q,
                                  tax_subtotals=tuple(dataclasses.replace(s, taxable=q) for s in base.tax_subtotals))
    wire = {"ubl": ubl, "cii": cii}[fmt]
    invoice = wire.read(wire.write(invoice))
    _assert_as_stated(invoice, _door(invoice))
