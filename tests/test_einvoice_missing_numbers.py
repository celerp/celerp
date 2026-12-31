# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A file that leaves out a tax number its receiver needs is still given, and the document's page
says which number is missing and where to add it: the seller's (BR-CO-26, BR-S-02) and, under
reverse charge or on goods sold to another EU country, the buyer's (BR-AE-02, BR-IC-02). A company number kept under Other goes in the file as
the plain identifier (BT-29), which is all an invoice outside VAT asks for."""
from __future__ import annotations

import re
from html import unescape

import pytest

from l10n_b_support import company_tax_ids, ui, zz_company
from tax_money_support import code, codes, contact, doc, finalized, get, line, ok, patch_doc
from test_einvoice_conditional_terms import FORMATS, _read, _texts

NIF = {"scheme": "es-nif", "number": "ESB12345678", "label": "", "valid_from": None}
OTHER = {"scheme": "other", "number": "REG 77/1", "label": "", "valid_from": None}
SELLER, BUYER = "exchange.missing_seller_tax_id", "exchange.missing_buyer_tax_id"


async def _issued(client, session, category: str, company: list[dict], customer: list[dict] | None = None):
    auth = await zz_company(client, session, "zzES", "EUR")
    ids = await codes(client, auth, [code("Tax", 0.0 if category == "out_of_scope" else 21.0, category=category)])
    if company:
        ok(await company_tax_ids(client, auth, company))
    buyer = await contact(client, auth, "Buyer SA", "customer", customer)
    did = await doc(client, auth, "invoice", [line(100.0, ids["Tax"]["id"])], contact_id=buyer)
    assert "einvoice_missing" not in await get(client, auth, did)  # a draft has no file yet
    await finalized(client, auth, did)
    return auth, did


async def _page(auth, did: str) -> str:
    page = await ui(auth, "GET", f"/docs/{did}")
    assert page.status_code == 200, page.text
    return page.text


@pytest.mark.parametrize("category, company, customer, missing", [
    ("standard", [NIF], None, []),
    ("standard", [], None, ["seller_tax_id"]),
    ("standard", [OTHER], None, ["seller_tax_id"]),
    ("standard", [NIF | {"valid_from": "2099-01-01"}], None, ["seller_tax_id"]),
    ("out_of_scope", [], None, ["seller_tax_id"]),
    ("out_of_scope", [OTHER], None, []),
    ("reverse_charge", [NIF], None, ["buyer_tax_id"]),
    ("reverse_charge", [NIF], [NIF], []),
    ("reverse_charge", [], None, ["seller_tax_id", "buyer_tax_id"]),
    ("self_assessed_import", [NIF], None, ["buyer_tax_id"]),
    ("self_assessed_import", [NIF], [NIF], []),
])
async def test_the_page_names_each_number_the_file_lacks_and_the_file_is_given(
        client, session, category, company, customer, missing):
    from ui.i18n import t
    auth, did = await _issued(client, session, category, company, customer)
    assert (await get(client, auth, did)).get("einvoice_missing", []) == missing
    page = unescape(await _page(auth, did))
    for key in (SELLER, BUYER):
        assert (t(key) in page) is (key.removeprefix("exchange.missing_") in missing), key
    # The notice is there to be shown when a file is taken, not on every invoice opened.
    assert bool(re.search(r'<div (hidden id="einvoice-missing"|id="einvoice-missing" hidden)', page)) is bool(missing)
    assert page.count("getElementById('einvoice-missing')") == (2 if missing else 0)
    for fmt in FORMATS:
        await _read(client, auth, did, fmt)


@pytest.mark.parametrize("fmt", FORMATS)
async def test_a_number_kept_under_other_is_stated_as_the_plain_identifier(client, session, fmt):
    auth, did = await _issued(client, session, "standard", [OTHER])
    read, root = await _read(client, auth, did, fmt)
    assert read.seller.tax_id == OTHER["number"]
    assert OTHER["number"] in _texts(root, "ID")
    assert OTHER["number"] not in _texts(root, "CompanyID")  # never as a VAT number
    registrations = [el for el in root.iter() if el.tag.endswith("}SpecifiedTaxRegistration")]
    assert registrations == []
    # Beside the country's own number it adds nothing.
    ok(await company_tax_ids(client, auth, [NIF, OTHER]))
    read, root = await _read(client, auth, did, fmt)
    assert read.seller.tax_id == NIF["number"] and OTHER["number"] not in _texts(root, "ID")


async def test_a_number_no_file_can_hold_is_left_out_and_said(client, session):
    """An older number moved whole to Other can be longer than a file's reader takes."""
    from celerp.exchange.en16931 import from_document, missing_numbers
    stated = {"doc_type": "invoice", "currency": "EUR", "ref_id": "I1", "issue_date": "2026-10-01",
              "company_name": "Seller", "contact_company_name": "Buyer", "tax": "0", "total": "100",
              "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                              "taxes": [{"code": "O", "rate": 0, "amount": "0", "category": "out_of_scope"}]}]}
    for number, missing in (("REG 77/1", []), ("9" * 101, ["seller_tax_id"]), ("REG\n77", ["seller_tax_id"])):
        invoice = from_document(stated | {"company_plain_id": number})
        assert missing_numbers(invoice) == missing, number


async def test_the_notice_goes_once_the_number_is_added_where_it_says(client, session):
    auth, did = await _issued(client, session, "reverse_charge", [])
    page = await _page(auth, did)
    assert 'href="/finance/company-details"' in page.split('id="einvoice-missing"')[1].split("Bill to")[0]
    ok(await company_tax_ids(client, auth, [NIF]))
    ok(await patch_doc(client, auth, did, "contact_tax_id", "FR12345678901"))
    assert "einvoice_missing" not in await get(client, auth, did)
    assert 'id="einvoice-missing"' not in await _page(auth, did)
