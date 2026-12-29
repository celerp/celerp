# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Printed documents in the document language with the country's legal layout: the language is
the contact's, else the company's, else English, and an issued document keeps it; print, PDF and
the share page render one layout with the pack title, both parties' tax identities, the tax
summary by rate and component, Withheld and Amount payable, and the pack's reverse charge
wording."""
from __future__ import annotations

from l10n_b_support import company_tax_ids, patch_contact, patch_settings, pdf_text, ui, zz_company
from tax_money_support import code, codes, contact, doc, finalized, get, line, ok
from ui.i18n import t


async def _printed(client, auth, doc_id: str) -> list[str]:
    """The document's print view and its PDF, as text."""
    printed = await ui(auth, "GET", f"/docs/{doc_id}/print")
    assert printed.status_code == 200, printed.text
    pdf = await client.get(f"/docs/{doc_id}/pdf", headers=auth["headers"])
    assert pdf.status_code == 200, pdf.text
    return [printed.text, pdf_text(pdf.content)]


async def _language_contact(client, auth, name: str, lang: str | None) -> str:
    cid = await contact(client, auth, name, "customer")
    if lang is not None:
        r = await patch_contact(client, auth, cid, {"document_language": {"new": lang}})
        assert r.status_code == 200, r.text
    return cid


async def _issued_language(client, auth, cid: str) -> str:
    return (await finalized(client, auth, await doc(client, auth, "invoice", [line(10.0)], contact_id=cid)))[
        "document_language"]


async def test_document_language_default_and_override(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    plain = await _language_contact(client, auth, "Plain", None)
    assert await _issued_language(client, auth, plain) == "en"

    assert (await patch_settings(client, auth, {"document_language": "es"})).status_code == 200
    french = await _language_contact(client, auth, "Client FR", "fr")
    assert await _issued_language(client, auth, plain) == "es"
    assert await _issued_language(client, auth, french) == "fr"

    # Clearing the contact's choice falls back to the company's.
    assert (await patch_contact(client, auth, french, {"document_language": {"new": None}})).status_code == 200
    assert await _issued_language(client, auth, french) == "es"

    # V3: a language the app does not have is refused, naming it.
    for r in (await patch_settings(client, auth, {"document_language": "xx"}),
              await patch_contact(client, auth, plain, {"document_language": {"new": "xx"}})):
        assert r.status_code == 422 and "xx" in r.text, r.text


async def test_document_language_pickers_on_company_and_contact_pages(client, session):
    """Company Details and the contact page each offer the language as a click-to-edit picker; an
    empty choice on the contact clears it back to the company's."""
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", None)

    editor = await ui(auth, "GET", "/settings/company/document_language/edit")
    assert editor.status_code == 200 and 'value="es"' in editor.text, editor.text
    saved = await ui(auth, "PATCH", "/settings/company/document_language", data={"value": "es"})
    assert saved.status_code == 200 and "Español" in saved.text, saved.text
    assert await _issued_language(client, auth, cid) == "es"

    editor = await ui(auth, "GET", f"/contacts/{cid}/field/document_language/edit")
    assert editor.status_code == 200 and 'value="fr"' in editor.text, editor.text
    saved = await ui(auth, "PATCH", f"/contacts/{cid}/field/document_language", data={"value": "fr"})
    assert saved.status_code == 200 and "Français" in saved.text, saved.text
    assert await _issued_language(client, auth, cid) == "fr"
    cleared = await ui(auth, "PATCH", f"/contacts/{cid}/field/document_language", data={"value": ""})
    assert cleared.status_code == 200 and t("contacts.company_default") in cleared.text, cleared.text
    assert await _issued_language(client, auth, cid) == "es"


async def test_document_language_frozen_on_issue(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", "es")
    inv = await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21")], contact_id=cid)
    assert (await finalized(client, auth, inv))["document_language"] == "es"

    assert (await patch_contact(client, auth, cid, {"document_language": {"new": "en"}})).status_code == 200
    assert (await get(client, auth, inv))["document_language"] == "es"
    for text in await _printed(client, auth, inv):
        assert "Factura" in text


async def test_pdf_renders_document_language(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", "es")
    inv = await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21")], contact_id=cid)
    for text in await _printed(client, auth, inv):
        assert "Factura" in text
        for key in ("th.description", "th.qty"):
            assert t(key, lang="es") in text and t(key, lang="en") not in text, key


async def test_share_page_renders_document_language(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", "es")
    inv = await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21")], contact_id=cid)
    await finalized(client, auth, inv)
    token = ok(await client.post(f"/docs/{inv}/share", headers=auth["headers"]))["token"]
    page = await client.get(f"/share/{token}")
    assert page.status_code == 200, page.text
    assert "Factura" in page.text and t("th.description", lang="es") in page.text
    assert "IVA 21%" in page.text and "21.00" in page.text


async def test_pack_legal_title_and_tax_summary(client, session):
    auth = await zz_company(client, session)
    assert (await company_tax_ids(client, auth, [
        {"scheme": "ph-tin", "number": "111111111", "label": "TIN", "valid_from": None}])).status_code == 200
    cid = await contact(client, auth, "Buyer PH", "customer", tax_ids=[
        {"scheme": "ph-tin", "number": "333333333", "label": "TIN", "valid_from": None}])
    inv = await doc(client, auth, "invoice", [line(100.0, "zzph-vat-12"), line(200.0, "zzph-vat-12-inter")],
                    contact_id=cid)
    for text in await _printed(client, auth, inv):
        assert "Sales Invoice" in text
        assert "111111111" in text and "333333333" in text
        # One summary row per rate and component, each with its own tax.
        assert "VAT 12%" in text and "12.00" in text
        assert "VAT 12% interregional" in text and "24.00" in text


async def _with_reverse_charge(client, auth) -> str:
    kept = ok(await client.get("/companies/me/taxes", headers=auth["headers"]))
    saved = await codes(client, auth, [*kept, code("Reverse charge", 0.0, "sales", "reverse_charge")])
    return saved["Reverse charge"]["id"]


async def test_reverse_charge_wording_printed(client, session):
    es = await zz_company(client, session, "zzES", "EUR")
    inv = await doc(client, es, "invoice", [line(100.0, await _with_reverse_charge(client, es))],
                    contact_id=await contact(client, es, "Buyer EU", "customer"))
    for text in await _printed(client, es, inv):
        assert "Reverse charge: article 84 of the VAT law." in text

    # A pack with no reverse charge wording prints none and still prints.
    et = await zz_company(client, session, "zzET", "ETB")
    inv = await doc(client, et, "invoice", [line(100.0, await _with_reverse_charge(client, et))],
                    contact_id=await contact(client, et, "Buyer", "customer"))
    for text in await _printed(client, et, inv):
        assert "article 84" not in text and "reverse charge:" not in text.lower()


def test_reverse_charge_on_the_shipping_alone_prints_the_wording():
    from celerp.output.layout import legal_notes

    doc = {"document_language": "es", "line_items": [{"taxes": [{"category": "standard"}]}],
           "shipping_taxes": [{"category": "reverse_charge"}],
           "legal": {"strings": {"reverse_charge": {"en": "Reverse charge.", "es": "Inversión del sujeto pasivo."}}}}
    assert legal_notes(doc) == ["Inversión del sujeto pasivo."]
    assert legal_notes({**doc, "shipping_taxes": []}) == []


async def test_withheld_amount_payable_on_print(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    inv = await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21", "zzes-irpf-15")],
                    contact_id=await contact(client, auth, "Cliente", "customer"))
    for text in await _printed(client, auth, inv):
        assert t("documents.withheld") in text and "15.00" in text
        assert t("documents.amount_payable") in text and "106.00" in text

    # Nothing withheld: neither row prints.
    plain = await doc(client, auth, "invoice", [line(100.0, "zzes-iva-21")],
                      contact_id=await contact(client, auth, "Otro", "customer"))
    for text in await _printed(client, auth, plain):
        assert t("documents.withheld") not in text and t("documents.amount_payable") not in text


def test_withheld_and_payable_at_the_currency_places():
    from decimal import Decimal

    from celerp.output.layout import withheld_amounts
    from celerp.services.doc_balance import amount_due

    # A 3-place currency: 0.004 withheld off 1.000 is withheld and leaves 0.996 to pay.
    kwd = {"currency": "KWD", "total": 1.0, "withheld": 0.004}
    assert withheld_amounts(kwd, 1.0, "KWD") == {"withheld": Decimal("0.004"), "payable": Decimal("0.996")}
    # The payable is the stored amount due exactly, not a float difference (0.3 - 0.1).
    usd = {"currency": "USD", "total": 0.3, "withheld": 0.1}
    assert withheld_amounts(usd, 0.3, "USD")["payable"] == amount_due(usd) == Decimal("0.2")
    # Under the currency's smallest unit nothing is withheld: JPY 0.4 prints no rows.
    assert withheld_amounts({"total": 100.0, "withheld": 0.4}, 100.0, "JPY") is None
    assert withheld_amounts({"total": 100.0, "withheld": 0.004}, 100.0, "USD") is None


def test_tax_rows_must_add_up_at_the_currency_places():
    from celerp.tax_regimes import tax_summary

    # KWD keeps 3 places: rows of 1.000 against a stored tax of 1.004 do not add up, so the
    # stored tax is the one row; at 2 places (USD) the same 0.004 is under a cent and the rows stand.
    def doc(currency):
        return {"currency": currency, "tax": 1.004, "line_items": [
            {"taxes": [{"code": "VAT", "rate": 5.0, "amount": 0.5}]},
            {"taxes": [{"code": "VAT", "rate": 5.0, "amount": 0.5}]}]}
    assert [r["amount"] for r in tax_summary(doc("KWD"))] == [1.004]
    assert [(r["name"], r["amount"]) for r in tax_summary(doc("USD"))] == [("VAT", 1.0)]


async def test_doc_email_in_document_language(client, session, monkeypatch):
    import asyncio

    from celerp.services.email import EmailResult
    from ui.i18n import _DOC_TYPE_LABEL_KEYS

    captured: dict = {}
    done = asyncio.Event()

    async def _fake(to, subject, body_html, body_text="", **kw):
        captured.update(subject=subject, html=body_html, text=body_text)
        done.set()
        return EmailResult(True, "test transport")

    monkeypatch.setattr("celerp.services.email.send_email", _fake)
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = await _language_contact(client, auth, "Cliente", "es")
    doc_id = (await finalized(client, auth, await doc(client, auth, "invoice", [line(10.0)], contact_id=cid)))["id"]

    ok(await client.post(f"/docs/{doc_id}/send", headers=auth["headers"], json={"sent_to": "cliente@shop.example"}))
    await asyncio.wait_for(done.wait(), timeout=5)
    label_es = t(_DOC_TYPE_LABEL_KEYS["invoice"], lang="es")
    assert label_es != t(_DOC_TYPE_LABEL_KEYS["invoice"], lang="en")
    assert label_es in captured["subject"], captured["subject"]
    assert t(_DOC_TYPE_LABEL_KEYS["invoice"], lang="en") not in captured["subject"]
    assert not captured["text"].startswith("Hi "), captured["text"]
    assert "Amount:" not in captured["text"] and "Amount:" not in captured["html"]
