# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A file our own import refuses is never sent. The terms EN 16931 makes mandatory and our
readers refuse when absent or blank (BT-1 the number, BT-2 the issue date, BT-27 the seller's
name, BT-44 the buyer's name, BT-126 a line's id) are refused by check() exactly as the readers
refuse them, and an issued document lacking one is refused before any file is written, naming
what is missing in the user's words: through the API download, the page's download and so the
assistant's download link, all of which serve the one exported() call."""
from __future__ import annotations

import dataclasses
from xml.etree.ElementTree import fromstring, tostring

import pytest

from celerp.exchange import cii, ubl
from celerp.exchange.en16931 import Unexportable, Unreadable, check, exported
from l10n_b_support import ui, zz_company
from tax_money_support import code, codes, contact, doc, finalized, line, patch_doc

KINDS = ("invoice", "credit_note")
FORMATS = {"ubl": ubl, "cii": cii}
TERMS = ("BT-1", "BT-2", "BT-27", "BT-44", "BT-126")


def _doc(kind: str, **fields) -> dict:
    return {"doc_type": kind, "currency": "EUR", "ref_id": "I1", "issue_date": "2026-10-01", "status": "final",
            "company_name": "Seller", "contact_company_name": "Buyer",
            "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
            "tax": "21.00", "total": "121.00",
            "line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "line_total": 100,
                            "taxes": [{"code": "S", "rate": 21, "amount": "21.00", "category": "standard"}]}],
            **fields}


def _with(invoice, term: str, value: str):
    """``invoice`` with the term set to ``value``."""
    if term == "BT-1":
        return dataclasses.replace(invoice, number=value)
    if term == "BT-2":
        return dataclasses.replace(invoice, issue_date=value)
    if term == "BT-27":
        return dataclasses.replace(invoice, seller=dataclasses.replace(invoice.seller, name=value))
    if term == "BT-44":
        return dataclasses.replace(invoice, buyer=dataclasses.replace(invoice.buyer, name=value))
    return dataclasses.replace(invoice, lines=(dataclasses.replace(invoice.lines[0], id=value), *invoice.lines[1:]))


_UBL = {"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
        "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"}
_CII = {"rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
        "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
_TRADE = "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement"
# Where each term sits, as (parent path, element) to drop it whole, from the two syntaxes' bindings.
_PLACES = {
    "ubl": {"BT-1": (".", "cbc:ID"), "BT-2": (".", "cbc:IssueDate"),
            "BT-27": ("cac:AccountingSupplierParty/cac:Party", "cac:PartyLegalEntity"),
            "BT-44": ("cac:AccountingCustomerParty/cac:Party", "cac:PartyLegalEntity"),
            "BT-126": ("cac:{kind}Line", "cbc:ID")},
    "cii": {"BT-1": ("rsm:ExchangedDocument", "ram:ID"), "BT-2": ("rsm:ExchangedDocument", "ram:IssueDateTime"),
            "BT-27": (f"{_TRADE}/ram:SellerTradeParty", "ram:Name"),
            "BT-44": (f"{_TRADE}/ram:BuyerTradeParty", "ram:Name"),
            "BT-126": ("rsm:SupplyChainTradeTransaction/ram:IncludedSupplyChainTradeLineItem/"
                       "ram:AssociatedDocumentLineDocument", "ram:LineID")},
}


def _without(fmt: str, kind: str, data: bytes, term: str) -> bytes:
    """The written file ``data`` with the element holding ``term`` removed."""
    ns = _UBL if fmt == "ubl" else _CII
    root = fromstring(data)
    parent_path, tag = _PLACES[fmt][term]
    parent = root if parent_path == "." else root.find(
        parent_path.format(kind="CreditNote" if kind == "credit_note" else "Invoice"), ns)
    parent.remove(parent.find(tag, ns))
    return tostring(root)


def _missing(exc: Unreadable) -> str:
    assert exc.refusal["message_key"] == "exchange.unreadable.missing", exc.refusal
    return exc.refusal["params"]["term"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("fmt", sorted(FORMATS))
@pytest.mark.parametrize("term", TERMS)
@pytest.mark.parametrize("value", ["", "  ", None])
def test_check_refuses_a_mandatory_term_exactly_as_our_import_refuses_it(kind, fmt, term, value):
    """Each mandatory term absent (None: the element is not in the file) or blank: our import
    refuses the file naming the term, and check() refuses the invoice naming the same term."""
    invoice = exported(_doc(kind), "d1")
    writer = FORMATS[fmt]
    if value is None:
        data = _without(fmt, kind, writer.write(invoice), term)
    else:
        invoice = _with(invoice, term, value)
        data = writer.write(invoice)
    with pytest.raises(Unreadable) as read:
        writer.read(data)
    assert _missing(read.value) == term
    with pytest.raises(Unreadable) as checked:
        check(invoice if value is not None else _with(invoice, term, ""))
    assert _missing(checked.value) == term


@pytest.mark.parametrize("kind", KINDS)
def test_check_passes_every_invoice_our_import_reads(kind):
    """The other direction: a complete file is read, and check() passes the invoice it reads."""
    invoice = exported(_doc(kind), "d1")
    for writer in FORMATS.values():
        read = writer.read(writer.write(invoice))
        check(read)
        assert read == invoice


# Each document field the term is written from, emptied, with the catalog message that names it.
_DOC_GAPS = {
    "BT-1": ({"ref_id": "", "doc_number": ""}, "exchange.err_no_number"),
    "BT-2": ({"issue_date": ""}, "exchange.err_no_issue_date"),
    "BT-27": ({"company_name": " "}, "exchange.err_no_seller"),
    "BT-44": ({"contact_company_name": "", "contact_name": "  "}, "exchange.err_no_customer"),
}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("term", sorted(_DOC_GAPS))
def test_exported_refuses_a_document_missing_a_mandatory_term_in_the_users_words(kind, term):
    """exported refuses before any file is written, naming what is missing in plain words (no
    EN 16931 term number) and the way out."""
    fields, key = _DOC_GAPS[term]
    with pytest.raises(Unexportable) as refused:
        exported(_doc(kind, **fields), "d1")
    assert refused.value.detail["message_key"] == key, refused.value.detail
    assert "BT-" not in refused.value.detail["message"], refused.value.detail


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_an_invoice_with_no_customer_is_refused_or_exports_a_file_our_import_reads(client, session, fmt):
    """The reviewer's counterexample (audit 76d84 F1), as written."""
    from celerp.exchange.en16931 import Unreadable
    auth = await zz_company(client, session, "zzES", "EUR")
    c = await codes(client, auth, [code("iva", 21, "sales")])
    did = await doc(client, auth, "invoice", [line(100.0, c["iva"]["id"])])
    await finalized(client, auth, did)
    r = await client.get(f"/docs/{did}/{fmt}", headers=auth["headers"])
    if r.status_code == 422:
        return  # refused naming the document: the contract holds
    assert r.status_code == 200, r.text
    try:
        {"ubl": ubl, "cii": cii}[fmt].read(r.content)
    except Unreadable as exc:
        pytest.fail(f"exported 200, and our own import refuses the file: {exc}")
    imported = await client.post("/docs/import-einvoice", headers=auth["headers"], files={"file": (f"x.{fmt}.xml", r.content, "application/xml")})
    assert imported.status_code in (200, 302), imported.text


@pytest.mark.parametrize("kind", KINDS)
async def test_a_document_with_no_customer_is_refused_at_every_download_until_the_customer_is_added(client, session, kind):
    """An issued invoice or credit note with no customer: the API download (UBL and CII) and the
    page's download (the link the assistant hands out) answer the same refusal naming the
    customer; once the customer is added, each downloads a file our own import reads and books."""
    auth = await zz_company(client, session, "zzES", "EUR")
    c = await codes(client, auth, [code("iva", 21, "sales")])
    did = await doc(client, auth, kind, [line(100.0, c["iva"]["id"])])
    await finalized(client, auth, did)
    for fmt in FORMATS:
        r = await client.get(f"/docs/{did}/{fmt}", headers=auth["headers"])
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["message_key"] == "exchange.err_no_customer", r.text
        page = await ui(auth, "GET", f"/docs/{did}/{fmt}.xml")
        assert page.status_code == 422 and "customer" in page.text and "BT-44" not in page.text, page.text
    cid = await contact(client, auth, "Buyer SL", "customer")
    assert (await patch_doc(client, auth, did, "contact_id", cid)).status_code == 200
    for fmt, reader in FORMATS.items():
        r = await client.get(f"/docs/{did}/{fmt}", headers=auth["headers"])
        assert r.status_code == 200, r.text
        assert reader.read(r.content).buyer.name == "Buyer SL"
        page = await ui(auth, "GET", f"/docs/{did}/{fmt}.xml")
        assert page.status_code == 200 and page.content == r.content
