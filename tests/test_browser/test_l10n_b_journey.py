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
from test_l10n_c_backup_lifecycle import (_IDENTITY, MANUAL_RETURN, NIF, RETURN, SUBMISSION, _governed_company,
                                         _calendar, _converged, _held_events, _recorded, _recorded_company, _recovery,
                                         _return_copy, _shown, _nif_rows, _storage, _stored_submission,
                                         _submission, _written)
from test_l10n_c_issuance import _authority  # noqa: F401 (fixture)
from test_l10n_tax_returns import _old_invoice, _path, day, end, period
from test_migration_lifecycle import _member_token

from celerp.compliance import RETURNS_PATH
from ui.i18n import t

from .conftest import htmx_idle, set_session_cookies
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
        tab.locator(".doc-actions-left .doc-more > summary").click()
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
        tab.locator(".doc-actions-left .doc-more > summary").click()
        expect(tab.get_by_text(t("doc.download_ubl"), exact=True)).to_be_visible()
    finally:
        ctx.close()


# The recovery journeys of a restored company's past period: each drives the return page and
# checks what the one write left in storage (``_written``), or that a refusal left storage as it was.
_JOURNEYS = {"record an original unprepared": "zzES", "rejected then accepted original": "zzPH",
             "amendment after a rejected amendment": "zzES", "amendment of a hand filing": "zzPH",
             "historical boxes": "zzPH", "historical and current figures": "zzES",
             "reconcile then record": "zzES", "stale context": "zzPH", "duplicate reference": "zzES"}
_RETURN_OF = {"zzES": RETURN, "zzPH": MANUAL_RETURN}


def _db(api_server: str, step):
    """``step(client, engine)`` against the running API and the test database."""
    return _run(api_server, lambda client, session: step(client, session.bind))


def _record_form(tab):
    """The return page's record form, opened."""
    form = tab.locator("#tax-return form[hx-post$='/record']")
    tab.locator("#tax-return details:has(form[hx-post$='/record']) > summary").click()
    return form


def _hidden(form, name: str) -> str:
    return form.locator(f"input[name={name}]").input_value()


def _box_row(form, i: int):
    return form.locator("tr[data-box-row]").nth(i)


def _fill(form, reference: str, outcome: str = "accepted", day: str | None = None, confirmed: bool = True) -> dict:
    """Fill the record form as a person does; answers the request it will send, read from the form."""
    from celerp.services.business_time import business_today

    day = day or business_today(None).isoformat()
    form.locator("input[name=submitted_on]").fill(day)
    form.locator("input[name=reference]").fill(reference)
    form.locator("select[name=outcome]").select_option(outcome)
    form.locator("input[name=figures_confirmed]").set_checked(confirmed)
    return {"idempotency_key": _hidden(form, "idempotency_key"), "kind": _hidden(form, "kind"),
            "submitted_on": day, "reference": reference, "outcome": outcome}


def _send(tab, form):
    with tab.expect_response(lambda r: r.url.endswith("/record") and r.request.method == "POST") as answer:
        form.locator("button[type=submit]").click()
    htmx_idle(tab)
    return answer.value


def _set_box(row, box: str, label: str, base: str, tax: str) -> None:
    for name, value in (("box", box), ("label", label), ("base", base), ("tax", tax)):
        row.locator(f"input[name={name}]").fill(value)


_HISTORICAL = [("H-1", "Output tax as filed then", "0", "-12.50"), ("H-2", "Input tax as filed then", "-100.25", "0.00")]


@pytest.mark.parametrize("journey", list(_JOURNEYS))
def test_recovery_recording_journeys(page, api_server, ui_server, zz_modules, data_dir, _authority,  # noqa: F811
                                     journey):
    """A restored company's past period, through the return page: the record form offers an
    original while the return does not stand as submitted and an amendment of the accepted
    submission once it does, under the fingerprint of the history shown; it takes the figures of
    the time or confirms the ones shown; it waits while a submission's answer is unknown, and
    after a stale refusal shows the refreshed history with the figures typed kept. Each write is
    read back from storage."""
    from decimal import Decimal

    from playwright.sync_api import expect

    import celerp_l10n_zzes.compliance as zzes

    country = _JOURNEYS[journey]
    path, identity = _RETURN_OF[country], _IDENTITY[_RETURN_OF[country]]
    storage = lambda company: _db(api_server, lambda c, e: _storage(e, company["company_id"], path))  # noqa: E731
    shown = lambda company: _db(api_server, lambda c, e: _shown(c, company, path))  # noqa: E731

    async def setup(client, engine):
        company, baseline, op = None, None, None
        if journey == "reconcile then record":
            # A filing sent before the backup whose answer never came: the copy carries it unanswered.
            auth = await _governed_company(engine, client, "zzES")
            assert (await company_tax_ids(client, auth, _nif_rows([(NIF, None)]))).status_code == 200
            zzes.SCRIPT.update({"send": "timeout", "query": "timeout"})
            try:
                _, r = await _submission(client, auth, "file", path)
                assert r.status_code == 200 and r.json()["operation_id"], r.text[:300]
                company = await _return_copy(engine, client, auth)
            finally:
                zzes.SCRIPT.clear()
            op = (await _shown(client, company, path))["filed"]["operation_id"]
        else:
            company = await _recorded_company(engine, client, country)
        if journey in ("amendment after a rejected amendment", "duplicate reference"):
            baseline = await _recorded(client, company, path, "REC-1")
            if journey != "duplicate reference":
                await _recorded(client, company, path, "REC-2", outcome="rejected")
        elif journey == "amendment of a hand filing":
            fingerprint = (await _recovery(client, company, path))["fingerprint"]
            body, r = await _submission(client, company, "file", path, reconciled=fingerprint)
            assert r.status_code == 200 and not r.json().get("operation_id"), r.text[:300]
            baseline = SUBMISSION + body["idempotency_key"]
        elif journey == "historical and current figures":
            boxes = [{"box": b, "label": label, "base": base, "tax": tax} for b, label, base, tax in _HISTORICAL]
            baseline = await _recorded(client, company, path, "REC-1", boxes=boxes, submitted_on="2026-10-20")
        return company, baseline, op

    company, baseline, op = _db(api_server, setup)
    view = shown(company)
    page_path = RETURNS_PATH + path.removeprefix("/tax-returns")
    ctx, tab = _tab(page, ui_server, company["tok"], page_path)
    try:
        if journey == "reconcile then record":
            # Nothing can be recorded while the authority's answer is unknown: the page says so and
            # leads to the reconciliation, then to the record of the filing made again.
            assert tab.locator("#tax-return form[hx-post$='/record']").count() == 0
            assert [c for c in zzes.CALLS if c[1] == op and c[3] == company["company_id"]] == []
            tab.locator("#tax-return a[href*='state=outcome_unknown']").click()
            tab.wait_for_load_state("domcontentloaded")
            row = tab.locator("tr", has=tab.locator(f"form[hx-post$='/{op}/outcome']"))
            row.locator("summary").click()
            row.locator("select[name=state]").select_option("rejected")
            row.locator("input[name=reference]").fill("AUTH-1")
            with tab.expect_response(lambda r: r.url.endswith(f"/{op}/outcome")) as answered:
                row.locator("button[type=submit]").click()
            assert answered.value.ok, answered.value.status
            after = storage(company)
            assert [(o[0], o[2]) for o in after["operations"] if o[0] == op][-1:] == [(op, "rejected")], after["operations"]
            tab.goto(f"{ui_server}{page_path}", wait_until="domcontentloaded")
            view = shown(company)

        form = _record_form(tab)
        expect(form).to_be_visible()
        submitted = bool(view["submitted"])
        assert _hidden(form, "kind") == ("amended" if submitted else "filed"), journey
        assert _hidden(form, "reconciled") == view["recovery"]["fingerprint"]
        if submitted:
            # The predecessor is the accepted submission's own id, never a reference shown for it.
            assert _hidden(form, "amends") == view["recovery"]["accepted"] == baseline, (journey, baseline)
        else:
            assert form.locator("input[name=amends]").count() == 0

        if journey == "historical and current figures":
            # The history shows the submission as stored: the day submitted and the day recorded,
            # the authority's reference (never the local operation), who answered, the figures of
            # the time and the calculated ones where they differ.
            history = tab.locator("#tax-return [data-history]")
            text = history.inner_text()
            stored = view["filed"]
            assert "REC-1" in text and (not stored.get("operation_id") or stored["operation_id"] not in text), text
            assert history.locator("time[datetime='2026-10-20']").count() == 1
            assert history.locator(f"time[datetime='{stored['external']['recorded_on']}']").count() == 1
            for b, _, _, _ in _HISTORICAL:
                assert b in text, (b, text)
            for b in view["boxes"]:
                assert b["box"] in text, (b["box"], text)
            return

        before = storage(company)
        if journey == "stale context":
            # Figures typed from the paper return, then another submission recorded meanwhile.
            row = _box_row(form, 0)
            row.locator("input[name=tax]").fill("123.45")
            form.locator("input[name=figures_confirmed]").set_checked(False)
            rec1 = _db(api_server, lambda c, e: _recorded(c, company, path, "REC-1"))
            before = storage(company)
            _fill(form, "REC-2", confirmed=False)
            _send(tab, form)
            assert storage(company) == before, "a stale record wrote"
            expect(tab.locator("#tax-return .error-banner")).to_be_visible()
            view = shown(company)
            # Kept as typed: still a filing with no predecessor, never turned into an amendment.
            form = tab.locator("#tax-return form[hx-post$='/record']")
            assert _hidden(form, "kind") == "filed" and form.locator("input[name=amends]").count() == 0
            assert _hidden(form, "reconciled") == view["recovery"]["fingerprint"]
            assert _box_row(form, 0).locator("input[name=tax]").input_value() == "123.45"
            assert "REC-1" in tab.locator("#tax-return [data-history]").inner_text()
            kept = _fill(form, "REC-2", confirmed=False)
            refused = _send(tab, form)
            assert refused.status == 200, (refused.status, refused.text())
            expect(tab.locator("#tax-return .error-banner")).to_contain_text(
                t("tax_return.err_overlap", type=view["type"], period=view["period"]))
            form = tab.locator("#tax-return form[hx-post$='/record']")
            assert _hidden(form, "kind") == "filed" and form.locator("input[name=reference]").input_value() == "REC-2"
            assert storage(company) == before, "a filing of a period that stands filed wrote"
            # Reloaded, the page offers the amendment of the accepted filing, under a new key.
            tab.goto(f"{ui_server}{page_path}", wait_until="domcontentloaded")
            form = _record_form(tab)
            assert _hidden(form, "kind") == "amended" and _hidden(form, "amends") == rec1
            assert _hidden(form, "idempotency_key") != kept["idempotency_key"]
            _box_row(form, 0).locator("input[name=tax]").fill("123.45")
            form.locator("input[name=figures_confirmed]").set_checked(False)
            body = _fill(form, "REC-2", confirmed=False)
            assert _send(tab, form).ok
            expect(tab.locator("#tax-return .flash--success")).to_have_text(t("tax_return.record_new"))
            data = _written(before, storage(company), body, identity, rec1)
            assert Decimal(str(data["boxes"][0]["tax"])) == Decimal("123.45"), data["boxes"]
            return

        if journey == "historical boxes":
            # The boxes of the time: the first edited, the rest removed, one added; a row left
            # without its box is refused with nothing written, then completed.
            rows = form.locator("tr[data-box-row]")
            while rows.count() > 1:
                rows.nth(1).locator("[data-box-remove]").click()
            _set_box(_box_row(form, 0), *_HISTORICAL[0])
            form.locator("[data-box-add]").click()
            assert rows.count() == 2
            _set_box(_box_row(form, 1), "", *_HISTORICAL[1][1:])
            body = _fill(form, "REC-1", confirmed=False)
            assert not _send(tab, form).ok
            assert storage(company) == before, "an incomplete set of boxes wrote"
            form = tab.locator("#tax-return form[hx-post$='/record']")
            _box_row(form, 1).locator("input[name=box]").fill(_HISTORICAL[1][0])
            assert _send(tab, form).ok
            data = _written(before, storage(company), body, identity, None)
            assert [(b["box"], b["label"], Decimal(str(b["base"])), Decimal(str(b["tax"]))) for b in data["boxes"]] == \
                [(b, label, Decimal(base), Decimal(tax)) for b, label, base, tax in _HISTORICAL], data["boxes"]
            assert data.get("marks") is None and [b["box"] for b in data["calculated"]] == [b["box"] for b in view["boxes"]]
            return

        if journey == "duplicate reference":
            # The accepted filing typed again as it was: already up to date, one receipt naming
            # it and nothing else. Its acknowledgement entered later enriches that same
            # submission: no second one is recorded.
            body = _fill(form, "REC-1")
            assert _send(tab, form).ok
            expect(tab.locator("#tax-return .flash--success")).to_have_text(t("tax_return.record_unchanged"))
            _converged(before, storage(company), body["idempotency_key"], baseline)
            before = storage(company)
            form = _record_form(tab)
            assert _hidden(form, "idempotency_key") != body["idempotency_key"]
            body = _fill(form, "REC-1")
            form.locator("input[name=acknowledgement]").fill("ACK-2")
            assert _send(tab, form).ok
            expect(tab.locator("#tax-return .flash--success")).to_have_text(t("tax_return.record_updated"))
            after = storage(company)
            assert _held_events(after) == _held_events(before), "a second submission was recorded"
            assert [(e[0], e[1], e[2]["submission"]) for e in after["events"][len(before["events"]):]] == [
                ("tax_return.record_reconciled", SUBMISSION + body["idempotency_key"], baseline)], after["events"]
            assert _stored_submission(after, baseline)["external"]["acknowledgement"] == "ACK-2"
            return

        if journey == "amendment of a hand filing":
            # A filing made here by hand holds no identifier, so a record with its day, figures and
            # answer is about it. The amendment corrects its figures: the page asks which
            # submission it is, nothing is written, and the person says it is another one.
            _box_row(form, 0).locator("input[name=tax]").fill("123.45")
            body = _fill(form, "REC-3", confirmed=False)
            _send(tab, form)
            assert storage(company) == before, "a record that may be the hand filing wrote"
            expect(tab.locator("#tax-return .error-banner")).to_be_visible()
            # Kept as typed, open, with the choice of submission.
            form = tab.locator("#tax-return form[hx-post$='/record']")
            assert _hidden(form, "idempotency_key") == body["idempotency_key"]
            assert _hidden(form, "kind") == "amended" and _hidden(form, "amends") == baseline
            form.locator("input[name=target][value=new]").check()
            assert _send(tab, form).ok
            after = storage(company)
            _written(before, after, body, identity, baseline)
            stored = _stored_submission(after, SUBMISSION + body["idempotency_key"])
            assert Decimal(str(stored["boxes"][0]["tax"])) == Decimal("123.45"), stored["boxes"]
            return

        if journey == "rejected then accepted original":
            body = _fill(form, "REC-1", outcome="rejected")
            assert _send(tab, form).ok
            _written(before, storage(company), body, identity, None)
            before = storage(company)
            form = _record_form(tab)
            assert _hidden(form, "kind") == "filed"
            assert form.locator("input[name=amends]").count() == 0

        body = _fill(form, "REC-3" if submitted else "REC-2" if journey.startswith("rejected") else "REC-1")
        assert _send(tab, form).ok
        after = storage(company)
        _written(before, after, body, identity, baseline)
        if journey == "record an original unprepared":
            assert "tax_return.prepared" not in [e[0] for e in after["events"]], after["events"]
    finally:
        ctx.close()


def test_the_recovery_history_tells_submissions_sharing_a_reference_apart(
        page, api_server, ui_server, zz_modules, data_dir, _authority, monkeypatch):  # noqa: F811
    """Two submissions recorded under one reference, each with its own acknowledgement, read as
    two on the return page: the history shows each acknowledgement, marked as a person's beside
    the authority's ids where the submission was sent from here, and the reference a person
    recorded for a sent one, as corrected. Where the page may only correct a held submission,
    each choice shows its acknowledgement, and the one chosen is recorded on that submission."""
    from playwright.sync_api import expect

    import celerp_l10n_zzes.compliance as zzes
    from test_l10n_c_backup_lifecycle import _PATHS, _recording
    from test_l10n_c_issuance import _run as _send_queued

    path = _PATHS["zzES"]
    page_path = RETURNS_PATH + path.removeprefix("/tax-returns")
    recorded = t("tax_return.source_recorded")

    async def shared(client, engine):
        company = await _recorded_company(engine, client, "zzES")
        first = await _recorded(client, company, path, "REC-1", acknowledgement="ACK-1")
        second = await _recorded(client, company, path, "REC-1", acknowledgement="ACK-2")
        return company, first, second

    async def supplemented(client, engine):
        company = await _recorded_company(engine, client, "zzES")
        zzes.SCRIPT.update({"send": "rejected"})
        try:
            body, r = await _submission(client, company, "file", RETURN,
                                        reconciled=(await _recovery(client, company, RETURN))["fingerprint"])
            assert r.status_code == 200 and await _send_queued() == 1, r.text[:300]
        finally:
            zzes.SCRIPT.clear()
        held = SUBMISSION + body["idempotency_key"]
        for reference in ("REJ-NOTICE-1", "REJ-NOTICE-2"):
            rec = _recording(await _shown(client, company, RETURN), reference, kind="filed", outcome="rejected",
                             acknowledgement="ACK-R", target=held)
            r = await post(client, company, f"{RETURN}/record", rec)
            assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        return company

    company = _db(api_server, supplemented)
    ctx, tab = _tab(page, ui_server, company["tok"], RETURNS_PATH + RETURN.removeprefix("/tax-returns"))
    try:
        row = tab.locator("#tax-return [data-history] tbody tr").last
        text = row.inner_text()
        assert f"REJ-NOTICE-2 ({recorded})" in text and "REJ-NOTICE-1" not in text, text
        assert f"ACK-R ({recorded})" in text, text
    finally:
        ctx.close()

    company, first, second = _db(api_server, shared)
    _calendar(monkeypatch, "zzES", moved={_IDENTITY[path][1]: {"start": "2026-07-15", "end": "2026-10-14"}})
    view = _db(api_server, lambda c, e: _shown(c, company, path))
    assert (view.get("refusal") or {}).get("message_key") == "tax_return.err_period_changed", view.get("refusal")
    ctx, tab = _tab(page, ui_server, company["tok"], page_path)
    try:
        rows = tab.locator("#tax-return [data-history] tbody tr")
        texts = [rows.nth(i).inner_text() for i in range(rows.count())]
        assert [("ACK-1" in x, "ACK-2" in x) for x in texts] == [(True, False), (False, True)], texts
        assert all("REC-1" in x for x in texts) and all(recorded not in x.split("\t")[2] for x in texts), texts
        form = _record_form(tab)
        expect(form).to_be_visible()
        assert form.locator("input[name=target][value=new]").count() == 0
        labels = {v: form.locator(f"label:has(input[name=target][value='{v}'])").inner_text() for v in (first, second)}
        assert "ACK-1" in labels[first] and "ACK-2" in labels[second], labels
        before = _db(api_server, lambda c, e: _storage(e, company["company_id"], path))
        form.locator(f"input[name=target][value='{second}']").check()
        body = _fill(form, "REC-1", day=view["filed"]["date"])
        form.locator("input[name=acknowledgement]").fill("ACK-2")
        assert _send(tab, form).ok
        expect(tab.locator("#tax-return .flash--success")).to_have_text(t("tax_return.record_unchanged"))
        _converged(before, _db(api_server, lambda c, e: _storage(e, company["company_id"], path)),
                   body["idempotency_key"], second)
    finally:
        ctx.close()
