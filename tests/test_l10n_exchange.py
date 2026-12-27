# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""EN 16931 exchange: an issued invoice or credit note downloads as UBL and CII built from one
model, a profile serializer adds its rules over the UBL writer, and a received UBL or CII file is
read safely, checked term by term, filed under Received and booked as a bill or debit note that
keeps the file as its original."""
from __future__ import annotations

import re
from decimal import Decimal

import pytest

from celerp.exchange.en16931 import ALLOWANCE_LINE
from l10n_b_support import pdf_text, ui, zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import company, contact, doc, finalized, get, line, ok, patch_doc
from test_l10n_document_output import _language_contact
from test_migration_lifecycle import _member_token

_NS = ('xmlns="urn:oasis:names:specification:ubl:schema:xsd:{root}-2" '
       'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
       'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"')


def _amount(tag: str, value) -> str:
    return f'<cbc:{tag} currencyID="EUR">{value}</cbc:{tag}>'


def _category(tag: str, rate) -> str:
    return (f"<cac:{tag}><cbc:ID>S</cbc:ID><cbc:Percent>{rate}</cbc:Percent>"
            f"<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:{tag}>")


def _allowance(charge: bool, value, rate=None) -> str:
    category = _category("TaxCategory", rate) if rate is not None else ""
    return (f"<cac:AllowanceCharge><cbc:ChargeIndicator>{'true' if charge else 'false'}</cbc:ChargeIndicator>"
            f"{_amount('Amount', value)}{category}</cac:AllowanceCharge>")


def ubl(*, root: str = "Invoice", lines: tuple = ((2, "50.00", "Consulting", 21),), allowance="0.00",
        charge="0.00", paid="0.00", line_allowance: str | None = None, line_charge: str | None = None,
        base_quantity=1, charges: tuple = (), **terms) -> bytes:
    """A UBL Invoice or CreditNote a supplier sent, its totals computed from ``lines``
    (quantity, price per ``base_quantity`` units, name, VAT rate) and every term overridable by
    its business term id (``BT_1="..."``). Document allowances and charges carry the first line's
    VAT category; ``charges`` adds document charges (amount, VAT rate) each at its own rate."""
    q = Decimal("0.01")
    nets, by_rate = [], {}
    for qty, price, _name, rate in lines:
        net = (Decimal(str(qty)) * Decimal(price) / Decimal(str(base_quantity))).quantize(q)
        if line_allowance is not None:
            net -= Decimal(line_allowance)
        nets.append(net)
        by_rate[rate] = by_rate.get(rate, Decimal(0)) + net
    bt106 = sum(nets, Decimal(0))
    bt109 = bt106 - Decimal(allowance) + Decimal(charge)
    first_rate = lines[0][3]
    by_rate[first_rate] += Decimal(charge) - Decimal(allowance)
    for value, rate in charges:
        by_rate[rate] = by_rate.get(rate, Decimal(0)) + Decimal(value)
    charge = str(Decimal(charge) + sum((Decimal(value) for value, _ in charges), Decimal(0)))
    bt109 = bt106 - Decimal(allowance) + Decimal(charge)
    taxes = {r: (v * Decimal(str(r)) / 100).quantize(q) for r, v in by_rate.items()}
    bt110 = sum(taxes.values(), Decimal(0))
    t = {"BT_1": "SUP-1001", "BT_2": "2026-10-05", "BT_9": "2026-11-04",
         "BT_3": "381" if root == "CreditNote" else "380", "BT_5": "EUR", "BT_27": "Proveedor Fixture SL",
         "BT_31": "ESB12345678", "BT_44": "Buyer", "BT_106": bt106, "BT_107": allowance,
         "BT_108": charge, "BT_109": bt109, "BT_110": bt110, "BT_112": bt109 + bt110, "BT_113": paid,
         "BT_114": "0.00", "BT_115": bt109 + bt110 - Decimal(paid)}
    t.update(terms)
    kind = "CreditNote" if root == "CreditNote" else "Invoice"
    quantity_tag = "CreditedQuantity" if kind == "CreditNote" else "InvoicedQuantity"
    subtotals = "".join(
        f"<cac:TaxSubtotal>{_amount('TaxableAmount', terms.get('BT_116', by_rate[r]))}"
        f"{_amount('TaxAmount', terms.get('BT_117', taxes[r]))}{_category('TaxCategory', r)}</cac:TaxSubtotal>"
        for r in by_rate)
    body = "".join(
        f"<cac:{kind}Line><cbc:ID>{n}</cbc:ID>"
        f'<cbc:{quantity_tag} unitCode="C62">{terms.get("BT_129", qty)}</cbc:{quantity_tag}>'
        f"{_amount('LineExtensionAmount', terms.get('BT_131', nets[n - 1]))}"
        f"{_allowance(False, line_allowance) if line_allowance is not None else ''}"
        f"{_allowance(True, line_charge) if line_charge is not None else ''}"
        f"<cac:Item><cbc:Name>{terms.get('BT_153', name)}</cbc:Name>"
        f"{_category('ClassifiedTaxCategory', terms.get('BT_152', rate))}</cac:Item>"
        f"<cac:Price>{_amount('PriceAmount', price)}"
        f'<cbc:BaseQuantity unitCode="C62">{base_quantity}</cbc:BaseQuantity></cac:Price></cac:{kind}Line>'
        for n, (qty, price, name, rate) in enumerate(lines, 1))
    party = "<cac:{0}><cac:Party>{1}<cac:PartyLegalEntity><cbc:RegistrationName>{2}</cbc:RegistrationName>" \
            "</cac:PartyLegalEntity></cac:Party></cac:{0}>"
    seller_id = f"<cac:PartyIdentification><cbc:ID>{t['BT_31']}</cbc:ID></cac:PartyIdentification>" \
        if t["BT_31"] is not None else ""
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><{root} {_NS.format(root=root)}>'
           "<cbc:CustomizationID>urn:cen.eu:en16931:2017</cbc:CustomizationID>"
           f"<cbc:ID>{t['BT_1']}</cbc:ID><cbc:IssueDate>{t['BT_2']}</cbc:IssueDate>"
           + (f"<cbc:DueDate>{t['BT_9']}</cbc:DueDate>" if kind == "Invoice" else "")
           + f"<cbc:{kind}TypeCode>{t['BT_3']}</cbc:{kind}TypeCode>"
           f"<cbc:DocumentCurrencyCode>{t['BT_5']}</cbc:DocumentCurrencyCode>"
           + party.format("AccountingSupplierParty", seller_id, t["BT_27"])
           + party.format("AccountingCustomerParty", "", t["BT_44"])
           + (_allowance(False, allowance, first_rate) if allowance != "0.00" else "")
           + (_allowance(True, str(Decimal(charge) - sum((Decimal(v) for v, _ in charges), Decimal(0))), first_rate)
              if Decimal(charge) != sum((Decimal(v) for v, _ in charges), Decimal(0)) else "")
           + "".join(_allowance(True, value, rate) for value, rate in charges)
           + f"<cac:TaxTotal>{_amount('TaxAmount', t['BT_110'])}{subtotals}</cac:TaxTotal>"
           "<cac:LegalMonetaryTotal>"
           f"{_amount('LineExtensionAmount', t['BT_106'])}{_amount('TaxExclusiveAmount', t['BT_109'])}"
           f"{_amount('TaxInclusiveAmount', t['BT_112'])}{_amount('AllowanceTotalAmount', t['BT_107'])}"
           f"{_amount('ChargeTotalAmount', t['BT_108'])}{_amount('PrepaidAmount', t['BT_113'])}"
           f"{_amount('PayableRoundingAmount', t['BT_114'])}{_amount('PayableAmount', t['BT_115'])}"
           f"</cac:LegalMonetaryTotal>{body}</{root}>")
    return xml.encode()


async def _import(client, auth, data: bytes, name: str = "invoice.xml"):
    return await client.post("/docs/import-einvoice", headers=auth["headers"], follow_redirects=False,
                             files={"file": (name, data, "application/xml")})


def _refused_with_keyed_reason(r) -> str:
    """A 422 import refusal whose reason is a catalog message (with any nested message in it),
    so every part of it reads in the reader's language; returns the reason's key."""
    from ui.i18n import t

    assert r.status_code == 422, r.text
    reason = r.json()["detail"]["params"]["reason"]
    stack = [reason]
    while stack:
        part = stack.pop()
        assert isinstance(part, dict) and part["message_key"].startswith("exchange.unreadable."), r.text
        assert t(part["message_key"], "en") != part["message_key"], part["message_key"]
        stack.extend(v for v in part.get("params", {}).values() if isinstance(v, dict))
    return reason["message_key"]


async def _imported(client, auth, data: bytes) -> str:
    r = await _import(client, auth, data)
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith("/docs/received/rcv:")
    return r.headers["location"].rsplit("/", 1)[-1]


async def _received(client, auth) -> list[dict]:
    return ok(await client.get("/docs/received", headers=auth["headers"]))["items"]


async def _book(client, auth, rid: str) -> dict:
    r = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return await get(client, auth, r.json()["id"])


def _original(draft: dict) -> dict:
    found = [f for f in draft.get("files") or [] if f.get("document_tag") == "original"]
    assert len(found) == 1, draft.get("files")
    return found[0]


async def _download(client, auth, doc_id: str, fmt: str, **params):
    return await client.get(f"/docs/{doc_id}/{fmt}", headers=auth["headers"], params=params)


async def test_viewer_document_language_print_and_ubl(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", "es")
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21")],
                                                  contact_id=cid))
    viewer = {"Authorization": "Bearer " + await _member_token(session, auth["company_id"], "viewer",
                                                                "viewer-l10n@example.com")}
    printed = await ui(auth, "GET", f"/docs/{inv['id']}/print", headers=viewer)
    assert printed.status_code == 200 and "Factura" in printed.text, printed.text
    pdf = await client.get(f"/docs/{inv['id']}/pdf", headers=viewer)
    assert pdf.status_code == 200 and "Factura" in pdf_text(pdf.content)
    r = await client.get(f"/docs/{inv['id']}/ubl", headers=viewer)
    assert r.status_code == 200 and r.content.startswith(b"<?xml"), r.text
    assert inv["ref_id"].encode() in r.content

    # Every edit route stays closed to a viewer.
    for r in (await client.patch(f"/docs/{inv['id']}", headers=viewer, json={"fields_changed": {}}),
              await client.post("/docs", headers=viewer, json={"doc_type": "invoice", "line_items": []}),
              await client.post(f"/docs/{inv['id']}/void", headers=viewer, json={}),
              await client.post("/docs/import-einvoice", headers=viewer,
                                files={"file": ("invoice.xml", ubl(), "application/xml")})):
        assert r.status_code == 403, r.text


async def test_ubl_cii_roundtrip_en16931(client, session, zz_modules):
    from celerp.exchange import cii
    from celerp.exchange import ubl as ubl_io

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    for doc_type, type_code, root in (("invoice", "380", b"<Invoice"), ("credit_note", "381", b"<CreditNote")):
        issued = await finalized(client, auth, await doc(client, auth, doc_type,
                                                         [line(100.0, quantity=3), line(25.5)], contact_id=cid))
        u = await _download(client, auth, issued["id"], "ubl")
        c = await _download(client, auth, issued["id"], "cii")
        assert u.status_code == 200 and c.status_code == 200, (u.text, c.text)
        assert root in u.content and b"CrossIndustryInvoice" in c.content
        model = ubl_io.read(u.content)
        assert cii.read(c.content) == model
        assert ubl_io.read(ubl_io.write(model)) == model and cii.read(cii.write(model)) == model
        assert model.number == issued["ref_id"] and model.type_code == type_code
        assert model.currency == "USD" and model.total == Decimal(str(issued["total"]))
        assert len(model.lines) == 2

    # A profile serializer adds its rules over the UBL writer.
    r = await _download(client, auth, issued["id"], "ubl", profile="zz-peppol")
    assert r.status_code == 200 and b"urn:zz:peppol:3.0" in r.content, r.text
    r = await _download(client, auth, issued["id"], "ubl", profile="nobody")
    assert r.status_code == 422 and "nobody" in r.text, r.text

    # S8 refusals: a draft, a type the exchange does not carry, another company's document.
    draft = await doc(client, auth, "invoice", [line(10.0)], contact_id=cid)
    for fmt in ("ubl", "cii"):
        r = await _download(client, auth, draft, fmt)
        assert r.status_code == 409 and "Issue the invoice first" in r.text, r.text
    order = await doc(client, auth, "purchase_order", [line(10.0)])
    r = await _download(client, auth, order, "ubl")
    assert r.status_code == 409 and "purchase order" in r.text.lower().replace("_", " "), r.text
    other = await company(session, "USD")
    r = await _download(client, other, issued["id"], "ubl")
    assert r.status_code == 404, r.text


def test_allowances_and_charges_survive_both_writers():
    from celerp.exchange import cii
    from celerp.exchange import ubl as ubl_io

    model = ubl_io.read(ubl(line_allowance="10.00", allowance="5.00", charge="7.00"))
    assert model.lines[0].allowance == Decimal("10.00")
    assert sorted((a.charge, a.amount) for a in model.allowances) == [
        (False, Decimal("5.00")), (True, Decimal("7.00"))]
    assert cii.read(cii.write(model)) == model and ubl_io.read(ubl_io.write(model)) == model


def test_cii_missing_a_required_group_is_refused_naming_it():
    from celerp.exchange import cii
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import Unreadable

    data = cii.write(ubl_io.read(ubl()))
    for term, tag in (("BT-1", b"rsm:ExchangedDocument"), ("BT-1", b"rsm:SupplyChainTradeTransaction"),
                      ("BG-25", b"ram:IncludedSupplyChainTradeLineItem"),
                      ("BG-22", b"ram:SpecifiedTradeSettlementHeaderMonetarySummation")):
        cut, n = re.subn(b"<" + tag + b">.*?</" + tag + b">", b"", data, flags=re.S)
        assert n
        with pytest.raises(Unreadable, match=f"{term} is missing"):
            cii.read(cut)


def test_self_assessed_tax_exports_with_no_rate_or_amount():
    from celerp.exchange.en16931 import _vat

    assert _vat([{"category": "reverse_charge", "rate": 21, "amount": "21.00"}], Decimal(100), round) == ("AE", 0, 0, 1)
    assert _vat([{"category": "standard", "rate": 21, "amount": "21.00"}], Decimal(100), round) == (
        "S", 21, Decimal("21.00"), 1)


def test_a_line_with_only_a_withholding_exports_as_untaxed():
    """A withholding is no VAT: a line carrying only one exports in the untaxed category at 0%,
    as a line with no tax does."""
    from celerp.exchange.en16931 import _vat

    for category in ("withholding", "perception"):
        held = [{"category": category, "rate": 3, "amount": "3.00"}]
        assert _vat(held, Decimal(100), round) == ("Z", 0, 0, 1)
        assert _vat(held, Decimal(100), round, "O") == ("O", 0, 0, 1)


def test_every_charged_tax_of_a_line_and_the_shipping_exports():
    """GST 5% and PST 7% on one line (a withholding beside them) and on the shipping: the line's
    VAT group is their combined 12%, so the breakdown adds up to the document's tax (BR-CO-14), the
    file passes the checks our own import applies and reads back to the same model."""
    from celerp.exchange import cii, ubl
    from celerp.exchange.en16931 import check, exported

    gst, pst = {"code": "GST", "rate": 5, "category": "standard"}, {"code": "PST", "rate": 7, "category": "standard"}
    wht = {"code": "WHT", "rate": 3, "amount": "3.00", "category": "withholding"}
    doc = {"doc_type": "invoice", "currency": "CAD", "ref_id": "I1", "issue_date": "2026-10-01", "status": "final",
           "company_name": "Seller", "contact_company_name": "Buyer",
           "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
           "subtotal": 100, "tax": "13.20", "total": "123.20", "withheld": "3.00", "shipping": 10,
           "shipping_taxes": [{**gst, "amount": "0.50"}, {**pst, "amount": "0.70"}],
           "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                           "taxes": [{**gst, "amount": "5.00"}, wht, {**pst, "amount": "7.00"}]}]}
    inv = exported(doc, "d1")
    assert {(s.category, s.rate): (s.taxable, s.tax) for s in inv.tax_subtotals} == {
        ("S", Decimal(12)): (Decimal(110), Decimal("13.20"))}
    assert inv.lines[0].rate == 12 and sum(s.tax for s in inv.tax_subtotals) == inv.tax_total
    check(inv)
    assert ubl.read(ubl.write(inv)) == inv and cii.read(cii.write(inv)) == inv


@pytest.mark.parametrize("second", [
    {"code": "PST", "rate": 7, "amount": "3.50", "category": "standard", "base_fraction": 0.5},
    {"code": "EX", "rate": 7, "amount": "7.00", "category": "exempt"},
])
def test_line_taxes_no_single_vat_group_states_are_refused(second):
    """Charged taxes on one line that EN 16931 cannot state as one VAT group (another share of the
    amount, another category) are refused naming the line, never exported as the first tax only."""
    from celerp.exchange.en16931 import Unexportable, exported

    doc = {"doc_type": "invoice", "currency": "CAD", "ref_id": "I1", "issue_date": "2026-10-01", "tax": "12.00",
           "total": "112.00", "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                                              "taxes": [{"code": "GST", "rate": 5, "amount": "5.00", "category": "standard"}, second]}]}
    with pytest.raises(Unexportable) as refused:
        exported(doc, "d1")
    assert refused.value.key == "err_line_taxes" and refused.value.params == {"doc_id": "d1", "line": 1}


def _equal_lines_at_7(price: float, inclusive: bool, count: int = 3) -> dict:
    """An invoice of ``count`` equal lines at 7%, each line's tax the amount the app computes for it
    (compute_tax_amounts), so the group's tax is that many taxes rounded one by one."""
    from celerp.localization.taxcodes import LineTaxSnapshot
    from celerp_docs.taxes import compute_tax_amounts

    snapshot = LineTaxSnapshot(code="VAT7", rate=7.0, inclusive=inclusive, category="standard")
    tax = compute_tax_amounts([snapshot], price, "EUR", inclusive=inclusive)[0].model_dump()
    gross = price if inclusive else price + tax["amount"]
    return {"doc_type": "invoice", "ref_id": "INV-1", "issue_date": "2026-11-01", "currency": "EUR",
            "company_name": "A", "contact_company_name": "B",
            "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
            "tax": round(count * tax["amount"], 2),
            "total": round(count * gross, 2),
            "line_items": [{"description": "x", "quantity": 1, "unit_price": price, "taxes": [dict(tax)]}
                           for _ in range(count)]}


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize(("price", "inclusive", "tax", "rate_of_base"), [
    (1.07, False, "0.21", "0.2247"),  # 0.07 a line; 7% of 3.21 rounds to 0.22
    (1.91, True, "0.36", "0.3759"),  # 0.12 a line; 7% of 5.37 rounds to 0.38
])
def test_own_export_of_lines_taxed_one_by_one_passes_own_import_check(fmt, price, inclusive, tax, rate_of_base):
    """An invoice whose lines are each taxed and rounded on their own states a group tax that is
    not the rounded rate of the group's taxable amount (BR-CO-17 allows for that rounding). The
    file states the tax and total the document booked, and Celerp's own import check reads it."""
    from celerp.exchange import cii, ubl
    from celerp.exchange.en16931 import check, exported

    doc = _equal_lines_at_7(price, inclusive)
    invoice = exported(doc, "d1")
    (group,) = invoice.tax_subtotals
    assert (group.tax, invoice.tax_total, invoice.total) == (Decimal(tax), Decimal(tax), Decimal(str(doc["total"])))
    assert group.taxable * 7 / 100 == Decimal(rate_of_base)
    wire = {"ubl": ubl, "cii": cii}[fmt]
    read = wire.read(wire.write(invoice))
    check(read)
    assert (read.tax_total, read.total) == (invoice.tax_total, invoice.total)


def test_a_group_tax_is_read_within_a_minor_unit_for_each_amount_of_the_group_and_refused_beyond():
    """A received file's group tax may differ from the rate of its taxable amount by one minor unit
    for each line, allowance and charge of the group, never by more, and another group's lines do
    not widen it."""
    from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, Party, TaxSubtotal, Unreadable, check

    d = Decimal

    def invoice(tax_7: str, charge: bool = False) -> Invoice:
        lines = tuple(Line(str(n), d(1), d("1.07"), "x", "S", d(7), d("1.07")) for n in (1, 2, 3))
        other = tuple(Line(str(n), d(1), d("10.00"), "y", "Z", d(0), d("10.00")) for n in (4, 5, 6))
        charges = (AllowanceCharge(True, d("1.07"), "S", d(7)),) if charge else ()
        base = d("3.21") + (d("1.07") if charge else 0)
        net, tax = d("33.21") + (d("1.07") if charge else 0), d(tax_7)
        return Invoice("SUP-1", "2026-11-01", "380", "EUR", Party("Supplier", None), Party("Buyer", None), lines + other,
                       (TaxSubtotal("S", d(7), base, tax), TaxSubtotal("Z", d(0), d("30.00"), d(0))),
                       d("33.21"), net, tax, net + tax, net + tax, charge_total=net - d("33.21"), allowances=charges)

    check(invoice("0.21"))  # 7% of 3.21 is 0.2247: three lines of 0.07
    check(invoice("0.25"))
    with pytest.raises(Unreadable, match="BT-117"):
        check(invoice("0.26"))  # 0.0353 off with three amounts in the group
    with pytest.raises(Unreadable, match="BT-117"):
        check(invoice("0.19"))
    check(invoice("0.26", charge=True))  # 7% of 4.28 is 0.2996; four amounts in the group
    with pytest.raises(Unreadable, match="BT-117"):
        check(invoice("0.35", charge=True))


def test_a_group_tax_a_whole_currency_unit_from_its_rate_is_refused_on_import_and_export():
    """BR-CO-17 allows a group's tax to differ from the rounded rate of its taxable amount by less
    than one whole currency unit, however many lines the group has. 204 lines of 1.07 at 7% book
    14.28 against 15.28 and are 1.00 off: the import check refuses the file naming BT-117, and the
    export refuses the document with the way on. 203 lines, 0.99 off, are read and exported."""
    from celerp.exchange import ubl
    from celerp.exchange.en16931 import Unexportable, Unreadable, check, exported, from_document

    within = exported(_equal_lines_at_7(1.07, False, 203), "d1")
    assert (within.tax_total, within.tax_subtotals[0].taxable) == (Decimal("14.21"), Decimal("217.21"))
    check(ubl.read(ubl.write(within)))

    doc = _equal_lines_at_7(1.07, False, 204)
    received = ubl.read(ubl.write(from_document(doc)))
    assert (received.tax_total, received.tax_subtotals[0].taxable) == (Decimal("14.28"), Decimal("218.28"))
    with pytest.raises(Unreadable, match=r"BT-117 is 14\.28 but 7\.0% of BT-116 is 15\.28"):
        check(received)
    with pytest.raises(Unexportable) as refused:
        exported(doc, "d1")
    assert refused.value.key == "err_group_tax_rounding"
    assert refused.value.detail["message_key"] == "exchange.err_group_tax_rounding"
    assert "BR-CO-17" in refused.value.detail["message"] and "Split it" in refused.value.detail["message"]
    assert refused.value.detail["fix"]["href"] == "/docs/d1"


def test_export_refuses_a_group_tax_its_own_import_check_refuses():
    """A document whose line stores a tax that is not its rate of the line (30.00 at 21% of 100.00)
    adds up to the document's tax, and is still refused naming BT-117: the file is checked by the
    rules our import applies before it is served or sent to a module."""
    from celerp.exchange.en16931 import Unexportable, exported

    doc = {"doc_type": "invoice", "currency": "EUR", "ref_id": "I1", "issue_date": "2026-10-01", "tax": "30.00",
           "company_name": "Seller", "contact_company_name": "Buyer",
           "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
           "total": "130.00", "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                                              "taxes": [{"code": "S", "rate": 21, "amount": "30.00", "category": "standard"}]}]}
    with pytest.raises(Unexportable) as refused:
        exported(doc, "d1")
    assert refused.value.key == "err_unexportable" and "BT-117" in refused.value.params["reason"]["message"]


def _two_taxes_doc(base: str, gst: str, pst: str, **fields) -> dict:
    taxes = [{"code": "GST", "rate": 5, "amount": gst, "category": "standard"},
             {"code": "PST", "rate": 7, "amount": pst, "category": "standard", **fields}]
    tax = Decimal(gst) + Decimal(pst)
    return {"doc_type": "invoice", "currency": "CAD", "ref_id": "I1", "issue_date": "2026-10-01", "status": "final",
            "company_name": "Seller", "contact_company_name": "Buyer",
            "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
            "tax": str(tax), "total": str(Decimal(base) + tax),
            "line_items": [{"description": "x", "quantity": 1, "unit_price": base, "line_total": base, "taxes": taxes}]}


@pytest.mark.parametrize("base, gst, pst, fields, states", [
    ("100.00", "5.00", "7.00", {}, True),      # 12% of 100.00 is the 12.00 charged
    ("0.30", "0.02", "0.02", {}, True),        # each rounded up, and 12% of 0.30 rounds to the 0.04 charged
    ("0.10", "0.01", "0.01", {}, False),       # each rounded up to a cent: 0.02 charged, 12% of 0.10 is 0.01
    ("100.00", "5.00", "7.35", {"is_compound": True}, False),  # 7% of 105.00: 12.35 charged, 12% is 12.00
    ("100.00", "5.00", "6.99", {}, False),     # one cent under, no tolerance
])
def test_taxes_of_one_category_are_one_rate_only_when_it_gives_their_tax_exactly(base, gst, pst, fields, states):
    """Two charged taxes of one category on a line (and the same pair on the shipping) are stated
    as their summed rate only when that rate of the taxable amount is exactly their summed tax.
    Otherwise the file would state a VAT rate no tax charged, so the export is refused naming the
    line or the shipping."""
    from celerp.exchange.en16931 import Unexportable, exported

    doc = _two_taxes_doc(base, gst, pst, **fields)
    shipped = _two_taxes_doc("50.00", "2.50", "3.50")
    shipped.update(shipping=base, shipping_taxes=doc["line_items"][0]["taxes"],
                   tax=str(Decimal("6.00") + Decimal(doc["tax"])), total=str(Decimal("56.00") + Decimal(doc["total"])))
    if states:
        tax = Decimal(gst) + Decimal(pst)
        assert [(s.rate, s.tax) for s in exported(doc, "d1").tax_subtotals] == [(Decimal(12), tax)]
        assert [(s.rate, s.tax) for s in exported(shipped, "d1").tax_subtotals] == [(Decimal(12), tax + 6)]
        return
    for held, key, params in ((doc, "err_line_rate", {"doc_id": "d1", "line": 1}),
                              (shipped, "err_shipping_rate", {"doc_id": "d1"})):
        with pytest.raises(Unexportable) as refused:
            exported(held, "d1")
        assert refused.value.key == key and refused.value.params == params
        assert refused.value.detail["fix"]["href"] == "/docs/d1"


def test_one_tax_whose_rate_rounds_to_another_cent_still_exports():
    """The exact-rate rule is about several taxes stated as one: a single tax keeps its own rate
    and the file states the base that rate gives the stored tax on."""
    from celerp.exchange.en16931 import exported

    doc = _two_taxes_doc("0.10", "0.01", "0.00")
    doc["line_items"][0]["taxes"].pop()
    assert [(s.rate, s.tax) for s in exported(doc, "d1").tax_subtotals] == [(Decimal(5), Decimal("0.01"))]


def test_export_refuses_a_file_its_own_checks_refuse():
    """A document whose file would break the EN 16931 totals rules (a stored tax the lines do not
    hold) is refused with the rule's reason instead of served."""
    from celerp.exchange.en16931 import Unexportable, exported

    doc = {"doc_type": "invoice", "currency": "EUR", "ref_id": "I1", "issue_date": "2026-10-01", "tax": "30.00",
           "total": "130.00", "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                                              "taxes": [{"code": "S", "rate": 21, "amount": "21.00", "category": "standard"}]}]}
    with pytest.raises(Unexportable) as refused:
        exported(doc, "d1")
    assert refused.value.key == "err_unexportable" and "BT-110" in refused.value.params["reason"]["message"]


def test_discount_and_shipping_export_as_allowance_and_charge():
    from celerp.exchange.en16931 import AllowanceCharge, from_document

    vat = [{"category": "standard", "rate": 21, "amount": "21.00"}]
    base = {"doc_type": "invoice", "currency": "EUR", "ref_id": "INV-1", "issue_date": "2026-01-05",
            "line_items": [{"quantity": 2, "unit_price": 50, "line_total": 100, "taxes": vat}], "tax": 21}

    def taxable(inv):
        return {(t.category, t.rate): t.taxable for t in inv.tax_subtotals}

    plain = from_document(base)
    assert plain.allowances == () and taxable(plain) == {("S", 21): 100}

    # Without its own tax the shipping is its own untaxed group, never inside a line's group.
    both = from_document({**base, "discount_amount": 10, "shipping": 5})
    assert both.allowances == (AllowanceCharge(False, Decimal(10), "S", Decimal(21)),
                               AllowanceCharge(True, Decimal(5), "Z", Decimal(0)))
    assert taxable(both) == {("S", 21): 90, ("Z", 0): 5}

    zero = [{"category": "zero", "rate": 0, "amount": "0"}]
    taxed = from_document({**base, "shipping": 5, "shipping_taxes": zero})
    assert taxed.allowances == (AllowanceCharge(True, Decimal(5), "Z", Decimal(0)),)
    assert taxable(taxed) == {("S", 21): 100, ("Z", 0): 5}


def test_received_file_input_checks():
    from dataclasses import replace

    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import MAX_BYTES, Unreadable, amount, check, parse

    with pytest.raises(Unreadable, match="larger than 5 MB"):
        parse(b" " * (MAX_BYTES + 1))
    for text in ("NaN", "Infinity"):
        with pytest.raises(Unreadable, match="BT-131 is not a number"):
            amount(text, "BT-131")
    # An ISO date in its basic form (no hyphens) parses but is not the YYYY-MM-DD the term takes.
    model = ubl_io.read(ubl())
    with pytest.raises(Unreadable, match="BT-2 is not a date"):
        check(replace(model, issue_date="20260105"))
    with pytest.raises(Unreadable, match="BT-149 of line .* must be more than 0"):
        check(replace(model, lines=(replace(model.lines[0], base_quantity=Decimal(0)),)))


def test_cii_reader_refuses_a_ubl_file():
    from celerp.exchange import cii
    from celerp.exchange.en16931 import Unreadable

    with pytest.raises(Unreadable, match="not a CII"):
        cii.read(ubl())


def test_cii_with_a_blank_required_term_is_refused_naming_it():
    from celerp.exchange import cii
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import Unreadable

    model = ubl_io.read(ubl())
    data = cii.write(model)
    for term, filled, blank in (
            ("BT-1", f"<ram:ID>{model.number}</ram:ID>", "<ram:ID></ram:ID>"),
            ("BT-5", f"<ram:InvoiceCurrencyCode>{model.currency}</ram:InvoiceCurrencyCode>",
             "<ram:InvoiceCurrencyCode> </ram:InvoiceCurrencyCode>"),
            ("BT-27", f"<ram:Name>{model.seller.name}</ram:Name>", "<ram:Name></ram:Name>")):
        assert filled.encode() in data
        with pytest.raises(Unreadable, match=f"{term} is missing"):
            cii.read(data.replace(filled.encode(), blank.encode()))


async def test_a_bill_keeps_its_original_when_files_moved_to_other_storage(client, session, monkeypatch):
    """The file waits in the local folder while new files go to cloud storage that does not have it."""
    from celerp.services import attachments

    auth = await zz_company(client, session, "zzES", "EUR")
    data = ubl()
    rid = await _imported(client, auth, data)
    stored = {}

    class Cloud:
        async def store(self, company_id, att_id, content, mime):
            stored[att_id] = content
            return f"https://files.example.test/attachments/{company_id}/{att_id}.xml"

        async def read_stored(self, company_id, stored_id, mime, max_bytes):
            return stored.get(stored_id)

    monkeypatch.setattr(attachments, "_backend", Cloud())
    assert stored[_original(await _book(client, auth, rid))["id"]] == data


async def test_received_ubl_imports_bill_with_original(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    data = ubl()
    rid = await _imported(client, auth, data)
    row = next(i for i in await _received(client, auth) if i["id"] == rid)
    assert row["doc_type"] == "invoice" and row["sender_name"] == "Proveedor Fixture SL"
    assert row["sender_doc_number"] == "SUP-1001" and row["total"] == 121.0
    assert row["book_target"] == {"kind": "doc", "type": "bill"}
    bill = await _book(client, auth, rid)
    assert bill["doc_type"] == "bill" and bill["status"] == "draft" and bill["total"] == 121.0
    original = _original(bill)
    assert original["filename"].endswith(".xml")
    r = await client.get(f"/docs/{bill['id']}/files/{original['id']}", headers=auth["headers"])
    assert r.status_code == 200 and r.content == data

    # A CII file another company's Celerp wrote, through the file input on the import page.
    sender = await zz_company(client, session, "zzES", "EUR")
    issued = await finalized(client, sender, await doc(client, sender, "invoice", [line(80.0, "zzes-iva-21")],
                                                       contact_id=await contact(client, sender, "Buyer", "customer")))
    cii_file = (await _download(client, sender, issued["id"], "cii")).content
    r = await ui(auth, "POST", "/docs/import/shared-file", follow_redirects=False,
                 files={"bundle": ("factura.xml", cii_file, "application/xml")})
    assert r.status_code == 303 and r.headers["location"].startswith("/docs/received/rcv:"), r.text
    bill = await _book(client, auth, r.headers["location"].rsplit("/", 1)[-1])
    assert bill["doc_type"] == "bill" and bill["total"] == issued["total"]
    assert _original(bill)["filename"] == "factura.xml"

    # A received credit note books as a debit note draft.
    note = await finalized(client, sender, await doc(client, sender, "credit_note", [line(40.0)],
                                                     contact_id=issued["contact_id"]))
    rid = await _imported(client, auth, (await _download(client, sender, note["id"], "ubl")).content)
    debit = await _book(client, auth, rid)
    assert debit["doc_type"] == "debit_note" and debit["total"] == note["total"]
    _original(debit)


async def test_received_einvoice_revision_and_book(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    rid = await _imported(client, auth, ubl())

    # The same file again adds nothing.
    assert await _imported(client, auth, ubl()) == rid
    assert [i["revision_count"] for i in await _received(client, auth)] == [1]

    # Changed totals, same seller and number: a new revision of the same record.
    assert await _imported(client, auth, ubl(lines=((3, "50.00", "Consulting", 21),))) == rid
    row = ok(await client.get(f"/docs/received/{rid}", headers=auth["headers"]))
    assert row["revision_count"] == 2 and row["total"] == 181.5

    # The same number from another seller is another record; with no seller id the name is the key.
    other = await _imported(client, auth, ubl(BT_31=None, BT_27="Otro Proveedor"))
    assert other != rid and len(await _received(client, auth)) == 2

    # No contact for the seller: the draft keeps the sender's fields and no contact.
    bill = await _book(client, auth, rid)
    assert bill["contact_name"] == "Proveedor Fixture SL" and not bill.get("contact_id")
    assert bill["total"] == 181.5

    # Book of a booked file returns its draft.
    again = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert again.status_code == 200 and again.json()["id"] == bill["id"], again.text


async def test_einvoice_terms_validated(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cases = [
        ("BT-1", {"BT_1": ""}), ("BT-1", {"BT_1": "N" * 65}),
        ("BT-2", {"BT_2": "2026-13-01"}), ("BT-2", {"BT_2": ""}), ("BT-9", {"BT_9": "soon"}),
        ("BT-3", {"BT_3": "384"}), ("BT-5", {"BT_5": "QQQ"}),
        ("BT-27", {"BT_27": ""}), ("BT-27", {"BT_27": "S" * 501}), ("BT-44", {"BT_44": "B" * 501}),
        ("BT-31", {"BT_31": "I" * 101}),
        ("BT-129", {"BT_129": "two"}), ("BT-131", {"BT_131": "99.00"}), ("BT-153", {"BT_153": "L" * 2001}),
        ("BT-152", {"BT_152": 150}),
        ("BT-106", {"BT_106": "90.00"}), ("BT-109", {"BT_109": "90.00"}), ("BT-110", {"BT_110": "30.00"}),
        ("BT-112", {"BT_112": "130.00"}), ("BT-115", {"BT_115": "10.00"}),
        ("BT-116", {"BT_116": "80.00"}), ("BT-117", {"BT_117": "30.00"}),
        ("BG-28", {"line_charge": "5.00"}),
    ]
    for term, change in cases:
        r = await _import(client, auth, ubl(**change))
        assert r.status_code == 422 and term in r.text, (term, change, r.text)
        _refused_with_keyed_reason(r)
    assert await _received(client, auth) == []

    # Folded terms: a line allowance is the line discount, a document allowance is its own line
    # below 0 in the VAT group the file states it in, a document charge the shipping, the price is
    # per base quantity, and a stated payment is shown but books nothing.
    rid = await _imported(client, auth, ubl(
        lines=((4, "50.00", "Consulting", 21),), base_quantity=2,
        line_allowance="10.00", allowance="5.00", charge="7.00", paid="20.00"))
    row = ok(await client.get(f"/docs/received/{rid}", headers=auth["headers"]))
    assert row["stated_paid"] == 20.0
    bill = await _book(client, auth, rid)
    consulting, allowance = bill["line_items"]
    assert consulting["unit_price"] == 25.0 and consulting["quantity"] == 4
    assert consulting["discount_pct"] == 10.0
    assert (allowance["name"], allowance["unit_price"], allowance["quantity"]) == (ALLOWANCE_LINE, -5.0, 1.0)
    assert [t["rate"] for t in allowance["taxes"]] == [21.0]
    assert not bill.get("discount") and bill["shipping"] == 7.0
    assert not bill.get("amount_paid")

    # A VAT rate with no purchase code books with no code; a matching rate books its code.
    rid = await _imported(client, auth, ubl(BT_1="SUP-1002", lines=(
        (1, "100.00", "Consulting", 21), (1, "100.00", "Freight", 15))))
    consulting, freight = (await _book(client, auth, rid))["line_items"]
    assert [t.get("code_id") is not None for t in consulting["taxes"]] == [True]
    assert all(t.get("code_id") is None for t in freight.get("taxes") or [])


async def test_malformed_xml_refused_and_entities_blocked(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    good = ubl().decode()
    head, root = '<?xml version="1.0" encoding="UTF-8"?>', good.split("?>", 1)[1]
    laughs = "".join(f'<!ENTITY l{n} "{"&l%d;" % (n - 1) * 10}">' for n in range(1, 8))
    cases = {
        "malformed": good[:-20].encode(),
        "dtd": f"{head}<!DOCTYPE Invoice [<!ELEMENT Invoice ANY>]>{root}".encode(),
        "entity": f'{head}<!DOCTYPE Invoice [<!ENTITY e "boom">]>{root.replace("Consulting", "&e;")}'.encode(),
        "external": (f'{head}<!DOCTYPE Invoice [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
                     f'{root.replace("Consulting", "&e;")}').encode(),
        "laughs": (f'{head}<!DOCTYPE Invoice [<!ENTITY l0 "ha">{laughs}]>'
                   f'{root.replace("Consulting", "&l7;")}').encode(),
        "too large": good.replace("<cbc:CustomizationID>", f"<!--{'x' * (5 * 1024 * 1024)}--><cbc:CustomizationID>",
                                  1).encode(),
        "other root": (f'{head}<Order xmlns="urn:oasis:names:specification:ubl:schema:xsd:Order-2">'
                       "<cbc:ID xmlns:cbc=\"urn:oasis:names:specification:ubl:schema:xsd:"
                       "CommonBasicComponents-2\">PO-1</cbc:ID></Order>").encode(),
    }
    for name, data in cases.items():
        r = await _import(client, auth, data)
        assert r.status_code == 422, (name, r.status_code, r.text[:300])
        assert "root:" not in r.text and "boom" not in r.text, name
        _refused_with_keyed_reason(r)
    assert await _received(client, auth) == []
    docs = ok(await client.get("/docs", headers=auth["headers"]))
    assert not (docs.get("items") if isinstance(docs, dict) else docs)


async def test_document_page_downloads_einvoice(client, session):
    """S8 on the document page: every invoice offers the UBL and CII downloads; a draft's
    download answers with the reason, an issued one with the file."""
    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    draft = await doc(client, auth, "invoice", [line(10.0)], contact_id=cid)
    page = await ui(auth, "GET", f"/docs/{draft}")
    assert f'href="/docs/{draft}/ubl.xml"' in page.text and f'href="/docs/{draft}/cii.xml"' in page.text
    r = await ui(auth, "GET", f"/docs/{draft}/ubl.xml")
    assert r.status_code == 409 and "Issue the invoice first" in r.text, r.text
    issued = await finalized(client, auth, draft)
    for fmt, root in (("ubl", b"<Invoice"), ("cii", b"CrossIndustryInvoice")):
        r = await ui(auth, "GET", f"/docs/{issued['id']}/{fmt}.xml")
        assert r.status_code == 200 and root in r.content, r.text
        assert r.headers["content-disposition"].startswith("attachment")
    order = await doc(client, auth, "purchase_order", [line(10.0)])
    assert "ubl.xml" not in (await ui(auth, "GET", f"/docs/{order}")).text



def test_einvoice_download_without_a_session_goes_to_sign_in():
    """Mounted where no sign-in guard runs first, both downloads send a signed-out request to sign in."""
    from unittest.mock import patch

    from fasthtml.common import FastHTML
    from starlette.testclient import TestClient

    from ui.routes.documents import setup_routes

    app = FastHTML()
    setup_routes(app)
    with patch("ui.api_client._local_client", side_effect=AssertionError("API called")), TestClient(app) as c:
        for fmt in ("ubl", "cii"):
            r = c.get(f"/docs/doc:1/{fmt}.xml", follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == "/login", (fmt, r.status_code, r.text)

def test_document_allowance_counts_in_its_own_rate_not_the_last_lines():
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import check

    # The allowance carries the first line's 21% rate; the last line is at 10%.
    model = ubl_io.read(ubl(lines=((1, "100.00", "A", 21), (1, "50.00", "B", 10)), allowance="5.00"))
    assert {(a.rate, a.amount) for a in model.allowances} == {(Decimal(21), Decimal("5.00"))}
    check(model)


def test_ubl_reader_refuses_a_cii_file():
    from celerp.exchange import cii
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import Unreadable

    with pytest.raises(Unreadable, match="not a UBL Invoice or CreditNote"):
        ubl_io.read(cii.write(ubl_io.read(ubl())))


def test_ubl_missing_a_required_group_or_term_is_refused_naming_it():
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import Unreadable

    data = ubl()
    for term, tag in (("BG-25", b"cac:InvoiceLine"), ("BG-22", b"cac:LegalMonetaryTotal")):
        cut, n = re.subn(b"<" + tag + b">.*?</" + tag + b">", b"", data, flags=re.S)
        assert n
        with pytest.raises(Unreadable, match=f"{term} is missing"):
            ubl_io.read(cut)
    for term in ("BT_1", "BT_27", "BT_44"):
        with pytest.raises(Unreadable, match=f"{term.replace('_', '-')} is missing"):
            ubl_io.read(ubl(**{term: " "}))


async def _exported_matches_document(client, auth, issued: dict) -> object:
    """The issued document's UBL export read back: it passes the V7 rules our importer applies,
    its BT totals are the document's stored ones, and our importer accepts it."""
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import check

    r = await _download(client, auth, issued["id"], "ubl")
    assert r.status_code == 200, r.text
    model = ubl_io.read(r.content)
    check(model)
    assert model.tax_total == Decimal(str(issued["tax"])) and model.total == Decimal(str(issued["total"]))
    assert model.tax_exclusive == model.total - model.tax_total
    assert sum((t.tax for t in model.tax_subtotals), Decimal(0)) == model.tax_total
    assert (await _import(client, auth, r.content)).status_code == 302
    return model


async def test_header_discount_spreads_over_every_vat_group_as_the_tax_does(client, session, zz_modules):
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("R10", 10), code("R20", 20)])
    issued = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(100, rows["R10"]["id"]), line(100, rows["R20"]["id"])], contact_id=cid,
        discount=10, discount_type="percentage"))
    assert (issued["tax"], issued["total"]) == (27.0, 207.0)
    model = await _exported_matches_document(client, auth, issued)
    assert {(t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        (Decimal(10), Decimal("90.00"), Decimal("9.00")), (Decimal(20), Decimal("90.00"), Decimal("18.00"))}
    assert sorted((a.rate, a.amount) for a in model.allowances) == [
        (Decimal(10), Decimal("10.00")), (Decimal(20), Decimal("10.00"))]
    assert model.allowance_total == Decimal("20.00")


async def test_tax_inclusive_lines_export_net_of_their_tax(client, session, zz_modules):
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("R10", 10), code("R20", 20)])
    issued = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(110, rows["R10"]["id"])], contact_id=cid, prices_include_tax=True))
    assert (issued["tax"], issued["total"]) == (10.0, 110.0)
    model = await _exported_matches_document(client, auth, issued)
    assert model.lines[0].net == Decimal("100.00") and model.line_total == Decimal("100.00")
    assert [(t.taxable, t.tax) for t in model.tax_subtotals] == [(Decimal("100.00"), Decimal("10.00"))]

    # Inclusive prices with a header discount: each group's allowance is net of its tax.
    issued = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(110, rows["R10"]["id"]), line(120, rows["R20"]["id"])], contact_id=cid,
        prices_include_tax=True, discount=10, discount_type="percentage"))
    model = await _exported_matches_document(client, auth, issued)
    assert {(t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        (Decimal(10), Decimal("90.00"), Decimal("9.00")), (Decimal(20), Decimal("90.00"), Decimal("18.00"))}


async def test_a_code_that_taxes_part_of_the_amount_exports_its_taxed_share_and_reimports(client, session, zz_modules):
    """A code whose rate applies to half the amount (base_fraction 0.5): the export states the
    code's rate on the taxed share only and the rest as its own group with no tax, so every VAT
    group's tax is its rate of its taxable amount (BR-S-08), and the file our importer books
    comes back with the stored tax and total."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("Half10", 10, versions=[{"rate": 10, "base_fraction": 0.5}]),
                                      code("R10", 10)])
    issued = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(100, rows["Half10"]["id"]), line(100, rows["R10"]["id"]),
                                  line(0, rows["R10"]["id"])], contact_id=cid,
        discount=10, discount_type="percentage"))
    assert (issued["tax"], issued["total"]) == (13.5, 193.5)
    model = await _exported_matches_document(client, auth, issued)
    # Each part of the split line carries its share of the unit price; a whole line, also a free one, its own.
    assert [(li.id, li.price, li.allowance) for li in model.lines] == [
        ("1", Decimal("50"), None), ("1.1", Decimal("50"), None), ("2", Decimal("100"), None), ("3", Decimal("0"), None)]
    assert {(t.category, t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        ("S", Decimal(10), Decimal("135.00"), Decimal("13.50")), ("Z", Decimal(0), Decimal("45.00"), Decimal("0.00"))}
    assert model.line_total == Decimal("200.00") and model.allowance_total == Decimal("20.00")

    booked = await _book(client, auth, await _imported(client, auth, (await _download(
        client, auth, issued["id"], "ubl")).content))
    assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"])

    # Shipping taxed by the same code: its taxed share is the charge at the code's rate.
    shipped = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(100, rows["Half10"]["id"])], contact_id=cid, shipping=20))
    assert (shipped["tax"], shipped["total"]) == (6.0, 126.0)
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import check

    model = ubl_io.read((await _download(client, auth, shipped["id"], "ubl")).content)
    check(model)
    assert (model.tax_total, model.total) == (Decimal("6.00"), Decimal("126.00"))
    assert {(t.category, t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        ("S", Decimal(10), Decimal("60.00"), Decimal("6.00")), ("Z", Decimal(0), Decimal("60.00"), Decimal("0.00"))}


def _tax_by_rate(document: dict) -> dict:
    """A document's charged tax per rate, from its lines' and its shipping's stored taxes."""
    out: dict = {}
    entries = [tx for li in document.get("line_items") or [] for tx in li.get("taxes") or []]
    for tx in entries + list(document.get("shipping_taxes") or []):
        rate = Decimal(str(tx.get("rate") or 0))
        out[rate] = out.get(rate, Decimal(0)) + Decimal(str(tx.get("amount") or 0))
    return {rate: amount for rate, amount in out.items() if amount}


async def test_shipping_taxed_on_a_share_reimports_in_another_company_at_each_rate(client, session, zz_modules):
    """Shipping taxed by a code whose rate applies to part of the amount exports as two charges
    (the taxed share at the code's rate, the rest with no tax); another company importing that file
    books it back to the same tax and total, and the same tax at each rate."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("HX", 12, versions=[{"rate": 12, "base_fraction": 0.37}]), code("R10", 10)])
    issued = await finalized(client, auth, await doc(
        client, auth, "invoice", [line(10, rows["HX"]["id"]), line(50, rows["R10"]["id"])], contact_id=cid,
        shipping=13.33, shipping_taxes=[{"code_id": rows["HX"]["id"]}]))
    assert (issued["tax"], issued["total"]) == (6.03, 79.36)
    model = await _exported_matches_document(client, auth, issued)
    assert sorted((a.category, a.rate, a.amount) for a in model.allowances if a.charge) == [
        ("S", Decimal(12), Decimal("4.93")), ("Z", Decimal(0), Decimal("8.40"))]

    buyer = await zz_company(client, session, "zzPH", "USD")
    file = (await _download(client, auth, issued["id"], "ubl")).content
    booked = await _book(client, buyer, await _imported(client, buyer, file))
    assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"])
    assert _tax_by_rate(booked) == _tax_by_rate(issued) == {Decimal(12): Decimal("1.03"), Decimal(10): Decimal("5.00")}


async def test_a_taxed_share_exports_the_base_its_rate_turns_into_the_stored_tax(client, session, zz_modules):
    """A share whose rounded base would round to another cent at its rate (tax-inclusive 111.33 at
    7% on a quarter: tax 1.91, net 109.42, a quarter 27.355): the exported base is one whose rate
    gives the stored tax, on the line and on the shipping, so another company books the file back
    to the same tax and total at each rate."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("Q7", 7, versions=[{"rate": 7, "base_fraction": 0.25}])])
    buyer = await zz_company(client, session, "zzPH", "USD")
    for shipping in ({}, {"shipping": 13.33, "shipping_taxes": [{"code_id": rows["Q7"]["id"]}]}):
        issued = await finalized(client, auth, await doc(
            client, auth, "invoice", [line(37.11, rows["Q7"]["id"], quantity=3)], contact_id=cid,
            prices_include_tax=True, **shipping))
        model = await _exported_matches_document(client, auth, issued)
        for sub in model.tax_subtotals:
            assert (sub.taxable * sub.rate / 100).quantize(Decimal("0.01")) == sub.tax, (shipping, sub)
        booked = await _book(client, buyer, await _imported(client, buyer, (await _download(
            client, auth, issued["id"], "ubl")).content))
        assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"]), shipping
        assert _tax_by_rate(booked) == _tax_by_rate(issued), shipping


@pytest.mark.parametrize("file, term", [
    # Two charges at their own rates: one shipping amount cannot carry both.
    (ubl(lines=((1, "100.00", "A", 21), (1, "100.00", "B", 10)), charges=(("0.20", 21), ("0.10", 10))), "BG-21"),
], ids=["charges-at-two-rates"])
async def test_a_file_whose_groups_a_document_cannot_carry_is_refused_naming_the_group(client, session, file, term):
    """Each VAT group of the file must come back in its own category and rate: a file whose totals
    agree within rounding but whose charges the document would book in other groups is refused,
    at any amount, naming the charges (BG-21) and a group they would move to, and nothing is filed."""
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import check

    check(ubl_io.read(file))
    auth = await company(session)
    r = await _import(client, auth, file)
    assert _refused_with_keyed_reason(r) == "exchange.unreadable.mismatch"
    reason = r.json()["detail"]["params"]["reason"]["params"]
    assert (reason["term"], reason["what"]["message_key"]) == (term, "exchange.unreadable.what.spread"), reason
    assert await _received(client, auth) == []


async def test_an_allowance_the_file_states_on_one_rate_is_booked_on_that_rate(client, session):
    """An allowance the supplier states in the 21% group only is booked in that group: the 10%
    group keeps its full taxable amount and tax, and the bill states the file's tax and total."""
    from celerp.exchange import ubl as ubl_io

    file = ubl(lines=((1, "100.00", "A", 21), (1, "100.00", "B", 10)), allowance="0.30")
    model = ubl_io.read(file)
    auth = await company(session)
    booked = await _book(client, auth, await _imported(client, auth, file))
    assert _tax_by_rate(booked) == {Decimal(21): Decimal("20.94"), Decimal(10): Decimal("10.00")}, booked
    assert (Decimal(str(booked["tax"])), Decimal(str(booked["total"]))) == (model.tax_total, model.total), booked


def _zero_codes() -> list[str]:
    """Every VAT category code the writer emits other than S, read from the writer itself."""
    from celerp.exchange.en16931 import _CATEGORY_CODES

    return sorted(set(_CATEGORY_CODES.values()) - {"S"})


@pytest.mark.parametrize("vat", _zero_codes())
async def test_a_charge_at_0_percent_books_in_its_own_group_with_its_category(client, session, vat):
    """A supplier's file with a 21% line and a document charge at 0% (zero-rated, exempt, out of
    scope, reverse charge or import postage) is valid: it imports and books as stated, the charge
    as shipping in its own 0% group that keeps the file's category as its code (claiming no
    category of its own, which only a company code sets), never in the line's group."""
    from celerp.exchange import ubl as ubl_io
    from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, Party, TaxSubtotal, check, to_document

    d = Decimal
    invoice = Invoice("SUP-0", "2026-10-05", "380", "EUR", Party("Proveedor SL", "ESB12345678"), Party("Buyer", None),
                      (Line("1", d(1), d("100.00"), "A", "S", d(21), d("100.00")),),
                      (TaxSubtotal("S", d(21), d("100.00"), d("21.00")), TaxSubtotal(vat, d(0), d("10.00"), d("0.00"))),
                      d("100.00"), d("110.00"), d("21.00"), d("131.00"), d("131.00"), due_date="2026-11-04",
                      allowance_total=d(0), charge_total=d("10.00"), allowances=(AllowanceCharge(True, d("10.00"), vat, d(0)),))
    check(invoice)
    [read] = to_document(ubl_io.read(ubl_io.write(invoice)))["shipping_taxes"]
    assert (read["rate"], read["code"], read.get("category")) == (0, vat, None)
    auth = await company(session)
    booked = await _book(client, auth, await _imported(client, auth, ubl_io.write(invoice)))
    assert (booked["tax"], booked["total"]) == (21.0, 131.0)
    assert [(tx["rate"], tx["code"], tx.get("code_id")) for tx in booked["shipping_taxes"]] == [(0, vat, None)]


_CATEGORY_NAMES = {"Z": "zero", "E": "exempt", "O": "out_of_scope", "AE": "reverse_charge", "K": "self_assessed_import"}


@pytest.mark.parametrize("category", [None, "zero", "exempt", "reverse_charge", "self_assessed_import"])
async def test_shipping_at_0_percent_exports_its_own_group_and_reimports(client, session, zz_modules, category):
    """Shipping with a 0% code, or with no tax at all, beside a line at 12%: the export states the
    shipping in its own 0% group (its category kept; Z with no tax), never inside the line's group,
    and another company books the file back to the same tax and total."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("V12", 12)] + ([code("N0", 0, category=category)] if category else []))
    shipping_taxes = [{"code_id": rows["N0"]["id"]}] if category else []
    issued = await finalized(client, auth, await doc(client, auth, "invoice", [line(100, rows["V12"]["id"])], contact_id=cid,
                                                     shipping=10, shipping_taxes=shipping_taxes))
    assert (issued["tax"], issued["total"]) == (12.0, 122.0)
    model = await _exported_matches_document(client, auth, issued)
    vat = {None: "Z", **{v: k for k, v in _CATEGORY_NAMES.items()}}[category]
    assert {(t.category, t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        ("S", Decimal(12), Decimal("100.00"), Decimal("12.00")), (vat, Decimal(0), Decimal("10.00"), Decimal("0.00"))}

    buyer = await zz_company(client, session, "zzPH", "USD")
    booked = await _book(client, buyer, await _imported(client, buyer, (await _download(
        client, auth, issued["id"], "ubl")).content))
    assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"])


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_out_of_scope_shipping_beside_a_taxed_line_is_not_exported(client, session, zz_modules, fmt):
    """Shipping out of scope (O) beside a line at 12%: EN 16931 lets an invoice with an O group
    carry no other group (BR-O-11), so the export is refused naming the way out (one category for
    every line and charge, or split the invoice) instead of handing the customer a file their
    validator rejects. The invoice itself stays issued at its tax and total."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("V12", 12), code("O0", 0, category="out_of_scope")])
    issued = await finalized(client, auth, await doc(client, auth, "invoice", [line(100, rows["V12"]["id"])], contact_id=cid,
                                                     shipping=10, shipping_taxes=[{"code_id": rows["O0"]["id"]}]))
    assert (issued["tax"], issued["total"]) == (12.0, 122.0)
    r = await _download(client, auth, issued["id"], fmt)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "exchange.err_out_of_scope_mixed"
    assert r.json()["detail"]["fix"]["href"] == f"/docs/{issued['id']}"


async def test_untaxed_shipping_on_an_out_of_scope_invoice_exports_out_of_scope_only(client, session, zz_modules):
    """Every line out of scope (O) and shipping with no tax: EN 16931 lets an invoice with an O
    group carry no other group (BR-O-11), so the shipping joins the O group instead of a Z 0%
    group of its own, the export passes the importer's rules, and another company books the file
    back to the same tax and total."""
    from tax_money_support import code, codes

    auth = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, auth, "Buyer Inc", "customer")
    rows = await codes(client, auth, [code("O0", 0, category="out_of_scope")])
    issued = await finalized(client, auth, await doc(client, auth, "invoice", [line(100, rows["O0"]["id"])], contact_id=cid,
                                                     shipping=10, shipping_taxes=[]))
    assert (issued["tax"], issued["total"]) == (0.0, 110.0) and not issued["shipping_taxes"]
    model = await _exported_matches_document(client, auth, issued)
    assert {(t.category, t.rate, t.taxable, t.tax) for t in model.tax_subtotals} == {
        ("O", Decimal(0), Decimal("110.00"), Decimal("0.00"))}
    assert {(a.category, a.rate) for a in model.allowances if a.charge} == {("O", Decimal(0))}

    buyer = await zz_company(client, session, "zzPH", "USD")
    booked = await _book(client, buyer, await _imported(client, buyer, (await _download(
        client, auth, issued["id"], "ubl")).content))
    assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"])


def test_a_group_whose_tax_another_group_carries_is_refused_at_its_rate():
    """check_recomputed compares each rate's tax as well as its taxable amount: a file whose 21%
    group states 5 cents of the 10% group's tax has the right taxable amounts and the right total
    tax, and is still refused naming BT-117, so no tax is booked at another rate."""
    from celerp.exchange.en16931 import Invoice, Line, Party, TaxSubtotal, Unreadable, check_recomputed, to_document

    d = Decimal
    invoice = Invoice("SUP-0", "2026-10-05", "380", "EUR", Party("Proveedor SL", "ESB12345678"), Party("Buyer", None),
                      (Line("1", d(1), d("100.00"), "A", "S", d(21), d("100.00")),
                       Line("2", d(1), d("100.00"), "B", "S", d(10), d("100.00"))),
                      (TaxSubtotal("S", d(21), d("100.00"), d("21.05")), TaxSubtotal("S", d(10), d("100.00"), d("9.95"))),
                      d("200.00"), d("200.00"), d("31.00"), d("231.00"), d("231.00"))
    with pytest.raises(Unreadable, match="BT-117"):
        check_recomputed(invoice, to_document(invoice))


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_reduced_rate_beside_a_standard_rate_with_prices_including_tax_reimports_to_the_cent(
        client, session, zz_modules, fmt):
    """With prices including tax, a 7% line beside a 20% line and a 10% header discount: each
    line's tax is taken out of its gross, so the 7% group's tax is a cent above 7% of its net.
    Another company importing the file books the tax the file states for each rate, not 7% of the
    net again, so the bill has the issued tax and total."""
    from tax_money_support import code, codes

    seller = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, seller, "Buyer Inc", "customer")
    rows = await codes(client, seller, [code("C7", 7, category="reduced"), code("R20", 20)])
    issued = await finalized(client, seller, await doc(
        client, seller, "invoice", [line(37.11, rows["C7"]["id"], quantity=3), line(52.4, rows["R20"]["id"])],
        contact_id=cid, prices_include_tax=True, discount=10, discount_type="percentage"))
    assert (issued["tax"], issued["total"]) == (14.42, 147.36)
    buyer = await zz_company(client, session, "zzPH", "USD")
    booked = await _book(client, buyer, await _imported(client, buyer, (await _download(client, seller, issued["id"], fmt)).content))
    assert (booked["tax"], booked["total"]) == (issued["tax"], issued["total"])
    assert _tax_by_rate(booked) == _tax_by_rate(issued)


async def test_a_single_line_priced_with_tax_reimports_the_tax_it_was_issued_with(client, session, zz_modules):
    """One 7% line priced 100.20 including tax: 6.56 of it is tax and the file states the net 93.64
    with 6.56, though 7% of 93.64 rounds to 6.55. No base a writer could state gives 6.56 back with
    the same total, so the reader keeps the stated tax: the bill books 6.56 and 100.20."""
    from tax_money_support import code, codes

    seller = await zz_company(client, session, "zzPH", "USD")
    cid = await contact(client, seller, "Buyer Inc", "customer")
    rows = await codes(client, seller, [code("C7", 7, category="reduced")])
    issued = await finalized(client, seller, await doc(
        client, seller, "invoice", [line(100.20, rows["C7"]["id"])], contact_id=cid, prices_include_tax=True))
    assert (issued["tax"], issued["total"]) == (6.56, 100.2)
    buyer = await zz_company(client, session, "zzPH", "USD")
    for fmt in ("ubl", "cii"):
        booked = await _book(client, buyer, await _imported(client, buyer, (await _download(client, seller, issued["id"], fmt)).content))
        assert (booked["tax"], booked["total"]) == (6.56, 100.2), fmt


async def test_a_suppliers_stated_tax_books_within_a_cent_and_is_refused_beyond_it(client, session):
    """A supplier's file whose 7% group states 6.56 on 93.64 (7% of it rounds to 6.55) is within one
    cent per line, so it is filed and booked with the tax it states; the same file stating 6.58 is
    refused naming BT-117, so a stated tax is kept only within the check's tolerance."""
    auth = await zz_company(client, session, "zzES", "EUR")
    stated = {"BT_117": "6.56", "BT_110": "6.56", "BT_112": "100.20", "BT_115": "100.20"}
    rid = await _imported(client, auth, ubl(BT_1="SUP-7", lines=((1, "93.64", "A", 7),), **stated))
    row = next(i for i in await _received(client, auth) if i["id"] == rid)
    assert row["total"] == 100.2
    bill = await _book(client, auth, rid)
    assert (bill["tax"], bill["total"]) == (6.56, 100.2)
    assert _tax_by_rate(bill) == {Decimal(7): Decimal("6.56")}

    beyond = {"BT_117": "6.58", "BT_110": "6.58", "BT_112": "102.22", "BT_115": "102.22"}
    r = await _import(client, auth, ubl(BT_1="SUP-8", lines=((1, "93.64", "A", 7),), **beyond))
    assert _refused_with_keyed_reason(r) == "exchange.unreadable.mismatch" and "BT-117" in r.text


async def test_a_stated_tax_is_set_only_by_the_import_and_an_edit_of_its_base_recomputes(client, session):
    """Only the e-invoice import states a tax: a document created or edited with stated_taxes is
    refused naming the field. On the booked bill an edit that leaves the 7% base as it is keeps the
    stated 6.56; an edit that changes the base recomputes the tax from the rate (13.11 on 187.28)."""
    auth = await zz_company(client, session, "zzES", "EUR")
    stated = {"BT_117": "6.56", "BT_110": "6.56", "BT_112": "100.20", "BT_115": "100.20"}
    bill = await _book(client, auth, await _imported(client, auth, ubl(BT_1="SUP-9", lines=((1, "93.64", "A", 7),), **stated)))
    forged = [{"rate": 7, "base": 93.64, "tax": 6.56}]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "bill", "line_items": [line(93.64)], "stated_taxes": forged})
    assert r.status_code == 422 and "stated_taxes" in r.text, r.text
    r = await patch_doc(client, auth, bill["id"], "stated_taxes", forged)
    assert r.status_code == 422 and "stated_taxes" in r.text, r.text

    assert (await patch_doc(client, auth, bill["id"], "notes", "checked")).status_code == 200
    kept = await get(client, auth, bill["id"])
    assert (kept["tax"], kept["total"]) == (6.56, 100.2)
    lines = [{**{k: v for k, v in li.items() if k != "line_total"}, "quantity": 2} for li in kept["line_items"]]
    r = await patch_doc(client, auth, bill["id"], "line_items", lines)
    assert r.status_code == 200, r.text
    edited = await get(client, auth, bill["id"])
    assert (edited["tax"], edited["total"]) == (13.11, 200.39)


@pytest.mark.parametrize("door", ["import", "batch", "upsert"])
async def test_no_document_import_can_set_a_stated_tax(client, session, zz_modules, door):
    """The stated tax is the e-invoice import's alone: a document import, single, batch or an upsert
    of an imported draft, that carries stated_taxes is refused naming the field and stores nothing
    of it, so the bill keeps the tax its lines give (7.00 on 100.00), not the 50.00 the record states."""
    from tax_money_support import ISSUE, SUPPLIER, code, codes

    auth = await zz_company(client, session, "zzES", "EUR")
    v7 = (await codes(client, auth, [code("V7", 7)], side="purchase"))["V7"]
    tax = {"code_id": v7["id"], "code": "V7", "name": "V7", "rate": 7, "category": "standard", "tax_type": "purchase"}
    data = {"doc_type": "bill", "status": "draft", "issue_date": ISSUE, "contact_id": SUPPLIER, "currency": "EUR",
            "line_items": [{"description": "Service", "quantity": 1, "unit_price": 100, "taxes": [tax]}]}
    forged = {**data, "stated_taxes": [{"rate": 7, "base": 100, "tax": 50}]}
    rec = {"entity_id": "doc:IMP-STATED", "event_type": "doc.created", "source": "csv", "idempotency_key": "imp-stated"}

    async def batch(body, upsert=False):
        return await client.post("/docs/import/batch", headers=auth["headers"],
                                 json={"records": [{**rec, "data": body}], "upsert": upsert})

    if door == "upsert":
        assert (await batch(data)).json().get("created") == 1
        r = await batch(forged, upsert=True)
    elif door == "batch":
        r = await batch(forged)
    else:
        r = await client.post("/docs/import", headers=auth["headers"], json={**rec, "data": forged})
    assert r.status_code == 422 and "stated_taxes" in r.text, r.text
    if door != "upsert":
        assert (await client.get(f"/docs/{rec['entity_id']}", headers=auth["headers"])).status_code == 404
        assert (await batch(data)).json().get("created") == 1
    stored = await get(client, auth, rec["entity_id"])
    assert not stored.get("stated_taxes") and (stored["tax"], stored["total"]) == (7.0, 107.0), stored


@pytest.mark.parametrize("standard_code", [True, False])
async def test_a_received_tax_is_booked_only_under_a_code_that_charges_it(client, session, standard_code):
    """A supplier's charged VAT (category S at 21%) is never booked under a reverse-charge code at
    the same rate, wherever that code sits in the purchase list: it takes the standard code at that
    rate, and with none the line books with no tax code for the user to pick. The bill owes what
    the file states (121.00) either way."""
    from tax_money_support import code, codes, roles

    auth = await zz_company(client, session, "zzES", "EUR")
    listed = [code("ISP 21", 21, "purchase", "reverse_charge", report_tags=["es_303_28"])]
    if standard_code:
        listed.append(code("IVA soportado 21", 21, "purchase", report_tags=["es_303_28"]))
    saved = await codes(client, auth, listed, "purchase")
    before = await roles(session, auth)
    bill = await _book(client, auth, await _imported(client, auth, ubl(
        BT_1="SUP-9001", lines=((1, "100.00", "Consulting", 21),))))

    taxes = bill["line_items"][0].get("taxes") or []
    assert "reverse_charge" not in [t.get("category") for t in taxes], taxes
    assert [t.get("code_id") for t in taxes if t.get("code_id")] == (
        [saved["IVA soportado 21"]["id"]] if standard_code else []), taxes
    assert bill["total"] == 121.0, bill
    await finalized(client, auth, bill["id"])
    after = await roles(session, auth)
    assert round(after.get("payable", 0) - before.get("payable", 0), 2) == -121.0



@pytest.mark.parametrize("rounding, payable, allowance, tax", [
    ("-0.02", "121.00", "0.00", "21.00"), ("0.03", "121.05", "0.00", "21.00"), ("-0.02", "108.90", "10.00", "18.90")])
async def test_received_payable_rounding_is_booked(client, session, rounding, payable, allowance, tax):
    """A received invoice that rounds what is owed (BT-114) books a bill owing what the supplier
    asks (BT-115), with the tax and each rate's taxable amount as the file states them."""
    auth = await zz_company(client, session, "zzES", "EUR")
    rid = await _imported(client, auth, ubl(lines=((2, "50.01", "Consulting", 21),), allowance=allowance,
                                                BT_114=rounding, BT_115=payable))
    row = next(i for i in await _received(client, auth) if i["id"] == rid)
    bill = await _book(client, auth, rid)
    assert Decimal(str(row["total"])) == Decimal(str(bill["total"])) == Decimal(payable)
    assert Decimal(str(bill["tax"])) == Decimal(tax)
    assert Decimal(str(bill["amount_outstanding"])) == Decimal(payable)
