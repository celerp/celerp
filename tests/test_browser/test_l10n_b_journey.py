# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""End to end on a demo company in the earlier shape, on the zzES fixture country with its
compliance module: the upgrade moves the free-text tax id and the banner counts it; dated tax
identities; a Spanish speaking contact in the Canary Islands with a NIF the module questions;
reverse charge and withholding invoices printed, shared and emailed in Spanish and downloaded as
UBL and CII; the UBL imported and booked by a second company; a credit note and a cash basis
payment; a tax return prepared, classified, exported, filed and amended, the lock date moving
forward only; and a viewer who reads all of it and changes none of it."""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import threading
import uuid

import httpx
import pytest

from l10n_b_support import company_tax_ids, patch_contact, patch_settings, settings, zz_company
from l10n_c_support import data_dir, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_legacy_support import old_contact, upgrade_identities
from tax_money_support import code, codes, doc, finalized, get, line, ok, pay, post
from test_l10n_tax_identities import _contact_tax_ids
from test_l10n_tax_returns import _old_invoice, _path, day, end, period
from test_migration_lifecycle import _member_token
from ui.i18n import t

from .conftest import set_session_cookies
from .test_from_items_tax_e2e import _seed_demo_items

pytestmark = pytest.mark.browser

RTYPE = "303"


def _run(api_server: str, step):
    """Run ``step(client, session)`` against the running API and the test database on its own
    thread, since the page's sync driver holds this thread's event loop."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def main():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session, \
                    httpx.AsyncClient(base_url=api_server, timeout=30) as client:
                return await step(client, session)
        finally:
            await engine.dispose()

    out: list = []
    errors: list[BaseException] = []

    def target():
        try:
            out.append(asyncio.run(main()))
        except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
            errors.append(exc)

    worker = threading.Thread(target=target)
    worker.start()
    worker.join()
    if errors:
        raise errors[0]
    return out[0]


async def _answered(session, company_id, tries: int = 100) -> bool:
    """Whether every statutory operation of the company has its answer, sending what is due until
    it does. The API server's own statutory loop runs in this process, so it may send an operation
    first or be mid-run when this call comes (``send_due`` then returns 0): the outcome is what
    counts, not which run made the call."""
    from sqlalchemy import func, select

    from celerp.compliance import operations
    from celerp.compliance.scheduler import _DUE, send_due
    from celerp.models.compliance import StatutoryOperationRow as Row

    for _ in range(tries):
        await send_due(dt.datetime.now(dt.timezone.utc))
        await session.rollback()
        due = operations.newest_rows().where(Row.company_id == company_id, Row.state.in_(_DUE)).subquery()
        if not await session.scalar(select(func.count()).select_from(due)):
            return True
        await asyncio.sleep(0.1)
    return False


def _tab(page, ui_server: str, token: str, path: str):
    ctx = page.context.browser.new_context(base_url=ui_server)
    set_session_cookies(ctx, token)
    ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
    tab = ctx.new_page()
    tab.goto(f"{ui_server}{path}", wait_until="domcontentloaded")
    return ctx, tab


def _text(page, ui_server: str, token: str, path: str) -> str:
    ctx, tab = _tab(page, ui_server, token, path)
    try:
        return tab.locator("body").inner_text()
    finally:
        ctx.close()


def test_l10n_b_journey(page, api_server, ui_server, zz_modules, data_dir, monkeypatch):  # noqa: F811 (fixture)
    from playwright.sync_api import expect

    from celerp.services.email import EmailResult

    sent: list[dict] = []

    async def _fake_send(**kwargs):
        sent.append(kwargs)
        return EmailResult(True, "test transport")

    monkeypatch.setattr("celerp.services.email.send_email", _fake_send)
    prev, older = period("zzES", -1), period("zzES", -2)

    # 0. The demo company in the earlier shape: one free-text tax id on the company and a contact.
    async def old_shape(client, session):
        from celerp.services.company_lock import locked_company

        auth = await zz_company(client, session, "zzES", "EUR")
        row = await locked_company(session, auth["company_id"])
        row.settings = {**row.settings, "tax_id": "B1234567X"}
        await session.commit()
        await old_contact(session, auth, "Distribuciones Norte", "12345678Z", "zzES")
        counts = await upgrade_identities(session, auth)
        return auth, counts, await settings(client, auth)

    auth, counts, company = _run(api_server, old_shape)
    token = auth["headers"]["Authorization"].removeprefix("Bearer ")
    with httpx.Client(base_url=api_server, headers=auth["headers"], timeout=30) as api:
        _seed_demo_items(api)
    assert counts == {"tax_identities_moved": 2, "tax_identities_to_check": 0}
    assert "tax_id" not in company and [r["number"] for r in company["tax_ids"]] == ["B1234567X"]
    ctx, tab = _tab(page, ui_server, token, "/")
    try:
        banner = tab.locator('a[href="/contacts"]').first
        expect(banner).to_contain_text("2")
    finally:
        ctx.close()

    # 1. Two dated identities; a contact with a NIF the module questions, saved with its message,
    #    a Canary Islands address and Spanish documents.
    async def identities(client, session):
        rows = [{"scheme": "es-nif", "number": "B1234567X", "label": "NIF", "valid_from": None},
                {"scheme": "es-nif", "number": "B7654321X", "label": "NIF", "valid_from": dt.date.today().isoformat()}]
        assert (await company_tax_ids(client, auth, rows)).status_code == 200
        r = await client.post("/crm/contacts", headers=auth["headers"],
                              json={"name": "Cliente Canarias", "contact_type": "customer"})
        cid = ok(r)["id"]
        body = ok(await _contact_tax_ids(client, auth, cid, [
            {"scheme": "es-nif", "number": "1234", "label": "NIF", "valid_from": None}]))
        ok(await client.post(f"/crm/contacts/{cid}/addresses", headers=auth["headers"], json={
            "address_type": "billing", "line1": "Calle Mayor 1", "is_default": True,
            "country": "ES", "subdivision": "ES-CN"}))
        ok(await patch_contact(client, auth, cid, {"document_language": {"new": "es"}}))
        return cid, body

    cid, saved = _run(api_server, identities)
    assert saved.get("tax_id_messages") == ["A NIF is 8 digits and a letter"], saved
    shown = _text(page, ui_server, token, f"/contacts/{cid}")
    assert "1234" in shown and "A NIF is 8 digits and a letter" in shown and "ES-CN" in shown

    # 2. Reverse charge and withholding invoices to that contact, the return's tagged codes,
    #    a credit note and a cash basis code paid in the next period.
    async def documents(client, session):
        h = auth["headers"]
        kept = ok(await client.get("/companies/me/taxes", headers=h))
        saved = await codes(client, auth, [
            *kept, code("Reverse charge", 0.0, "sales", "reverse_charge"),
            code("IVA 303", 21, "sales", report_tags=["es_303_03"]),
            code("IVA caja", 21, "sales", cash_basis=True, report_tags=["es_303_03"])])
        rc, iva, caja = (saved[n]["id"] for n in ("Reverse charge", "IVA 303", "IVA caja"))
        reverse = await finalized(client, auth, await doc(client, auth, "invoice", [line(400.0, rc)],
                                                          contact_id=cid, issue_date=day(-1)))
        irpf = await finalized(client, auth, await doc(client, auth, "invoice", [
            line(100.0, iva, "zzes-irpf-15")], contact_id=cid, issue_date=day(-1)))
        await finalized(client, auth, await doc(client, auth, "credit_note", [line(50.0, iva)],
                                                contact_id=cid, issue_date=day(-1, 20)))
        cash = await finalized(client, auth, await doc(client, auth, "invoice", [line(200.0, caja)],
                                                       contact_id=cid, issue_date=day(-2)))
        ok(await pay(client, auth, cash["id"], 242.0, date=day(-1, 5)))
        draft = await doc(client, auth, "invoice", [line(10.0, iva)], contact_id=cid, issue_date=day(-1, 30))
        refused = await client.get(f"/docs/{draft}/ubl", headers=h)
        downloads = {fmt: await client.get(f"/docs/{irpf['id']}/{fmt}", headers=h) for fmt in ("ubl", "cii")}
        ok(await post(client, auth, f"/docs/{irpf['id']}/send", {"sent_to": "cliente@shop.example"}))
        share = ok(await post(client, auth, f"/docs/{irpf['id']}/share"))["token"]
        share_page = await client.get(f"/share/{share}")
        pdf = await client.get(f"/docs/{irpf['id']}/pdf", headers=h)

        # A second company imports the UBL and books it.
        other = await zz_company(client, session, "zzES", "EUR")
        r = await client.post("/docs/import-einvoice", headers=other["headers"], follow_redirects=False,
                              files={"file": ("factura.xml", downloads["ubl"].content, "application/xml")})
        assert r.status_code == 302, r.text
        rid = r.headers["location"].rsplit("/", 1)[-1]
        booked = ok(await client.post(f"/docs/received/{rid}/book", headers=other["headers"]))
        bill = await get(client, other, booked["id"])
        old = await _old_invoice(session, auth, day(-1, 25))
        return {"reverse": reverse, "irpf": irpf, "draft": draft, "refused": refused, "downloads": downloads,
                "share_page": share_page, "pdf": pdf, "bill": bill, "old": old}

    d = _run(api_server, documents)
    assert d["refused"].status_code == 409 and "Issue the invoice first" in d["refused"].text
    for fmt, r in d["downloads"].items():
        assert r.status_code == 200 and r.content.lstrip().startswith(b"<?xml"), (fmt, r.text)
        assert d["irpf"]["ref_id"] in r.text, fmt
    assert d["pdf"].status_code == 200 and d["pdf"].content.startswith(b"%PDF")
    assert d["share_page"].status_code == 200 and "Factura" in d["share_page"].text
    assert sent and t("documents.withheld", lang="es") not in sent[-1].get("subject", "")
    assert "Factura" in sent[-1]["subject"] and "Hi " not in sent[-1].get("body", "")
    assert d["bill"]["doc_type"] == "bill" and abs(float(d["bill"]["total"]) - float(d["irpf"]["total"])) < 0.01
    printed = _text(page, ui_server, token, f"/docs/{d['irpf']['id']}/print")
    assert "factura" in printed.lower() and t("documents.withheld", lang="es").lower() in printed.lower()
    assert "B1234567X" in printed and "1234" in printed
    reverse_printed = _text(page, ui_server, token, f"/docs/{d['reverse']['id']}/print")
    assert "article 84" in reverse_printed.lower() or "inversión del sujeto pasivo" in reverse_printed.lower()
    ctx, tab = _tab(page, ui_server, token, f"/docs/{d['irpf']['id']}")
    try:
        expect(tab.get_by_text(t("doc.download_ubl"), exact=True)).to_be_visible()
        expect(tab.get_by_text(t("doc.download_cii"), exact=True)).to_be_visible()
    finally:
        ctx.close()

    # 3. The return: prepare, classify the old untagged line, exclude, Unmark one, boxes tied to
    #    the tax accounts, export, file; the lock date moves; a period edit is refused; amend;
    #    the earlier period files and the later lock stays.
    ctx, tab = _tab(page, ui_server, token, f"/reports/tax-returns?type={RTYPE}")
    try:
        expect(tab.get_by_text(prev).first).to_be_visible()
        tab.goto(f"{ui_server}/reports/tax-returns/{RTYPE}/{prev}", wait_until="domcontentloaded")
        tab.get_by_role("button", name="Prepare").click()
        expect(tab.get_by_text(d["old"].removeprefix("doc:")).first).to_be_visible()
        tab.locator("#tax-return-unclassified .bulk-select").first.check()
        bar = tab.locator("#bulkbar-tax-return-unclassified")
        expect(bar.locator(".bulk-action-select")).to_be_visible()
        expect(bar.locator("option", has_text=t("tax_return.btn_classify"))).to_have_count(1)
    finally:
        ctx.close()

    async def returns(client, session):
        lines = _path(RTYPE, prev, "lines")
        ret = ok(await post(client, auth, _path(RTYPE, prev, "prepare")))
        iva = next(c["id"] for c in ok(await client.get("/companies/me/taxes", headers=auth["headers"]))
                   if c["name"] == "IVA 303")
        ok(await post(client, auth, f"{lines}/classify", {"doc_id": d["old"], "line_index": 0, "code_id": iva,
                                                          "digest": ret["digest"]}))
        ret = ok(await post(client, auth, _path(RTYPE, prev, "prepare")))
        ok(await post(client, auth, f"{lines}/unmark", {"doc_id": d["old"], "line_index": 0,
                                                        "digest": ret["digest"]}))
        ret = ok(await post(client, auth, _path(RTYPE, prev, "prepare")))
        ok(await post(client, auth, f"{lines}/exclude", {"doc_id": d["old"], "line_index": 0,
                                                         "reason": "Not ours", "digest": ret["digest"]}))
        ret = ok(await post(client, auth, _path(RTYPE, prev, "prepare")))
        exported = await client.get(_path(RTYPE, prev, "export"), headers=auth["headers"])
        # A return is filed once the module's credential is stored: without one nothing could be sent.
        ok(await store_credential(client, auth, "celerp_l10n_zzes"))
        filed = ok(await post(client, auth, _path(RTYPE, prev, "file"), {"idempotency_key": uuid.uuid4().hex, "digest": ret["digest"]}))
        lock_after = ok(await client.get("/accounting/period-lock", headers=auth["headers"])).get("lock_date")
        edit = await post(client, auth, f"/docs/{d['draft']}/finalize")
        # The authority answers the filing before it is amended.
        assert await _answered(session, auth["company_id"])
        again = ok(await post(client, auth, _path(RTYPE, prev, "prepare")))
        amended = ok(await post(client, auth, _path(RTYPE, prev, "amend"),
                                {"idempotency_key": uuid.uuid4().hex, "reason": "Corrected credit note", "digest": again["digest"]}))
        early = ok(await post(client, auth, _path(RTYPE, older, "prepare")))
        early_filed = ok(await post(client, auth, _path(RTYPE, older, "file"), {"idempotency_key": uuid.uuid4().hex, "digest": early["digest"]}))
        lock_end = ok(await client.get("/accounting/period-lock", headers=auth["headers"])).get("lock_date")
        return ret, exported, filed, lock_after, edit, amended, early_filed, lock_end

    ret, exported, filed, lock_after, edit, amended, early_filed, lock_end = _run(api_server, returns)
    assert ret["unclassified"] == [] and [e["doc_id"] for e in ret["excluded"]] == [d["old"]]
    # Every tax account's movement is placed: in the boxes, on the excluded line, or settled.
    assert all(round(r["boxes"] + r["excluded"] + r["settled"], 2) == r["ledger"]
               for r in ret["reconciliation"].values()), ret["reconciliation"]
    assert ret["reconciliation"]["tax_output"]["excluded"] > 0, ret["reconciliation"]
    box = next(b for b in ret["boxes"] if b["box"] == "03")
    # The tagged invoice, less the credit note, plus the cash basis invoice's paid share.
    assert (box["base"], box["tax"]) == (250.0, 52.5), box
    assert exported.status_code == 200 and exported.content
    assert filed["status"] == "filed" and lock_after == end(-1)
    assert edit.status_code in (409, 422) and "error.period_locked" in edit.text, edit.text
    assert amended["status"] == "amended"
    assert early_filed["status"] == "filed" and lock_end == end(-1)

    # 4. A viewer reads the documents and changes nothing.
    async def viewer(client, session):
        vtoken = await _member_token(session, auth["company_id"], "viewer", f"viewer-{uuid.uuid4().hex[:6]}@x.example")
        vh = {"Authorization": f"Bearer {vtoken}"}
        reads = [(await client.get(p, headers=vh)).status_code
                 for p in (f"/docs/{d['irpf']['id']}", f"/docs/{d['irpf']['id']}/ubl", f"/docs/{d['irpf']['id']}/cii")]
        edits = [
            (await client.patch(f"/crm/contacts/{cid}", headers=vh,
                                json={"fields_changed": {"document_language": {"new": "en"}}})).status_code,
            (await patch_settings(client, auth, {"document_language": "en"}, headers=vh)).status_code,
            (await client.post(f"/docs/{d['irpf']['id']}/send", headers=vh, json={"sent_to": "x@shop.example"})).status_code,
            (await client.post("/docs/import-einvoice", headers=vh,
                               files={"file": ("f.xml", d["downloads"]["ubl"].content, "application/xml")})).status_code,
            (await client.post(_path(RTYPE, prev, "prepare"), headers=vh)).status_code,
            (await client.post(_path(RTYPE, prev, "amend"), headers=vh, json={"idempotency_key": uuid.uuid4().hex, "reason": "x", "digest": "0" * 64})).status_code,
        ]
        return vtoken, reads, edits

    vtoken, reads, edits = _run(api_server, viewer)
    assert reads == [200, 200, 200] and edits == [403] * len(edits), (reads, edits)
    ctx, tab = _tab(page, ui_server, vtoken, f"/docs/{d['irpf']['id']}")
    try:
        expect(tab.get_by_text(t("doc.download_ubl"), exact=True)).to_be_visible()
    finally:
        ctx.close()
