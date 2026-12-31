# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The terms EN 16931 asks of an e-invoice only in some cases: what is already paid (BT-113) and so
what is still due (BT-115), why a group is charged no tax (BR-E-10, BR-AE-10, BR-O-10), when an amount
due is to be paid (BR-CO-25), and a unit price below 0 (BR-27)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal as D

import pytest

from l10n_b_support import company_tax_ids
from tax_money_support import code, codes, doc, finalized, line, ok, pay
from test_einvoice_postal_address import BUYER, READERS, SELLER, _address, _demo, _file, _own_contact

FORMATS = ["ubl", "cii"]
CODES = [code("VAT20", 20.0), code("Exempt, Article 132", 0.0, category="exempt"),
         code("Reverse charge", 20.0, category="reverse_charge"), code("Out of scope", 0.0, category="out_of_scope"),
         code("WHT10", 10.0, category="withholding", withholding_point="document")]


async def _company(client) -> tuple[dict, str, dict]:
    auth, customer = await _demo(client)
    await _address(client, auth, await _own_contact(client, auth), SELLER)
    await _address(client, auth, customer, BUYER)
    return auth, customer, {name: row["id"] for name, row in (await codes(client, auth, CODES)).items()}


async def _read(client, auth, doc_id: str, fmt: str):
    r = await _file(client, auth, doc_id, fmt)
    assert r.status_code == 200, r.text
    return READERS[fmt](r.content), ET.fromstring(r.content)


def _texts(root, *tags: str) -> list[str]:
    return [el.text for el in root.iter() if el.tag.rpartition("}")[2] in tags]


@pytest.mark.parametrize("fmt", FORMATS)
async def test_what_is_paid_comes_off_the_amount_due(client, fmt):
    auth, customer, ids = await _company(client)
    did = await doc(client, auth, "invoice", [line(100.0, ids["VAT20"])], contact_id=customer)
    await finalized(client, auth, did)
    assert (await _read(client, auth, did, fmt))[0].payable == 120
    await pay(client, auth, did, 40.0)
    read, _ = await _read(client, auth, did, fmt)
    assert (read.total, read.prepaid, read.payable) == (120, 40, 80)
    await pay(client, auth, did, 80.0)
    read, _ = await _read(client, auth, did, fmt)
    assert (read.total, read.prepaid, read.payable) == (120, 120, 0)


@pytest.mark.parametrize("fmt", FORMATS)
async def test_tax_withheld_on_the_document_is_stated_in_the_payment_terms(client, fmt):
    """EN 16931 has no term for withheld tax, so the amount due stays the full one and the terms say it."""
    auth, customer, ids = await _company(client)
    did = await doc(client, auth, "invoice", [line(100.0, ids["VAT20"], ids["WHT10"])], contact_id=customer,
                    due_date="2026-10-31")
    await finalized(client, auth, did)
    read, _ = await _read(client, auth, did, fmt)
    assert (read.total, read.prepaid, read.payable, read.due_date) == (120, 0, 120, "2026-10-31")
    assert read.payment_terms == f"Withheld: 10.00 {read.currency}. Amount payable: 110.00 {read.currency}"


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("name, reason", [("Exempt, Article 132", "Exempt, Article 132"),
                                          ("Reverse charge", "VATEX-EU-AE"), ("Out of scope", "VATEX-EU-O")])
async def test_a_group_charged_no_tax_says_why(client, fmt, name, reason):
    auth, customer, ids = await _company(client)
    await company_tax_ids(client, auth, [{"scheme": "es-nif", "number": "ESB12345674"}])
    did = await doc(client, auth, "invoice", [line(100.0, ids[name])], contact_id=customer)
    await finalized(client, auth, did)
    read, root = await _read(client, auth, did, fmt)
    assert read.total == 100
    assert _texts(root, "TaxExemptionReason", "TaxExemptionReasonCode", "ExemptionReason", "ExemptionReasonCode") == [reason]
    # Outside the scope of VAT no rate is stated (BR-O-05), and the seller's number is no VAT identifier (BR-O-02).
    in_scope = name != "Out of scope"
    assert bool(_texts(root, "Percent", "RateApplicablePercent")) == in_scope
    assert bool(_texts(root, "PartyTaxScheme", "SpecifiedTaxRegistration")) == in_scope
    assert read.seller.tax_id == "ESB12345674"


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("fields, due, terms", [
    ({"due_date": "2026-10-31", "payment_terms": "Net 30"}, "2026-10-31", None),
    ({"payment_terms": "Half on order"}, None, "Half on order"),
    ({}, None, "No due date stated"),
])
async def test_an_amount_due_has_a_due_date_or_terms(client, fmt, fields, due, terms):
    auth, customer, ids = await _company(client)
    did = await doc(client, auth, "invoice", [line(100.0, ids["VAT20"])], contact_id=customer, **fields)
    await finalized(client, auth, did)
    read, _ = await _read(client, auth, did, fmt)
    assert (read.due_date, read.payment_terms) == (due, terms)


@pytest.mark.parametrize("fmt", FORMATS)
async def test_a_price_below_zero_is_stated_as_a_quantity_below_zero(client, fmt):
    auth, customer, ids = await _company(client)
    did = await doc(client, auth, "invoice", [
        line(100.0, ids["VAT20"]), line(-20.0, ids["VAT20"], quantity=2) | {"discount_pct": 10}], contact_id=customer)
    issued = await finalized(client, auth, did)
    read, _ = await _read(client, auth, did, fmt)
    assert [(ln.quantity, ln.price, ln.net) for ln in read.lines] == [(1, 100, 100), (-2, 18, -36)]
    assert read.total == D(str(issued["total"])) == D("76.80")
    # Our own import books the file at the same total.
    from celerp_docs.routes_share import einvoice_document
    assert D(str(einvoice_document(read)["total"])) == read.total


@pytest.mark.parametrize("fmt", FORMATS)
async def test_a_part_paid_discounted_invoice_with_tax_in_its_prices_states_the_invoices_own_figures(client, fmt):
    """120 and a line taking 12 off, both holding 20%, beside 100 exempt, less 10%: 97.20 is 81 and
    16.20 of tax, 90 is exempt, so 187.20 in all and 100 still due once 87.20 is paid."""
    auth, customer, ids = await _company(client)
    did = await doc(client, auth, "invoice", [line(120.0, ids["VAT20"]), line(-12.0, ids["VAT20"]),
                                              line(100.0, ids["Exempt, Article 132"])],
                    contact_id=customer, prices_include_tax=True, discount=10.0, discount_type="percentage")
    await finalized(client, auth, did)
    await pay(client, auth, did, 87.2)
    read, _ = await _read(client, auth, did, fmt)
    assert {(s.category, s.rate): (s.taxable, s.tax) for s in read.tax_subtotals} == {
        ("S", 20): (81, D("16.2")), ("E", 0): (90, 0)}
    assert [(row.quantity, row.net) for row in read.lines] == [(1, 100), (-1, -10), (1, 100)]
    assert (read.line_total, read.allowance_total, read.tax_exclusive) == (190, 19, 171)
    shown = ok(await client.get(f"/docs/{did}", headers=auth["headers"]))
    assert (read.total, read.tax_total, read.prepaid, read.payable) == tuple(
        D(str(shown[key])) for key in ("total", "tax", "amount_paid", "amount_outstanding")) == (
        D("187.2"), D("16.2"), D("87.2"), 100)
