# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tax returns: the country module names the return types, periods and boxes; prepare sums the
issued documents' tax snapshots by report tag into the boxes and reconciles them to the tax
accounts; unclassified lines are classified or excluded on the return side only; filing records
the figures once, moves the lock date forward and never back, and an amendment adds to the
filed return without editing it."""
from __future__ import annotations

import datetime as dt
import json
import sys
import uuid

import pytest
from celerp.services.business_time import business_today
from l10n_b_support import ui, zz_company
from l10n_c_support import data_dir, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import COUNTRY_MODULE, admit, zz_modules  # noqa: F401 (fixture)
from tax_legacy_support import _emit_doc, _old_tax
from tax_money_support import code, codes, doc, finalized, get, line, ok, patch_doc, pay, post, upload
from test_l10n_c_issuance import _authority, _run, _setup  # noqa: F401 (fixture)
from ui.i18n import t

# The companies here set no timezone, so their business day, the one the app lists periods
# and locks by, is UTC's and not the machine's.
TODAY = business_today(None)
_SUFFIX = {"zzPH": "{y}-Q{q}", "zzES": "{y}-{q}T"}


def _quarter(offset: int) -> tuple[str, dt.date, dt.date, dict]:
    """The calendar quarter ``offset`` quarters from today's: (year, start, end, format values)."""
    index = TODAY.year * 4 + (TODAY.month - 1) // 3 + offset
    year, q = divmod(index, 4)
    start = dt.date(year, 3 * q + 1, 1)
    end = (dt.date(year + (q == 3), (3 * q + 3) % 12 + 1, 1)) - dt.timedelta(days=1)
    return str(year), start, end, {"y": year, "q": q + 1}


def period(country: str, offset: int = -1) -> str:
    return _SUFFIX[country].format(**_quarter(offset)[3])


def day(offset: int = -1, days: int = 10) -> str:
    return (_quarter(offset)[1] + dt.timedelta(days=days)).isoformat()


def end(offset: int = -1) -> str:
    return _quarter(offset)[2].isoformat()


async def _ph(client, session) -> tuple[dict, dict]:
    """A zzPH company whose codes carry the 2550Q report tags."""
    auth = await zz_company(client, session, "zzPH", "USD")
    sales = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                       code("Exempt", 0, "sales", "exempt", report_tags=["ph_exempt"])])
    buy = await codes(client, auth, [code("Input VAT 12", 12, "purchase", report_tags=["ph_input_vat"])], "purchase")
    return auth, {"vat": sales["VAT 12"]["id"], "exempt": sales["Exempt"]["id"], "input": buy["Input VAT 12"]["id"]}


async def _es(client, session) -> tuple[dict, dict]:
    """A zzES company whose codes carry the 303 report tags, one of them cash basis."""
    auth = await zz_company(client, session, "zzES", "EUR")
    sales = await codes(client, auth, [code("IVA 21", 21, "sales", report_tags=["es_303_03"]),
                                       code("IVA caja", 21, "sales", cash_basis=True, report_tags=["es_303_03"]),
                                       code("Later 15", 15, "sales", versions=[{"rate": 15.0, "valid_from": "2099-01-01"}])])
    buy = await codes(client, auth, [code("IVA soportado 21", 21, "purchase", report_tags=["es_303_28"])], "purchase")
    return auth, {"iva": sales["IVA 21"]["id"], "caja": sales["IVA caja"]["id"], "later": sales["Later 15"]["id"],
                  "input": buy["IVA soportado 21"]["id"]}


async def _issued(client, auth, doc_type: str, lines: list[dict], on: str, **fields) -> dict:
    return await finalized(client, auth, await doc(client, auth, doc_type, lines, issue_date=on, **fields))


async def _old_invoice(session, auth, on: str, ref: str = "OLD-1", currency: str = "EUR") -> str:
    """An issued invoice carried from before tax codes, 1250 less a discount of 250: its 7% tax
    has no code, no category and no base, and the entry that version posted credits it to the
    output tax account on its issue day."""
    from celerp.services.auto_je import _emit_auto_posted_je

    doc_id = f"doc:{ref}"
    await _emit_doc(session, auth, doc_id, {
        "doc_type": "invoice", "status": "final", "ref_id": ref, "contact_name": "Buyer", "issue_date": on,
        "currency": currency, "subtotal": 1250.0, "discount": 250.0, "discount_type": "flat",
        "discount_amount": 250.0, "tax": 70.0, "total": 1070.0, "amount_paid": 0.0,
        "amount_outstanding": 1070.0,
        "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1250.0, "line_total": 1250.0,
                        "taxes": [_old_tax("Old VAT 7%", 7.0, 0)]}]})
    await _emit_auto_posted_je(
        session, company_id=auth["company_id"], user_id=auth["user_id"], je_id=f"je:auto:{doc_id}:fin",
        record_id=doc_id, idem_create=uuid.uuid4().hex, idem_posted=uuid.uuid4().hex, memo=ref,
        metadata_={"source_doc": doc_id}, ts=f"{on}T00:00:00+00:00",
        entries=[{"account": "1120", "debit": 1070.0, "credit": 0.0},
                 {"account": "4100", "debit": 0.0, "credit": 1000.0},
                 {"account": "2120", "debit": 0.0, "credit": 70.0}])
    await session.commit()
    return doc_id


def _path(rtype: str, per: str, action: str = "") -> str:
    return f"/tax-returns/{rtype}/{per}" + (f"/{action}" if action else "")


async def _prepare(client, auth, rtype: str, per: str) -> dict:
    return ok(await post(client, auth, _path(rtype, per, "prepare")))


async def _return(client, auth, rtype: str, per: str, **params) -> dict:
    return ok(await client.get(_path(rtype, per), headers=auth["headers"], params=params))


async def _file(client, auth, rtype: str, per: str, digest: str):
    return await post(client, auth, _path(rtype, per, "file"), {"idempotency_key": uuid.uuid4().hex, "digest": digest})


def _box(ret: dict, box: str) -> tuple[float, float]:
    row = next(b for b in ret["boxes"] if b["box"] == box)
    return row["base"], row["tax"]


async def _events(session, auth, event_type: str) -> list[dict]:
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry
    rows = (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_type == "tax_return",
        LedgerEntry.event_type == event_type).order_by(LedgerEntry.id))).scalars().all()
    return list(rows)


async def _lock(client, auth) -> str | None:
    return ok(await client.get("/accounting/period-lock", headers=auth["headers"])).get("lock_date")


async def test_returns_no_module_message(client, session, monkeypatch):
    auth = await zz_company(client, session, "zzPH", "USD")
    listed = ok(await client.get("/tax-returns", headers=auth["headers"]))
    assert listed["types"] == [] and "Install its compliance module" in listed["message"]
    page = await ui(auth, "GET", "/reports/tax-returns")
    assert page.status_code == 200 and "Install its compliance module" in page.text and 'href="/modules"' in page.text

    # X3: a raising return_mapping lists the problem, naming the module.
    gen = admit(monkeypatch, COUNTRY_MODULE["zzPH"],
                handlers={("return_mapping", "2550Q"): "broken_handlers:RaisingMapping"})
    next(gen)
    try:
        listed = ok(await client.get("/tax-returns", headers=auth["headers"]))
        problem = "The compliance module zzPH compliance could not list return types"
        assert problem in listed["problems"]
        assert problem in (await ui(auth, "GET", "/reports/tax-returns")).text
    finally:
        next(gen, None)


async def test_return_list_filters_in_url(client, session, zz_modules):
    auth, _ = await _ph(client, session)
    older, newer = period("zzPH", -2), period("zzPH", -1)
    filed = await _prepare(client, auth, "2550Q", older)
    assert ok(await _file(client, auth, "2550Q", older, filed["digest"]))["status"] == "filed"
    await _prepare(client, auth, "2550Q", newer)

    async def listed(**params) -> list[tuple[str, str]]:
        rows = ok(await client.get("/tax-returns", headers=auth["headers"], params=params))["returns"]
        return [(r["period"], r["status"]) for r in rows]

    assert await listed(type="2550Q") == [(newer, "prepared"), (older, "filed")]
    assert await listed(status="filed") == [(older, "filed")]
    assert await listed(period=newer) == [(newer, "prepared")]
    page = await ui(auth, "GET", "/reports/tax-returns", params={"status": "filed"})
    assert page.status_code == 200 and older in page.text and newer not in page.text
    assert 'value="filed"' in page.text

    # V10: each bad filter refused naming it.
    for name, value in (("type", "nope"), ("status", "bogus"), ("period", "not a period!")):
        r = await client.get("/tax-returns", headers=auth["headers"], params={name: value})
        assert r.status_code == 422 and name in r.text, (name, r.text)


async def test_return_boxes_sum_snapshots_and_drilldown(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    inv = await _issued(client, auth, "invoice", [line(100.0, c["vat"]), line(30.0, c["exempt"])], day())
    inv2 = await _issued(client, auth, "invoice", [line(200.0, c["vat"])], day(days=20))
    bill = await _issued(client, auth, "bill", [line(50.0, c["input"])], day())
    await _issued(client, auth, "invoice", [line(999.0, c["vat"])], day(0, 0))  # the next period

    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["status"] == "prepared"
    assert _box(ret, "31A") == (300.0, 36.0)
    assert _box(ret, "32A") == (30.0, 0.0)
    assert _box(ret, "45A") == (50.0, 6.0)

    drill = await _return(client, auth, "2550Q", per, box="31A")
    assert sorted((r["doc_id"], r["line_index"], r["base"], r["tax"]) for r in drill["lines"]) == sorted(
        [(inv["id"], 0, 100.0, 12.0), (inv2["id"], 0, 200.0, 24.0)])
    drill = await _return(client, auth, "2550Q", per, box="45A")
    assert [(r["doc_id"], r["line_index"]) for r in drill["lines"]] == [(bill["id"], 0)]
    r = await client.get(_path("2550Q", per), headers=auth["headers"], params={"box": "99"})
    assert r.status_code == 422 and "box" in r.text, r.text

    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert page.status_code == 200 and "Vatable sales" in page.text and "36.00" in page.text


async def test_return_box_adds_two_taxes_of_one_line(client, session, zz_modules):
    """Two taxes on one line that land in the same box add their tax; the line's base counts once."""
    auth = await zz_company(client, session, "zzPH", "USD")
    sales = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                       code("Levy 2", 2, "sales", report_tags=["ph_output_vat"])])
    inv = await _issued(client, auth, "invoice", [line(100.0, sales["VAT 12"]["id"], sales["Levy 2"]["id"])], day())

    per = period("zzPH")
    assert _box(await _prepare(client, auth, "2550Q", per), "31A") == (100.0, 14.0)
    drill = await _return(client, auth, "2550Q", per, box="31A")
    assert [(r["doc_id"], r["line_index"], r["base"], r["tax"]) for r in drill["lines"]] == [(inv["id"], 0, 100.0, 14.0)]


async def test_return_prepare_records_once(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    first = await _prepare(client, auth, "2550Q", per)
    again = await _prepare(client, auth, "2550Q", per)
    assert again["digest"] == first["digest"] and again["boxes"] == first["boxes"]
    [event] = await _events(session, auth, "tax_return.prepared")
    assert event["digest"] == first["digest"] and event["type"] == "2550Q" and event["period"] == per
    assert {b["box"]: b["tax"] for b in event["boxes"]}["31A"] == 12.0

    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day(days=30))
    changed = await _prepare(client, auth, "2550Q", per)
    assert changed["digest"] != first["digest"] and _box(changed, "31A") == (200.0, 24.0)
    assert len(await _events(session, auth, "tax_return.prepared")) == 2

    # V12: unknown type or malformed period refused, nothing recorded.
    for rtype, bad in (("9999", per), ("2550Q", "2026-Q9"), ("2550Q", "garbage")):
        r = await post(client, auth, _path(rtype, bad, "prepare"))
        assert r.status_code == 422, (rtype, bad, r.text)
    assert len(await _events(session, auth, "tax_return.prepared")) == 2


async def test_return_file_moves_lock_date_records_figures(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    draft = await doc(client, auth, "invoice", [line(10.0, c["vat"])], issue_date=day(days=40))
    ret = await _prepare(client, auth, "2550Q", per)
    page = await ui(auth, "POST", f"/reports{_path('2550Q', per, 'file')}", data={"idempotency_key": uuid.uuid4().hex, "digest": ret["digest"]})
    assert page.status_code == 200, page.text
    filed = ok(await client.get(_path("2550Q", per), headers=auth["headers"]))
    assert filed["status"] == "filed" and filed["fileable"] is False
    [event] = await _events(session, auth, "tax_return.filed")
    assert event["module"] == "celerp_l10n_zzph" and event["module_version"]
    assert {b["box"]: (b["base"], b["tax"]) for b in event["boxes"]}["31A"] == (100.0, 12.0)
    assert await _lock(client, auth) == end()

    # A period edit after filing meets the lock.
    r = await post(client, auth, f"/docs/{draft}/finalize")
    assert r.status_code in (409, 422) and "error.period_locked" in r.text, r.text


async def test_an_ordinary_filing_stays_one_statutory_submission_beside_recording(client, session, zz_modules):
    """Recording converges on what the authority already holds; the ordinary workflow keeps its own rules. A filing
    replayed with its key answers as before, a second filing of the filed period is refused, and a record of the
    same submission for a period that was never recovered is refused before it is identified, so neither writes
    another submission, an update of the held one or a lock change."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", per)
    key = uuid.uuid4().hex
    body = {"idempotency_key": key, "digest": ret["digest"]}
    first = ok(await post(client, auth, _path("2550Q", per, "file"), body))
    again = ok(await post(client, auth, _path("2550Q", per, "file"), body))
    assert (again["status"], again["digest"]) == (first["status"], first["digest"]) == ("filed", ret["digest"])
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409 and "tax_return.err_overlap" in r.text, r.text
    r = await post(client, auth, _path("2550Q", per, "record"), {
        "idempotency_key": uuid.uuid4().hex, "kind": "filed", "submitted_on": TODAY.isoformat(), "reference": "AUTH-1",
        "outcome": "accepted", "reconciled": "0" * 16})
    assert r.status_code == 409 and "tax_return.err_record_unaffected" in r.text, r.text
    assert len(await _events(session, auth, "tax_return.filed")) == 1
    assert await _events(session, auth, "tax_return.record_reconciled") == []
    assert await _lock(client, auth) == end()


async def test_return_file_keeps_later_lock(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per, earlier = period("zzPH"), period("zzPH", -2)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    later = (dt.date.fromisoformat(end()) + dt.timedelta(days=1)).isoformat()
    assert later < TODAY.isoformat()
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": later}))

    ret = await _prepare(client, auth, "2550Q", per)
    assert ok(await _file(client, auth, "2550Q", per, ret["digest"]))["status"] == "filed"
    assert await _lock(client, auth) == later
    old = await _prepare(client, auth, "2550Q", earlier)

    # A lock on or after today refuses the filing event itself. Today is read now, not at import, so a run that
    # crosses midnight still locks the day the filing event carries.
    today = business_today(None).isoformat()
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": today}))
    r = await _file(client, auth, "2550Q", earlier, old["digest"])
    assert r.status_code in (409, 422) and "error.period_locked" in r.text, r.text
    assert len(await _events(session, auth, "tax_return.filed")) == 1


async def test_return_period_attribution_credit_note_cash_basis(client, session, zz_modules):
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"]), line(1000.0, c["iva"])], day(-1, 5))
    ok(await pay(client, auth, inv["id"], 726.0, date=day(-1, 20)))
    ok(await pay(client, auth, inv["id"], 1694.0, date=day(0, 0)))
    await _issued(client, auth, "credit_note", [line(100.0, c["iva"])], day(0, 0))

    async def lines(n: int) -> list[tuple[int, float, float]]:
        box = await _return(client, auth, "303", period("zzES", n), box="03")
        return sorted((row["line_index"], row["base"], row["tax"]) for row in box["lines"] if row["doc_id"] == inv["id"])

    # Unequal payments, so each period's share is told apart from the other period's, and a line taxed on issue
    # beside the cash-basis line, so the share is told apart from tax spread over every line of the invoice.
    first, second = [await _prepare(client, auth, "303", period("zzES", n)) for n in (-1, 0)]
    assert await lines(-1) == [(0, 300.0, 63.0), (1, 1000.0, 210.0)]
    assert await lines(0) == [(0, 700.0, 147.0)]
    assert _box(first, "03") == (1300.0, 273.0)
    assert _box(second, "03") == (600.0, 126.0)


async def _reduced(client, auth, side: str, own: bool) -> dict:
    """The company's codes of a side with a cash-basis 10% beside them, due on an account of its
    own when ``own``, else on the side's tax account like the 21% one."""
    if own:
        ok(await post(client, auth, "/accounting/accounts", {
            "code": "2121", "name": "Output VAT reduced", "account_type": "liability", "parent_code": "2100"}
            if side == "sales" else {"code": "1159", "name": "Input tax reduced", "account_type": "asset"}))
    path = "/companies/me/taxes" if side == "sales" else "/companies/me/purchasing-taxes"
    listed = ok(await client.get(path, headers=auth["headers"]))
    tag, account = ("es_303_03", "output_account") if side == "sales" else ("es_303_28", "input_account")
    return await codes(client, auth, [*listed, *([code("IVA soportado caja", 21, side, cash_basis=True,
                                                       report_tags=[tag])] if side == "purchase" else []),
                                      code("IVA reducido caja", 10, side, cash_basis=True, report_tags=[tag],
                                           **({account: "2121" if side == "sales" else "1159"} if own else {}))], side)


@pytest.mark.parametrize("own", [True, False], ids=["own-account", "one-account"])
async def test_return_places_cash_basis_tax_by_the_rate_a_credit_note_carries(client, session, zz_modules, own):
    """Two cash-basis rates on one invoice, the 10% one due on its own account or on the output tax
    account with the 21% one: a credit note issued against it on the line of one rate makes that
    rate's tax due and leaves the other rate pending, so the return lists the credited line's tax against the note and
    nothing on the other line."""
    auth, c = await _es(client, session)
    red = (await _reduced(client, auth, "sales", own))["IVA reducido caja"]["id"]
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"]), line(1000.0, red)], day(-1, 5))
    note = await _issued(client, auth, "credit_note", [line(1000.0, red)], day(-1, 6), original_doc_id=inv["id"])
    await _prepare(client, auth, "303", period("zzES"))
    box = await _return(client, auth, "303", period("zzES"), box="03")
    assert sorted((row["doc_id"] == inv["id"], row["line_index"], row["tax"]) for row in box["lines"]
                  if row["doc_id"] in (inv["id"], note["id"])) == [(False, 0, -100.0), (True, 1, 100.0)]


@pytest.mark.parametrize("note_lines, applied, paid, placed", [
    ([("iva", 1000.0)], 1200.0, 5.0, {-1: (208.26, -210.0), 0: (0.87, 0.0)}),
    ([("red", 1000.0)], 1100.0, 110.0, {-1: (190.91, -100.0), 0: (19.09, 0.0)}),
    ([("iva", 500.0)], 605.0, 0.0, {-1: (105.0, -105.0), 0: (0.0, 0.0)}),
], ids=["accrual-note-in-part", "cash-note-of-another-rate", "accrual-note-of-half"])
async def test_return_makes_cash_basis_tax_due_on_what_a_credit_note_of_its_own_settles(
        client, session, zz_modules, note_lines, applied, paid, placed):
    """A credit note not issued against a cash-basis invoice (1000 at 21%, 1210) but applied to it
    settles what it applies, as a payment would: the quarter of the set-off lists the invoice's tax
    in the share settled (applying 1200 makes 210 x 1200 / 1210 = 208.26 due), whatever rate or
    regime the note's own tax has, and a later receipt makes due only its own share (5 of 1210
    makes 0.87 due). The note lists its own tax: on its tax day when accrual, when used when cash
    basis."""
    auth, c = await _es(client, session)
    codes_ = {"iva": c["iva"], "red": (await _reduced(client, auth, "sales", False))["IVA reducido caja"]["id"]}
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(-1, 5))
    note = await _issued(client, auth, "credit_note", [line(amount, codes_[k]) for k, amount in note_lines], day(-1, 6))
    ok(await post(client, auth, f"/docs/{note['id']}/apply-to-invoice", {
        "target_doc_id": inv["id"], "amount": applied, "idempotency_key": uuid.uuid4().hex, "date": day(-1, 7)}))
    if paid:
        ok(await pay(client, auth, inv["id"], paid, date=day(0, 1)))

    async def listed(n: int) -> tuple[float, float]:
        await _prepare(client, auth, "303", period("zzES", n))
        rows = (await _return(client, auth, "303", period("zzES", n), box="03"))["lines"]
        return tuple(round(sum(r["tax"] for r in rows if r["doc_id"] == d), 2) for d in (inv["id"], note["id"]))

    assert {n: await listed(n) for n in placed} == placed


@pytest.mark.parametrize("paid, placed", [
    (1210.0, {-1: (210.0, 0.0), 0: (-210.0, 0.0)}),
    (1000.0, {-1: (210.0, -36.45), 0: (-173.55, 0.0)}),
], ids=["paid", "part-paid"])
async def test_return_takes_back_the_whole_payment_a_void_undoes_under_a_note_issued_after_it(
        client, session, zz_modules, paid, placed):
    """A credit note of 500 + 105 issued against a cash-basis invoice (1000 at 21%, 1210) after it
    was paid settles only what the invoice still owed: nothing once paid in full, 210 once paid
    1000, using 105 x 210 / 605 = 36.45 of the note's tax. Voiding the payment in the next quarter
    takes back there all the tax the payment made due (210 x 1000 / 1210 = 173.55 of a payment of
    1000), so over both quarters nothing is declared: nothing was received and the note's set-off
    nets to no tax."""
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(-1, 5))
    ok(await pay(client, auth, inv["id"], paid, date=day(-1, 6)))
    note = await _issued(client, auth, "credit_note", [line(500.0, c["caja"])], day(-1, 7), original_doc_id=inv["id"])
    ok(await post(client, auth, f"/docs/{inv['id']}/void-payment", {"payment_index": 0}))

    async def listed(n: int) -> tuple[float, float]:
        await _prepare(client, auth, "303", period("zzES", n))
        rows = (await _return(client, auth, "303", period("zzES", n), box="03"))["lines"]
        return tuple(round(sum(r["tax"] for r in rows if r["doc_id"] == d), 2) for d in (inv["id"], note["id"]))

    assert {n: await listed(n) for n in placed} == placed

async def test_return_places_cash_basis_tax_by_rate_on_a_part_paid_invoice_through_a_replay(client, session, zz_modules):
    """Two cash-basis rates due on the output tax account, the invoice (2310) half paid in one
    quarter and its 10% line wholly credited in the next: the first quarter takes half of each
    rate's tax, the second the 10% rate's other half against the note and of the 21% rate what the
    55 still owed leaves (210 x 55 / 1210 = 9.55 pending). A replay of the ledger keeps it."""
    from tax_money_support import rebuild_divergence

    auth, c = await _es(client, session)
    red = (await _reduced(client, auth, "sales", False))["IVA reducido caja"]["id"]
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"]), line(1000.0, red)], day(-1, 5))
    ok(await pay(client, auth, inv["id"], 1155.0, date=day(-1, 20)))
    note = await _issued(client, auth, "credit_note", [line(1000.0, red)], day(0, 0), original_doc_id=inv["id"])

    async def placed(n: int) -> list[tuple[bool, int, float]]:
        await _prepare(client, auth, "303", period("zzES", n))
        box = await _return(client, auth, "303", period("zzES", n), box="03")
        return sorted((row["doc_id"] == inv["id"], row["line_index"], row["tax"]) for row in box["lines"]
                      if row["doc_id"] in (inv["id"], note["id"]))

    assert await placed(-1) == [(True, 0, 105.0), (True, 1, 50.0)]
    assert await placed(0) == [(False, 0, -100.0), (True, 0, 95.45), (True, 1, 50.0)]
    assert await rebuild_divergence(session, auth["company_id"]) == []
    assert await placed(0) == [(False, 0, -100.0), (True, 0, 95.45), (True, 1, 50.0)]


@pytest.mark.parametrize("own", [True, False], ids=["own-account", "one-account"])
async def test_return_places_cash_basis_input_tax_by_the_rate_goods_sent_back_carried(client, session, zz_modules, own):
    """Two cash-basis input rates on one bill, the 10% one due on its own account or on the input
    tax account with the 21% one: all of the 10% goods sent back and the rest paid makes the 21%
    line's tax wholly due and nothing of the 10% line, so the return lists 210 on the first line and
    no tax on the second."""
    from test_receipt_accounting import _receive, _return as _send_back

    auth, _ = await _es(client, session)
    buy = await _reduced(client, auth, "purchase", own)
    skus = [f"CB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    bill = await _issued(client, auth, "bill", [
        {**line(100.0, buy[name]["id"], quantity=10), "sku": sku, "name": sku}
        for name, sku in zip(("IVA soportado caja", "IVA reducido caja"), skus)], day(0, 0))
    ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": 10}
                                                  for i, sku in enumerate(skus))))
    ok(await _send_back(client, auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"][1], 10))
    ok(await pay(client, auth, bill["id"], 1210.0, date=day(0, 0)))
    await _prepare(client, auth, "303", period("zzES", 0))
    box = await _return(client, auth, "303", period("zzES", 0), box="28")
    assert sorted((row["line_index"], row["tax"]) for row in box["lines"] if row["doc_id"] == bill["id"]) == [(0, 210.0)]


async def _declared(client, session, auth, box: str, role: str) -> tuple[list[float], float]:
    """The tax the returns of last quarter and this one list in ``box``, and the tax the books
    hold due on ``role`` (output tax as a credit, input tax as a debit), so a move of cash-basis
    tax the returns miss shows as a gap between the two."""
    from tax_money_support import roles

    listed = [_box(await _prepare(client, auth, "303", period("zzES", n)), box)[1] for n in (-1, 0)]
    held = (await roles(session, auth)).get(role, 0)
    return listed, round(-held if role == "tax_output" else held, 2)


async def _by_quarter(client, auth, box: str, role: str) -> list[tuple[float, float, int]]:
    """For last quarter and this one: the tax ``box`` lists, the tax the ledger moved on ``role``
    in that quarter (the return's reconciliation) and how many rows are left to classify by hand."""
    out = []
    for n in (-1, 0):
        ret = await _prepare(client, auth, "303", period("zzES", n))
        out.append((_box(ret, box)[1], ret["reconciliation"][role]["ledger"], len(ret["unclassified"])))
    return out


async def test_return_takes_back_cash_basis_tax_of_a_payment_voided_later(client, session, zz_modules):
    """A cash-basis invoice of 1000 at 21%, half paid last quarter: that quarter's return lists 105.
    The payment voided this quarter puts the 105 back pending on the void's day, so this quarter's
    return takes it back and the two together list nothing, as the books hold nothing due."""
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(-1, 5))
    ok(await pay(client, auth, inv["id"], 605.0, date=day(-1, 20)))
    assert await _declared(client, session, auth, "03", "tax_output") == ([105.0, 0.0], 105.0)
    ok(await post(client, auth, f"/docs/{inv['id']}/void-payment", {"payment_index": 0}))
    assert await _declared(client, session, auth, "03", "tax_output") == ([105.0, -105.0], 0.0)


@pytest.mark.parametrize("sent_back", [0, -1], ids=["this-quarter", "last-quarter"])
async def test_return_follows_cash_basis_input_tax_of_goods_sent_back_after_payment_and_the_return_undone(
        client, session, zz_modules, monkeypatch, sent_back):
    """A cash-basis bill of 1000 at 21% paid in full last quarter lists 210 there. Half the goods
    sent back take 105 off the input tax due on the day they go back, so that day's quarter lists
    -105; the supplier credit the return raised voided this quarter puts the goods back, and the 105
    with them on the day the return's own entries are undone: in place while the return's period is
    open, so the quarter the goods went back in lists nothing. Each step, the returns list what the
    books hold."""
    from celerp.services import business_time
    from test_receipt_accounting import _receive, _return as _send_back

    auth, _ = await _es(client, session)
    buy = (await _reduced(client, auth, "purchase", False))["IVA soportado caja"]["id"]
    sku = f"CB-{uuid.uuid4().hex[:6]}"
    bill = await _issued(client, auth, "bill", [{**line(100.0, buy, quantity=10), "sku": sku, "name": sku}], day(-1, 0))
    ok(await _receive(client, auth, bill["id"], {"po_line_index": 0, "sku": sku, "name": sku, "quantity_received": 10}))
    ok(await pay(client, auth, bill["id"], 1210.0, date=day(-1, 5)))
    with monkeypatch.context() as m:
        if sent_back:
            m.setattr(business_time, "business_today", lambda _tz: dt.date.fromisoformat(day(-1, 10)))
        back = ok(await _send_back(client, auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"][0], 5))
    listed = [210.0 - 105.0, 0.0] if sent_back else [210.0, -105.0]
    assert await _declared(client, session, auth, "28", "tax_input") == (listed, 105.0)
    ok(await post(client, auth, f"/docs/{back['supplier_credit_doc_id']}/void", {}))
    assert await _declared(client, session, auth, "28", "tax_input") == ([210.0, 0.0], 210.0)


@pytest.mark.parametrize("undo", ["void", "revert-to-draft"])
async def test_return_takes_back_cash_basis_tax_a_credit_note_voided_later_had_made_due(client, session, zz_modules, undo):
    """A cash-basis invoice of 1000 at 21% credited by half and the rest paid, both last quarter.
    The credit note voided (or sent back to draft) this quarter, while last quarter is still open,
    takes its entries off in place, on its own day, and the tax it had moved with them: the invoice
    is half owed, so last quarter lists the 105 the 605 received makes due and this quarter
    nothing, as the books hold."""
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(-1, 5))
    note = await _issued(client, auth, "credit_note", [line(500.0, c["caja"])], day(-1, 6), original_doc_id=inv["id"])
    ok(await pay(client, auth, inv["id"], 605.0, date=day(-1, 20)))
    before = await _declared(client, session, auth, "03", "tax_output")
    assert sum(before[0]) == before[1]
    ok(await post(client, auth, f"/docs/{note['id']}/{undo}", {}))
    assert await _declared(client, session, auth, "03", "tax_output") == ([105.0, 0.0], 105.0)


async def test_a_credit_note_voided_and_restored_after_its_quarter_is_locked_moves_its_tax_in_this_quarter(
        client, session, zz_modules):
    """The same credit note and payment, last quarter then locked: the void takes the note's entries
    off today and the tax it had moved with them, and restoring it puts both back on the day the
    restored entries carry (today, as the issue day is locked) instead of being refused for the
    locked day, so last quarter keeps what it listed and this quarter ends where it started, as the
    books hold."""
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(-1, 5))
    note = await _issued(client, auth, "credit_note", [line(500.0, c["caja"])], day(-1, 6), original_doc_id=inv["id"])
    ok(await pay(client, auth, inv["id"], 605.0, date=day(-1, 20)))
    before = await _declared(client, session, auth, "03", "tax_output")
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": end(-1)}))
    ok(await post(client, auth, f"/docs/{note['id']}/void", {}))
    assert await _by_quarter(client, auth, "03", "tax_output") == [(105.0, 105.0, 0), (0.0, 0.0, 0)]
    ok(await post(client, auth, f"/docs/{note['id']}/unvoid", {}))
    assert await _declared(client, session, auth, "03", "tax_output") == before


@pytest.mark.parametrize("side", ["sales", "purchase"])
async def test_a_document_voided_after_its_quarter_is_locked_takes_its_tax_back_in_this_quarter(
        client, session, zz_modules, side):
    """A cash-basis invoice (or bill) of 1000 at 21%, half paid last quarter, then locked; the
    payment voided and the document voided this quarter. The 105 its payment made due stays listed
    last quarter and comes back this quarter, each quarter's box listing what its ledger moved, with
    nothing left to classify by hand."""
    auth, c = await _es(client, session)
    if side == "sales":
        kind, code, box, role = "invoice", c["caja"], "03", "tax_output"
    else:
        kind, box, role = "bill", "28", "tax_input"
        code = (await _reduced(client, auth, "purchase", False))["IVA soportado caja"]["id"]
    doc = await _issued(client, auth, kind, [line(1000.0, code)], day(-1, 5))
    ok(await pay(client, auth, doc["id"], 605.0, date=day(-1, 20)))
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": end(-1)}))
    ok(await post(client, auth, f"/docs/{doc['id']}/void-payment", {"payment_index": 0}))
    ok(await post(client, auth, f"/docs/{doc['id']}/void", {}))
    assert await _by_quarter(client, auth, box, role) == [(105.0, 105.0, 0), (-105.0, -105.0, 0)]


async def _twins(client, auth, side: str, rate: float, category: str) -> tuple[str, str]:
    """A cash-basis code and the same code without cash basis on ``side`` of the company's tax
    list, both reported in the side's 303 box; their ids (cash basis first)."""
    path = "/companies/me/taxes" if side == "sales" else "/companies/me/purchasing-taxes"
    tag = "es_303_03" if side == "sales" else "es_303_28"
    listed = ok(await client.get(path, headers=auth["headers"]))
    made = await codes(client, auth, [*listed, *(code(f"Twin {cash}", rate, side, category, cash_basis=cash, report_tags=[tag])
                                                 for cash in (True, False))], side)
    return made["Twin True"]["id"], made["Twin False"]["id"]


async def _doc_box(client, auth, per: str, box: str, doc_id: str) -> tuple[float, float]:
    """The base and tax ``box`` of the 303 return of ``per`` lists for one document."""
    lines = [r for r in (await _return(client, auth, "303", per, box=box))["lines"] if r["doc_id"] == doc_id]
    return round(sum(r["base"] for r in lines), 2), round(sum(r["tax"] for r in lines), 2)


@pytest.mark.parametrize("side", ["sales", "purchase"])
async def test_a_zero_rated_cash_basis_line_lists_its_base_on_its_tax_day(client, session, zz_modules, side):
    """A cash-basis code at 0% puts no tax pending, so nothing of it waits for a payment: an
    invoice (or bill) of 1000 issued and paid last quarter lists its base of 1000 in last quarter's
    box, as the same code without cash basis does, and nothing this quarter."""
    auth, _ = await _es(client, session)
    cash, _accrual = await _twins(client, auth, side, 0, "zero")
    box = "03" if side == "sales" else "28"
    doc = await _issued(client, auth, "invoice" if side == "sales" else "bill", [line(1000.0, cash)], day(-1, 5))
    ok(await pay(client, auth, doc["id"], 1000.0, date=day(-1, 20)))
    assert [_box(await _prepare(client, auth, "303", period("zzES", n)), box)[0] for n in (-1, 0)] == [1000.0, 0.0]


_PAID = {"unpaid": 0, "part-paid": 0.5, "paid": 1, "voided-after-lock": 0, "restored-after-lock": 0}


@pytest.mark.parametrize("doc_type,history", [
    *(("invoice", h) for h in _PAID), ("bill", "voided-after-lock"), ("credit_note", "voided-after-lock")])
@pytest.mark.parametrize("rate,price", [(0, 1000.0), (1, 0.4), (21, 1000.0)], ids=["zero", "rounds-to-zero", "rated"])
async def test_a_cash_basis_code_lists_each_base_and_tax_in_one_period(client, session, zz_modules, rate, price,
                                                                     doc_type, history):
    """One document on a cash-basis code and its twin on the same code without cash basis, each
    issued last quarter and taken through ``history`` (unpaid; half paid; paid in full; paid, then
    last quarter locked and the payment and the document voided this quarter; the same, then the
    document restored). A credit note is never paid. In each quarter the box lists the tax the
    ledger moved there, nothing is left to classify or outside the boxes, and the cash-basis
    document's base is where its tax is: a code that put no tax pending (0%, or a rate whose tax
    rounds to nothing) lists its base on the tax day exactly as its twin does, and a rated code
    lists the base of the tax that fell due, which over both quarters is the twin's base times the
    share paid."""
    auth, _ = await _es(client, session)
    side = "purchase" if doc_type == "bill" else "sales"
    box, role = ("28", "tax_input") if side == "purchase" else ("03", "tax_output")
    twins = await _twins(client, auth, side, rate, "zero" if rate == 0 else "standard")
    docs = [await _issued(client, auth, doc_type, [line(price, c)], day(-1, 5)) for c in twins]
    paid = 0 if doc_type == "credit_note" else _PAID[history]
    for d in docs:
        if history != "unpaid" and doc_type != "credit_note":
            ok(await pay(client, auth, d["id"], d["total"] / (2 if history == "part-paid" else 1), date=day(-1, 20)))
    if history.endswith("after-lock"):
        ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": end(-1)}))
        for d in docs:
            if doc_type != "credit_note":
                ok(await post(client, auth, f"/docs/{d['id']}/void-payment", {"payment_index": 0}))
            ok(await post(client, auth, f"/docs/{d['id']}/void", {}))
            if history == "restored-after-lock":
                ok(await post(client, auth, f"/docs/{d['id']}/unvoid", {}))
    rets = [await _prepare(client, auth, "303", period("zzES", n)) for n in (-1, 0)]
    assert [(_box(r, box)[1], len(r["unclassified"]), len(r["unboxed"])) for r in rets] == [
        (r["reconciliation"][role]["ledger"], 0, 0) for r in rets]
    cash, accrual = [], []
    for d, listed in zip(docs, (cash, accrual)):
        listed.extend([await _doc_box(client, auth, period("zzES", n), box, d["id"]) for n in (-1, 0)])
    if rate == 21:
        assert [round(base * rate / 100, 2) for base, _ in cash] == [tax for _, tax in cash]
        assert round(sum(base for base, _ in cash), 2) == round(accrual[0][0] * paid, 2)
    else:
        assert cash == accrual
        assert sum(base for base, _ in cash) == (0.0 if history == "voided-after-lock" else accrual[0][0])


async def test_a_cash_basis_invoice_lists_a_zero_rated_line_on_its_tax_day_and_a_rated_line_as_it_is_paid(
        client, session, zz_modules):
    """One cash-basis invoice with a 0% line and a 21% line of 1000 each, issued and half paid last
    quarter (1105 of 2210): the 0% line puts nothing pending, so its base of 1000 is listed last quarter like an
    accrual line, while the 21% line lists the half of its base and tax that fell due; each
    quarter's box lists what the ledger moved there."""
    auth, c = await _es(client, session)
    zero, _ = await _twins(client, auth, "sales", 0, "zero")
    inv = await _issued(client, auth, "invoice", [line(1000.0, zero), line(1000.0, c["caja"])], day(-1, 5))
    ok(await pay(client, auth, inv["id"], 1105.0, date=day(-1, 20)))
    rets = [await _prepare(client, auth, "303", period("zzES", n)) for n in (-1, 0)]
    assert [(_box(r, "03")[1], len(r["unclassified"]), len(r["unboxed"])) for r in rets] == [
        (r["reconciliation"]["tax_output"]["ledger"], 0, 0) for r in rets]
    rows = [sorted((r["line_index"], r["base"], r["tax"]) for r in (await _return(
        client, auth, "303", period("zzES", n), box="03"))["lines"] if r["doc_id"] == inv["id"]) for n in (-1, 0)]
    assert rows == [[(0, 1000.0, 0.0), (1, 500.0, 105.0)], []]


@pytest.mark.parametrize("rate", [21, 0], ids=["rated", "zero"])
async def test_goods_of_an_accrual_line_sent_back_later_are_listed_on_that_line_beside_a_cash_basis_line(
        client, session, zz_modules, rate):
    """A bill with a 21% line and a cash-basis line (21%, or 0%), received and paid in full last
    quarter; half the 21% line's goods are sent back this quarter. The input tax that takes back
    is the 21% line's alone: this quarter lists it on that line, the cash-basis line keeps what it
    listed last quarter, and each quarter's box lists what the ledger moved there."""
    from test_receipt_accounting import _receive, _return as _send_back

    auth, c = await _es(client, session)
    cash, _ = await _twins(client, auth, "purchase", rate, "zero" if rate == 0 else "standard")
    skus = [f"AB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    bill = await _issued(client, auth, "bill", [
        {**line(100.0, code_id, quantity=10), "sku": sku, "name": sku} for code_id, sku in zip((c["input"], cash), skus)],
        day(-1, 5))
    ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": 10}
                                                  for i, sku in enumerate(skus))))
    ok(await pay(client, auth, bill["id"], bill["total"], date=day(-1, 20)))
    ok(await _send_back(client, auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"][0], 5))
    rets = [await _prepare(client, auth, "303", period("zzES", n)) for n in (-1, 0)]
    assert [(_box(r, "28")[1], len(r["unclassified"]), len(r["unboxed"])) for r in rets] == [
        (r["reconciliation"]["tax_input"]["ledger"], 0, 0) for r in rets]
    rows = [sorted((r["line_index"], r["base"], r["tax"]) for r in (await _return(
        client, auth, "303", period("zzES", n), box="28"))["lines"] if r["doc_id"] == bill["id"]) for n in (-1, 0)]
    assert rows == [[(0, 1000.0, 210.0), (1, 1000.0, rate * 10.0)], [(0, -500.0, -105.0)]]


async def test_return_takes_back_cash_basis_tax_of_a_credit_application_voided_later(client, session, zz_modules):
    """A cash-basis invoice of 1000 at 21% and 1000 at 10%, half paid and its 10% line credited last
    quarter, the credit's application voided this quarter with no date given: its entry comes off in
    place, on the application's day, while last quarter is open, and the tax it had moved with it:
    each rate goes back to half due, so last quarter lists the 155 the 1155 received makes due and
    this quarter nothing, as the books hold, before the void and after it."""
    auth, c = await _es(client, session)
    red = (await _reduced(client, auth, "sales", False))["IVA reducido caja"]["id"]
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"]), line(1000.0, red)], day(-1, 5))
    ok(await pay(client, auth, inv["id"], 1155.0, date=day(-1, 10)))
    note = await _issued(client, auth, "credit_note", [line(1000.0, red)], day(-1, 11))
    ok(await post(client, auth, f"/docs/{note['id']}/apply-to-invoice", {
        "target_doc_id": inv["id"], "amount": 1100.0, "idempotency_key": uuid.uuid4().hex, "date": day(-1, 12)}))
    listed, held = await _declared(client, session, auth, "03", "tax_output")
    assert (round(sum(listed), 2), listed[1]) == (held, 0.0)
    ok(await post(client, auth, f"/docs/{inv['id']}/void-payment", {"payment_index": 1}))
    assert await _declared(client, session, auth, "03", "tax_output") == ([155.0, 0.0], 155.0)


async def test_a_credit_application_with_no_entry_of_its_own_moves_its_cash_basis_tax_on_the_void_day(
        client, session, zz_modules):
    """A credit note applied twice to a cash-basis invoice, the first application's entry kept
    under the pair's shared id (as entries were written before ids carried the application),
    while the second application is still active: voiding the first leaves the shared entry
    standing, so the cash-basis tax the application had made due goes back pending on the day
    the void gives."""
    from sqlalchemy import select, update

    from celerp.models.projections import Projection
    from celerp.services.ledger_rows import entry_rows

    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(0, 0))
    note = await _issued(client, auth, "credit_note", [line(200.0, c["caja"])], day(0, 0))
    for _ in range(2):
        ok(await post(client, auth, f"/docs/{note['id']}/apply-to-invoice", {
            "target_doc_id": inv["id"], "amount": 121.0, "idempotency_key": uuid.uuid4().hex, "date": day(0, 1)}))
    prefix = f"je:auto:{inv['id']}:"
    await session.execute(update(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == f"{prefix}cnapply:{note['id']}:0",
    ).values(entity_id=f"{prefix}cnapply:{note['id']}"))
    await session.commit()
    ok(await post(client, auth, f"/docs/{inv['id']}/void-payment", {"payment_index": 0, "refund_date": day(0, 2)}))
    moves = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.startswith(f"{prefix}cashbasis:")))).scalars()
    assert sorted((on, round(sum((e.get("debit") or 0) - (e.get("credit") or 0) for e in entry.get("entries") or []
                                 if e.get("account") == entry["entries"][0].get("account")), 2))
                  for row in moves for _, entry, on in entry_rows(row.entity_id, row.state)) == [
        (day(0, 1), 21.0), (day(0, 1), 21.0), (day(0, 2), -21.0)]


async def test_a_cash_basis_move_with_no_day_is_refused(client, session, zz_modules):
    """Every move of cash-basis tax is dated, so the tax it moves lands in a return period: the
    posting primitive refuses one with no day before anything is written."""
    from celerp.services import cash_basis

    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["caja"])], day(0, 1))
    with pytest.raises(ValueError, match="day"):
        await cash_basis._post(session, auth["company_id"], None, inv["id"], {}, cash_basis.MOVE, {}, None)


async def test_return_boxes_reconcile_to_ledger(client, session, zz_modules):
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"]), line(30.0, c["exempt"])], day())
    await _issued(client, auth, "bill", [line(50.0, c["input"])], day())
    await _issued(client, auth, "invoice", [line(500.0, c["vat"])], day(-2))  # an earlier period
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": 0.0, "ledger": 12.0}
    assert ret["reconciliation"]["tax_input"] == {"boxes": 6.0, "excluded": 0.0, "settled": 0.0, "ledger": 6.0}


@pytest.mark.parametrize("prices, discount, vat, exempt", [
    # 10% (or 200 flat) off 1000 at 12% and 1000 exempt: 900 each.
    ((1000.0, 1000.0), {"discount": 10.0, "discount_type": "percentage"}, (900.0, 108.0), (900.0, 0.0)),
    ((1000.0, 1000.0), {"discount": 200.0, "discount_type": "flat"}, (900.0, 108.0), (900.0, 0.0)),
    # A discount of fewer cents than lines: the bases still add up to the lines less the discount.
    ((100.0, 100.0, 1.0), {"discount": 0.01, "discount_type": "flat"}, (199.99, 24.0), (1.0, 0.0)),
    ((*[100.0] * 100, 0.0), {"discount": 0.5, "discount_type": "flat"}, (9999.5, 1200.0), (0.0, 0.0)),
    # A line that takes 100 off shares the discount too: 1000 - 100 - 90 = 810.
    ((1000.0, -100.0, 0.0), {"discount": 10.0, "discount_type": "percentage"}, (810.0, 97.2), (0.0, 0.0)),
])
async def test_return_boxes_hold_the_discounted_base_of_each_rate(client, session, zz_modules, prices, discount, vat, exempt):
    """A header discount over lines at 12% and a last line that is exempt: each box holds the base
    its tax was charged on, and the boxes reconcile to the tax the ledger posted."""
    auth, c = await _ph(client, session)
    *taxed, last = prices
    await _issued(client, auth, "invoice", [*(line(price, c["vat"]) for price in taxed), line(last, c["exempt"])], day(),
                  **discount)
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert _box(ret, "31A") == vat
    assert _box(ret, "32A") == exempt
    assert ret["reconciliation"]["tax_output"] == {"boxes": vat[1], "excluded": 0.0, "settled": 0.0, "ledger": vat[1]}


async def test_return_is_shown_while_documents_has_not_started(client, session, zz_modules, monkeypatch):
    """The return of a company that used Documents is read from core: 1120 holding 12% less 10%."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(1120.0, c["vat"])], day(), prices_include_tax=True,
                  discount=10.0, discount_type="percentage")
    monkeypatch.setitem(sys.modules, "celerp_docs.doc_money", None)
    ret = await _return(client, auth, "2550Q", period("zzPH"))
    assert _box(ret, "31A") == (900.0, 108.0)


async def test_return_places_shipping_and_document_tax(client, session, zz_modules):
    """Every tax a document charges reaches the boxes by the one placement path: the line's, the
    shipping's (the main supply's code by default) and a document tax (listed to classify at the
    position after the shipping), so the box equals the output tax the ledger posts."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    inv = await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day(), shipping=50.0,
                        doc_taxes=[{"code": "Levy 2", "rate": 2.0}])
    levy = sum(t["amount"] for t in inv["doc_taxes"])
    assert levy > 0 and inv["tax"] == 18.0 + levy, inv
    ret = await _prepare(client, auth, "2550Q", per)
    assert [(u["line_index"], u["tax"]) for u in ret["unclassified"]] == [(2, levy)]
    assert _box(ret, "31A") == (150.0, 18.0)
    ok(await post(client, auth, _path("2550Q", per, "lines/classify"),
                  {"doc_id": inv["id"], "line_index": 2, "code_id": c["vat"], "digest": ret["digest"]}))
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["unclassified"] == [] and _box(ret, "31A")[1] == inv["tax"]
    assert ret["reconciliation"]["tax_output"] == {"boxes": inv["tax"], "excluded": 0.0, "settled": 0.0, "ledger": inv["tax"]}
    assert ret["fileable"] is True
    drill = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}", params={"box": "31A"})
    for label in ("1", t("field.shipping"), t("tax_return.line_document_tax")):
        assert f"<td>{label}</td>" in drill.text, (label, drill.text)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    assert await _lock(client, auth) == end()


async def test_return_filing_refused_while_tax_with_no_document_is_unmarked(client, session, zz_modules):
    """Tax posted to the tax account outside a document's taxes is a line of its own: the return
    lists it to classify or exclude, is not fileable, and filing is refused naming it before the
    lock date moves."""
    import uuid

    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "Tax adjustment", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0},
                    {"account": "2120", "debit": 0.0, "credit": 5.0}]}))
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": 0.0, "ledger": 17.0}
    assert [(row["ref_id"], row["tax"]) for row in ret["unclassified"]] == [("Tax adjustment", 5.0)]
    assert ret["fileable"] is False
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert t("tax_return.next_classify") in page.text, page.text
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409 and "tax_return.err_unclassified" in r.text and "Tax adjustment" in r.text, r.text
    assert await _lock(client, auth) is None


async def test_return_filing_refused_while_a_tax_code_reaches_no_box(client, session, zz_modules):
    """Tax whose code carries report tags of no box of this return is in no box: the boxes fall
    short of the tax account, the page lists each such line with its way out, and the refusal
    names the records holding the filing: a document (credit it and issue it again with a code
    that has a box) and a journal entry with no document classified with such a code (unmark it,
    then classify it with a code that has a box). The lock date stays."""
    auth = await zz_company(client, session, "zzPH", "USD")
    c = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                   code("Stray 12", 12, "sales", report_tags=["es_303_03"]),
                                   code("WHT 2", 2, "sales", "withholding", withholding_point="document",
                                        report_tags=["es_303_03"])])
    vat, stray, wht = (c[name]["id"] for name in ("VAT 12", "Stray 12", "WHT 2"))
    per = period("zzPH")
    first = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    second = await _issued(client, auth, "invoice", [line(50.0, stray, wht)], day())
    boxed = await _issued(client, auth, "invoice", [line(100.0, vat)], day(), doc_taxes=[{"code": "Levy 2", "rate": 2.0}])
    levy = sum(t["amount"] for t in boxed["doc_taxes"])
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "Tax adjustment", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0},
                    {"account": "2120", "debit": 0.0, "credit": 5.0}]}))
    ret = await _prepare(client, auth, "2550Q", per)
    for row in sorted(ret["unclassified"], key=lambda row: row["ref_id"] != "Tax adjustment"):
        ok(await post(client, auth, _path("2550Q", per, "lines/classify"),
                      {"doc_id": row["doc_id"], "line_index": row["line_index"], "code_id": stray, "digest": ret["digest"]}))
        ret = await _prepare(client, auth, "2550Q", per)
    assert ret["unclassified"] == []
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": 0.0, "ledger": 35.0 + levy}
    assert sorted((row["ref_id"], row["tax"], row["step"]) for row in ret["unboxed"]) == sorted([
        (first["ref_id"], 12.0, "credit"), (second["ref_id"], 6.0, "credit"), (boxed["ref_id"], levy, "unmark"),
        ("Tax adjustment", 5.0, "unmark")])
    assert ret["fileable"] is False
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert t("tax_return.next_reconcile") in page.text and t("tax_return.no_box_title") in page.text, page.text
    rows = page.text.split('id="tax-return-no-box-table"')[1].split("</table>")[0].split("<tr")
    for ref, step in ((first["ref_id"], "credit"), ("Tax adjustment", "unmark")):
        assert any(ref in row and t(f"tax_return.no_box_step_{step}", start=ret["start"], end=ret["end"], place=t("page.period_lock")) in row for row in rows), (ref, page.text)
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409 and "tax_return.err_unreconciled" in r.text, r.text
    also = {a["params"]["step"]["message_key"]: sorted(a["params"]["refs"].split(", ")) for a in r.json()["detail"]["also"]}
    assert also == {"tax_return.no_box_step_credit": sorted([first["ref_id"], second["ref_id"]]),
                    "tax_return.no_box_step_unmark": sorted([boxed["ref_id"], "Tax adjustment"])}, r.text
    assert await _lock(client, auth) is None


async def test_return_filing_refused_while_a_zero_rated_sale_reaches_no_box(client, session, zz_modules):
    """A return is complete in its bases, not only in its tax: a zero-rated sale books no tax, so
    the tax accounts reconcile without it. When its code's report tag has no box of this return
    the sale is listed in no box with its way out and the filing is refused, while an exempt sale
    stands in its own box beside the taxed one, each base under its own classification. A sale
    credited in part holds the rest of its base, one credited in full holds nothing, and a code
    that carries no report tag reports nothing."""
    auth = await zz_company(client, session, "zzPH", "USD")
    listed = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                        code("Exempt", 0, "sales", "exempt", report_tags=["ph_exempt"]),
                                        code("Zero rated", 0, "sales", "zero", report_tags=["ph_zero_rated"]),
                                        code("Outside", 0, "sales", "out_of_scope")])
    c = {"vat": listed["VAT 12"]["id"], "exempt": listed["Exempt"]["id"]}
    zero, outside = listed["Zero rated"]["id"], listed["Outside"]["id"]
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _issued(client, auth, "invoice", [line(40.0, c["exempt"])], day())
    await _issued(client, auth, "invoice", [line(70.0, outside)], day())
    export = await _issued(client, auth, "invoice", [line(500.0, zero)], day())
    credited = await _issued(client, auth, "invoice", [line(300.0, zero)], day())
    await _issued(client, auth, "credit_note", [line(300.0, zero)], day(days=11), original_doc_id=credited["id"])

    ret = await _prepare(client, auth, "2550Q", per)
    assert (_box(ret, "31A"), _box(ret, "32A")) == ((100.0, 12.0), (40.0, 0.0))
    assert ret["unreconciled"] is None and ret["reconciliation"]["tax_output"]["ledger"] == 12.0
    assert [(row["ref_id"], row["base"], row["tax"], row["step"]) for row in ret["unboxed"]] == [
        (export["ref_id"], 500.0, 0.0, "credit")]
    assert ret["fileable"] is False
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert t("tax_return.next_reconcile") in page.text and export["ref_id"] in page.text.split(
        'id="tax-return-no-box-table"')[1].split("</table>")[0]
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_no_box", r.text
    assert r.json()["detail"]["params"]["refs"] == export["ref_id"]
    assert await _lock(client, auth) is None

    # Credited in part, the sale is listed with the base it still holds; credited in full, with none.
    await _issued(client, auth, "credit_note", [line(200.0, zero)], day(days=12), original_doc_id=export["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert [(row["ref_id"], row["base"], row["tax"]) for row in ret["unboxed"]] == [(export["ref_id"], 300.0, 0.0)]
    await _issued(client, auth, "credit_note", [line(300.0, zero)], day(days=12), original_doc_id=export["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["unboxed"] == [] and ret["fileable"] is True
    assert (await _file(client, auth, "2550Q", per, ret["digest"])).status_code == 200


async def test_void_in_a_filed_quarter_reaches_the_open_return(client, session, zz_modules):
    """An invoice of a filed (locked) quarter voided later stays in that quarter, as its posting
    does, and its decrease lands in the return of the period its reversal posts in; a void in an
    open period leaves the document out of every return."""
    auth, c = await _ph(client, session)
    inv = await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    gone = await _issued(client, auth, "invoice", [line(50.0, c["vat"])], day(0, 0))
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert (await _file(client, auth, "2550Q", period("zzPH"), ret["digest"])).status_code == 200
    ok(await post(client, auth, f"/docs/{inv['id']}/void", {"reason": "error"}))
    ok(await post(client, auth, f"/docs/{gone['id']}/void", {"reason": "error"}))
    filed = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert filed["digest"] == ret["digest"]
    assert _box(filed, "31A") == (100.0, 12.0)
    nxt = await _prepare(client, auth, "2550Q", period("zzPH", 0))
    assert nxt["reconciliation"]["tax_output"] == {"boxes": -12.0, "excluded": 0.0, "settled": 0.0, "ledger": -12.0}
    assert _box(nxt, "31A") == (-100.0, -12.0)


async def test_return_in_company_currency_at_each_document_rate(client, session, zz_modules):
    """A return is in the company's currency: a foreign-currency document's base and tax convert at
    its own rate, as its posting does, so the boxes reconcile to the tax accounts."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"]), line(0.05, c["vat"])], day(),
                  currency="EUR", conversion_rate=2.5)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"] == {"boxes": 42.03, "excluded": 0.0, "settled": 0.0, "ledger": 42.03}
    assert _box(ret, "31A") == (350.13, 42.03)


async def test_return_refuses_a_document_with_no_rate(client, session, zz_modules):
    """An issued foreign-currency document with no rate to the company's currency never becomes
    money on the return: the return names it and the way out."""
    auth, _c = await _ph(client, session)
    await _old_invoice(session, auth, day(), "OLD-EUR", currency="EUR")
    r = await post(client, auth, _path("2550Q", period("zzPH"), "prepare"))
    assert r.status_code == 409, r.text
    assert "OLD-EUR" in r.text and "EUR" in r.text and "exchange rate" in r.text, r.text


async def test_return_amend_never_edits_filed(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", per)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    [filed] = await _events(session, auth, "tax_return.filed")

    again = await _prepare(client, auth, "2550Q", per)
    amend = _path("2550Q", per, "amend")
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Corrected exempt sales", "digest": again["digest"]})
    assert r.status_code == 200 and r.json()["status"] == "amended", r.text
    [amended] = await _events(session, auth, "tax_return.amended")
    assert amended["reason"] == "Corrected exempt sales" and amended["boxes"]
    assert await _events(session, auth, "tax_return.filed") == [filed]

    # V11.
    for body, status, text in (({"idempotency_key": uuid.uuid4().hex, "reason": "", "digest": again["digest"]}, 422, "reason"),
                               ({"idempotency_key": uuid.uuid4().hex, "reason": "x" * 501, "digest": again["digest"]}, 422, "reason"),
                               ({"idempotency_key": uuid.uuid4().hex, "reason": "Late", "digest": "0" * 64}, 409, "prepare again")):
        r = await post(client, auth, amend, body)
        assert r.status_code == status and text in r.text, (body, r.text)
    nothing = period("zzPH", -2)
    other = await _prepare(client, auth, "2550Q", nothing)
    r = await post(client, auth, _path("2550Q", nothing, "amend"), {"idempotency_key": uuid.uuid4().hex, "reason": "Late", "digest": other["digest"]})
    # The refusal names the way out: file it first.
    assert r.status_code == 409 and "nothing to amend" in r.text and "Use Mark filed to file it" in r.text, r.text
    assert len(await _events(session, auth, "tax_return.amended")) == 1


async def test_return_digest_binds_the_boxes_the_figures_are_filed_in(client, session, zz_modules, monkeypatch, data_dir):
    """The digest a return is filed or amended by covers where each figure is reported: when the
    module moves a tax to another box with the accounting unchanged, the digest of the earlier
    preparation is refused until the return is prepared again."""
    import celerp_l10n_zzes.compliance as zzes

    auth, c = await _es(client, session)
    ok(await store_credential(client, auth, "celerp_l10n_zzes"))
    per = period("zzES")
    await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day())
    old = await _prepare(client, auth, "303", per)
    assert _box(old, "03") == (100.0, 21.0)

    def moved(boxes):
        return lambda return_type: [{"box": "07", "label": "Output VAT 21% (new box)", "tags": ["es_303_03"]},
                                    *(b for b in boxes(return_type) if b["box"] != "03")]

    monkeypatch.setattr(zzes.Modelo303, "boxes", staticmethod(moved(zzes.Modelo303.boxes)))
    stale = await _file(client, auth, "303", per, old["digest"])
    assert stale.status_code == 409 and "tax_return.err_stale" in stale.text, stale.text
    assert not await _events(session, auth, "tax_return.filed")
    new = await _prepare(client, auth, "303", per)
    assert new["digest"] != old["digest"] and _box(new, "07") == (100.0, 21.0)
    ok(await _file(client, auth, "303", per, new["digest"]))
    [filed] = await _events(session, auth, "tax_return.filed")
    assert {b["box"]: b["tax"] for b in filed["boxes"]} == {"07": 21.0, "28": 0.0}

    monkeypatch.undo()
    amended = await post(client, auth, _path("303", per, "amend"), {"idempotency_key": uuid.uuid4().hex, "reason": "Box", "digest": new["digest"]})
    assert amended.status_code == 409 and "tax_return.err_stale" in amended.text, amended.text


async def test_return_filing_refused_with_unclassified(client, session, zz_modules, data_dir):
    auth, c = await _es(client, session)
    ok(await store_credential(client, auth, "celerp_l10n_zzes"))
    per = period("zzES")
    old = await _old_invoice(session, auth, day())
    await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day())

    # Period not ended.
    current = await _prepare(client, auth, "303", period("zzES", 0))
    r = await _file(client, auth, "303", period("zzES", 0), current["digest"])
    assert r.status_code == 409 and current["fileable"] is False, r.text
    assert "File it after that day" in r.text, r.text

    # Unclassified lines left: refused naming them.
    ret = await _prepare(client, auth, "303", per)
    assert ret["fileable"] is False
    r = await _file(client, auth, "303", per, ret["digest"])
    assert r.status_code == 409 and "OLD-1" in r.text, r.text

    # Figures changed since prepare.
    ok(await post(client, auth, _path("303", per, "lines/exclude"),
                  {"doc_id": old, "line_index": 0, "reason": "Carried from the old books", "digest": ret["digest"]}))
    ready = await _prepare(client, auth, "303", per)
    assert ready["fileable"] is True, ready["refusal"]
    await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day(days=30))
    r = await _file(client, auth, "303", per, ready["digest"])
    assert r.status_code == 409 and "prepare again" in r.text, r.text
    assert await _events(session, auth, "tax_return.filed") == []


async def test_return_overlap_refused(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", per)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    again = await _prepare(client, auth, "2550Q", per)
    r = await _file(client, auth, "2550Q", per, again["digest"])
    # The refusal names the filed return holding these dates and the way out: amend that one.
    assert r.status_code == 409 and per in r.text and "open that return and amend it" in r.text, r.text
    assert len(await _events(session, auth, "tax_return.filed")) == 1


async def test_a_return_inside_a_filed_one_is_not_shown_ready_to_file(client, session, zz_modules, monkeypatch):
    """After a change of filing frequency, a return whose dates fall inside an already filed one
    is shown as not ready, its page names the filed return and the way out, and Mark filed is
    refused the same way: what the page shows agrees with what filing does."""
    from celerp_l10n_zzph.compliance import Vat2550Q

    auth, c = await _ph(client, session)
    per, last = period("zzPH"), end()
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ok(await _file(client, auth, "2550Q", per, (await _prepare(client, auth, "2550Q", per))["digest"]))
    month = {"period": last[:7], "start": last[:8] + "01", "end": last}
    monkeypatch.setattr(Vat2550Q, "periods", staticmethod(lambda return_type, today: [month]))
    ready = await _prepare(client, auth, "2550Q", month["period"])
    page = (await ui(auth, "GET", f"/reports/tax-returns/2550Q/{month['period']}")).text
    r = await _file(client, auth, "2550Q", month["period"], ready["digest"])
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_overlap", r.text
    assert ready["fileable"] is False and ready["overlap"] == per, ready
    assert t("tax_return.next_overlap", type="2550Q", period=per) in page, page
    assert t("tax_return.next_file", end=last) not in page
    assert len(await _events(session, auth, "tax_return.filed")) == 1


async def test_return_export_through_module(client, session, zz_modules):
    from celerp.modules import slots

    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", per)
    r = await client.get(_path("2550Q", per, "export"), headers=auth["headers"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json"), r.text
    body = json.loads(r.content)
    assert body["form"] == "2550Q" and body["period"] == per
    assert {b["box"]: b["tax"] for b in body["boxes"]}["31A"] == 12.0
    # The return page's Export is a link to the file; the assistant's download tool names the same path.
    screen = f"/reports/tax-returns/2550Q/{per}/export"
    assert f'href="{screen}"' in (await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")).text
    page_file = await ui(auth, "GET", screen)
    assert page_file.status_code == 200 and json.loads(page_file.content) == body, page_file.text
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))

    # Module disabled: the filed return stays readable; prepare, export and amend name the module.
    slots.unregister_module(COUNTRY_MODULE["zzPH"])
    assert (await _return(client, auth, "2550Q", per))["status"] == "filed"
    read = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert read.status_code == 200 and "can only be read" in read.text and "Modules page" in read.text, read.text
    assert "Filed. To correct it" not in read.text and "Boxes and tax accounts" not in read.text
    for action, payload in (("prepare", None), ("export", None), ("amend", {"idempotency_key": uuid.uuid4().hex, "reason": "x", "digest": ret["digest"]})):
        r = (await client.get(_path("2550Q", per, action), headers=auth["headers"]) if action == "export"
             else await post(client, auth, _path("2550Q", per, action), payload))
        assert r.status_code == 409 and "zzPH compliance" in r.text and "Modules page" in r.text, (action, r.text)


async def test_return_periods_from_module_ethiopian(client, session, zz_modules):
    from celerp_l10n_zzet.compliance import MonthlyVat

    auth = await zz_company(client, session, "zzET", "USD")
    sales = await codes(client, auth, [code("VAT 15", 15, "sales", report_tags=["et_output_vat"])])
    listed = ok(await client.get("/tax-returns/et-vat-m/periods", headers=auth["headers"]))["periods"]
    assert listed == MonthlyVat.periods("et-vat-m", TODAY)
    page = (await ui(auth, "GET", "/reports/tax-returns")).text
    assert all(f'/reports/tax-returns/et-vat-m/{p["period"]}"' in page for p in listed)

    last = listed[1]  # the last month that has ended
    await _issued(client, auth, "invoice", [line(100.0, sales["VAT 15"]["id"])], last["start"])
    await _issued(client, auth, "invoice", [line(100.0, sales["VAT 15"]["id"])], listed[0]["start"])
    assert _box(await _prepare(client, auth, "et-vat-m", last["period"]), "10") == (100.0, 15.0)


async def test_unclassified_lines_listed_in_return(client, session, zz_modules):
    auth, c = await _es(client, session)
    per = period("zzES")
    old = await _old_invoice(session, auth, day())
    await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day())
    ret = await _prepare(client, auth, "303", per)
    assert [(u["doc_id"], u["line_index"], u["base"], u["tax"]) for u in ret["unclassified"]] == [
        (old, 0, 1000.0, 70.0)]
    page = await ui(auth, "GET", f"/reports/tax-returns/303/{per}")
    assert page.status_code == 200 and "OLD-1" in page.text and f'href="/docs/{old}"' in page.text


@pytest.mark.parametrize("inclusive, goods, fields, unclassified, box", [
    # 100 at the 21% code beside 100 at a bare 5%: 100/21 in the box, 100/5 to classify.
    (False, [(100.0, "iva", None), (100.0, None, 5.0)], {}, [(1, 100.0, 5.0)], (100.0, 21.0)),
    # The same lines less a flat 20 off 200: each base is 90, so 18.90 and 4.50.
    (False, [(100.0, "iva", None), (100.0, None, 5.0)], {"discount": 20.0, "discount_type": "flat"},
     [(1, 90.0, 4.5)], (90.0, 18.9)),
    # Prices holding their tax: 121 / 1.21 = 100 and 105 / 1.05 = 100.
    (True, [(121.0, "iva", None), (105.0, None, 5.0)], {}, [(1, 100.0, 5.0)], (100.0, 21.0)),
    # A header rate alone: one tax on the document, 5% of 200.
    (False, [(100.0, None, None), (100.0, None, None)], {"tax_rate": 5.0}, [(3, 200.0, 10.0)], (0.0, 0.0)),
])
async def test_a_line_taxed_by_a_bare_rate_is_listed_never_put_in_another_rates_box(
        client, session, zz_modules, inclusive, goods, fields, unclassified, box):
    auth, c = await _es(client, session)
    lines = [{**line(price, *([c[name]] if name else [])), **({"tax_rate": rate} if rate else {})}
             for price, name, rate in goods]
    inv = await _issued(client, auth, "invoice", lines, day(), prices_include_tax=inclusive, **fields)
    assert inv["tax"] == round(box[1] + sum(tax for *_, tax in unclassified), 2), inv
    ret = await _prepare(client, auth, "303", period("zzES"))
    assert [(u["line_index"], u["base"], u["tax"]) for u in ret["unclassified"]] == unclassified
    assert _box(ret, "03") == box
    assert ret["fileable"] is False


async def test_classify_and_exclude_lines(client, session, zz_modules, data_dir):
    from tax_money_support import roles

    auth, c = await _es(client, session)
    ok(await store_credential(client, auth, "celerp_l10n_zzes"))
    per = period("zzES")
    old = await _old_invoice(session, auth, day())
    good = await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day())
    before = (await get(client, auth, old), await roles(session, auth))
    lines = _path("303", per, "lines")
    ret = await _prepare(client, auth, "303", per)
    assert _box(ret, "03") == (100.0, 21.0)

    # V5 cases.
    digest = ret["digest"]
    for action, body, status in (
            ("classify", {"doc_id": old, "line_index": 0, "code_id": "nope", "digest": digest}, 422),
            ("classify", {"doc_id": old, "line_index": 0, "code_id": c["later"], "digest": digest}, 422),
            ("classify", {"doc_id": good["id"], "line_index": 0, "code_id": c["iva"], "digest": digest}, 422),
            ("exclude", {"doc_id": old, "line_index": 0, "reason": "", "digest": digest}, 422),
            ("exclude", {"doc_id": old, "line_index": 0, "reason": "r" * 501, "digest": digest}, 422),
            ("classify", {"doc_id": old, "line_index": 0, "code_id": c["iva"], "digest": "0" * 64}, 409)):
        r = await post(client, auth, f"{lines}/{action}", body)
        assert r.status_code == status, (action, body, r.text)
        if body.get("code_id") == c["later"]:  # no rate in force that day: names the way out
            assert "Pick another code, or add a rate" in r.text and "Settings > Taxes" in r.text, r.text

    ok(await post(client, auth, f"{lines}/classify", {"doc_id": old, "line_index": 0, "code_id": c["iva"],
                                                      "digest": digest}))
    ret = await _prepare(client, auth, "303", per)
    assert ret["unclassified"] == [] and _box(ret, "03") == (1100.0, 91.0)
    ok(await post(client, auth, f"{lines}/unmark", {"doc_id": old, "line_index": 0, "digest": ret["digest"]}))
    ret = await _prepare(client, auth, "303", per)
    assert len(ret["unclassified"]) == 1 and _box(ret, "03") == (100.0, 21.0)

    ok(await post(client, auth, f"{lines}/exclude", {"doc_id": old, "line_index": 0, "reason": "Not ours",
                                                     "digest": ret["digest"]}))
    ret = await _prepare(client, auth, "303", per)
    assert ret["unclassified"] == [] and [(e["doc_id"], e["reason"]) for e in ret["excluded"]] == [(old, "Not ours")]
    assert _box(ret, "03") == (100.0, 21.0)

    # Totals, snapshots and entries never change.
    assert (await get(client, auth, old), await roles(session, auth)) == before

    # A marked line is unmarked before it is marked again: the refusal names the step.
    r = await post(client, auth, f"{lines}/classify", {"doc_id": old, "line_index": 0, "code_id": c["iva"],
                                                       "digest": ret["digest"]})
    assert r.status_code == 422 and "tax_return.err_marked" in r.text and "unmark it first" in r.text, r.text

    # Unmark on a filed period works: the amendment is what records the correction.
    ok(await _file(client, auth, "303", per, ret["digest"]))
    ok(await post(client, auth, f"{lines}/unmark", {"doc_id": old, "line_index": 0, "digest": ret["digest"]}))
    ret = await _prepare(client, auth, "303", per)
    assert len(ret["unclassified"]) == 1 and ret["excluded"] == []
    r = await post(client, auth, _path("303", per, "amend"), {"idempotency_key": uuid.uuid4().hex, "reason": "Ours after all", "digest": ret["digest"]})
    assert r.status_code == 409 and "tax_return.err_unclassified" in r.text, r.text


async def test_certificate_missing_listed(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    ewt = (await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                      code("EWT 2", 2, "sales", "withholding", withholding_point="payment",
                                           report_tags=["WC160"])]))["EWT 2"]["id"]
    missing = await _issued(client, auth, "invoice", [line(1000.0)], day())
    held = await _issued(client, auth, "invoice", [line(1000.0)], day())
    ok(await pay(client, auth, missing["id"], 980.0, [{"code_id": ewt, "amount": 20.0}], date=day(days=20)))
    file_id = await upload(client, auth, held["id"])
    ok(await pay(client, auth, held["id"], 980.0, [{"code_id": ewt, "amount": 20.0, "certificate_file_id": file_id}],
                 date=day(days=20)))
    ret = await _prepare(client, auth, "2550Q", per)
    assert [m["doc_id"] for m in ret["certificates_missing"]] == [missing["id"]]
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert page.status_code == 200 and "Certificate missing" in page.text and missing["ref_id"] in page.text


@pytest.mark.parametrize("doc_type, side", [("invoice", "sales"), ("bill", "purchase")])
async def test_tax_withheld_at_payment_is_in_the_return_of_its_payment(client, session, zz_modules, doc_type, side):
    """Of 100 issued in one quarter, 90 is paid and 10 withheld in the next: the withholding is in
    the return of the quarter of the payment, not of the issue, and comes off in the quarter the
    payment is voided in."""
    auth, _ = await _ph(client, session)
    ewt = (await codes(client, auth, [code("EWT 10", 10, side, "withholding", withholding_point="payment",
                                           report_tags=["ph_exempt"])], side))["EWT 10"]["id"]
    issued = await _issued(client, auth, doc_type, [line(100.0, ewt)], day(-2))

    async def boxes() -> list[tuple[float, float]]:
        return [_box(await _prepare(client, auth, "2550Q", period("zzPH", quarter)), "32A") for quarter in (-2, -1, 0)]

    assert await boxes() == [(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]
    ok(await pay(client, auth, issued["id"], 90.0, [{"code_id": ewt, "amount": 10.0}], date=day()))
    assert await boxes() == [(0.0, 0.0), (100.0, 10.0), (0.0, 0.0)]
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{period('zzPH')}?box=32A")
    assert page.status_code == 200 and issued["ref_id"] in page.text and t("acct.soa_kind_payment") in page.text, page.text
    ok(await post(client, auth, f"/docs/{issued['id']}/void-payment", {"payment_index": 0}))
    assert await boxes() == [(0.0, 0.0), (100.0, 10.0), (-100.0, -10.0)]


@pytest.mark.parametrize("kept", [(10.01,), (5.0, 5.01)], ids=["one code", "two codes"])
@pytest.mark.parametrize("doc_type, side", [("invoice", "sales"), ("bill", "purchase")])
async def test_tax_withheld_from_a_foreign_payment_is_what_its_entry_booked(
        client, session, zz_modules, doc_type, side, kept):
    """100.10 at 1.16 is 116.12 and the 90.09 paid 104.50, so the entry books 11.62 as withheld,
    where 10.01 converts to 11.61 on its own. The return says 11.62, and gives it back on a void."""
    from tax_money_support import _moved, roles

    auth, _ = await _ph(client, session)
    names = [f"EWT {n}" for n in range(len(kept))]
    saved = await codes(client, auth, [code(name, 10, side, "withholding", withholding_point="payment",
                                            report_tags=["ph_exempt"]) for name in names], side)
    issued = await _issued(client, auth, doc_type, [line(100.1)], day(-2), currency="EUR", conversion_rate=1.16)
    before = await roles(session, auth)
    ok(await pay(client, auth, issued["id"], 90.09, [{"code_id": saved[name]["id"], "amount": amount}
                                                     for name, amount in zip(names, kept)], date=day()))
    booked = _moved(before, await roles(session, auth))
    assert 11.62 in [round(abs(v), 2) for v in booked.values()], booked

    async def tax(quarter) -> float:
        return _box(await _prepare(client, auth, "2550Q", period("zzPH", quarter)), "32A")[1]

    assert await tax(-1) == 11.62
    ok(await post(client, auth, f"/docs/{issued['id']}/void-payment", {"payment_index": 0}))
    assert (await tax(-1), await tax(0)) == (11.62, -11.62)


def test_return_projection_refuses_an_event_it_does_not_know():
    from celerp.projections.handlers.tax_return import apply_tax_return_event

    with pytest.raises(ValueError, match="tax_return.reopened"):
        apply_tax_return_event({"status": "filed"}, "tax_return.reopened", {})


@pytest.mark.parametrize("lock", [False, True])
async def test_return_for_a_company_that_is_gone_is_refused(session, lock):
    """A tax return request whose company no longer exists answers 404 naming the company as
    unavailable, read or locked."""
    import uuid

    from fastapi import HTTPException

    from celerp.routers.tax_returns import _company

    with pytest.raises(HTTPException) as exc:
        await _company(session, uuid.uuid4(), lock=lock)
    assert (exc.value.status_code, exc.value.detail) == (404, t("error.company_unavailable"))


def _digest(page) -> str:
    """The digest the return section's forms carry."""
    import re
    return re.search(r'name="digest" value="([0-9a-f]+)"', page.text).group(1)


async def test_return_worked_on_the_page(client, session, zz_modules, data_dir):
    """[S5] [S6] [S7] The list and one return driven through the pages: each state says what comes
    next; Prepare, the line bulk actions, Mark filed and Amend answer with the return section;
    a refusal answers its reason, and a bulk action refused part way shows the lines it marked
    with the reason; an unknown line action is not found; a refused list or export says why."""
    auth, c = await _es(client, session)
    ok(await store_credential(client, auth, "celerp_l10n_zzes"))
    per, base = period("zzES"), "/reports/tax-returns"
    page = f"{base}/303/{per}"

    empty = await ui(auth, "GET", page)
    assert empty.status_code == 200, empty.text
    for text in ("Not prepared yet", "Next: Prepare records these figures.", "No documents in this period"):
        assert text in empty.text, text
    for text in ("Withholding certificates", "Amendments", 'id="tax-return-excluded"'):
        assert text not in empty.text, text
    listed = await ui(auth, "GET", base, params={"type": "303"})
    assert per in listed.text and "Not prepared yet" in listed.text
    assert "No returns prepared yet" in (await ui(auth, "GET", base, params={"status": "filed"})).text
    refused = await ui(auth, "GET", base, params={"status": "bogus"})
    assert refused.status_code == 200 and 'class="error-banner"' in refused.text and "bogus" in refused.text

    olds = [await _old_invoice(session, auth, day(), ref) for ref in ("OLD-1", "OLD-2")]
    await _issued(client, auth, "invoice", [line(100.0, c["iva"])], day())
    prepared = await ui(auth, "POST", f"{page}/prepare")
    assert prepared.status_code == 200 and 'id="tax-return"' in prepared.text, prepared.text
    for text in ("Next: classify or exclude every unclassified line", "Unclassified lines", "OLD-2",
                 f"{page}/lines/classify", "Boxes and tax accounts"):
        assert text in prepared.text, text
    assert (await ui(auth, "POST", f"{page}/lines/bogus", data={"digest": _digest(prepared)})).status_code == 404

    stale = await ui(auth, "POST", f"{page}/lines/exclude",
                     data={"digest": "0" * 64, "reason": "Not ours", "selected": [f"{olds[0]}|0"]})
    assert stale.status_code == 409 and "prepare again" in stale.text, stale.text

    # Two lines excluded, then the third refused: the section shows both with the reason.
    part = await ui(auth, "POST", f"{page}/lines/exclude", data={
        "digest": _digest(prepared), "reason": "Not ours", "selected": [f"{olds[0]}|0", f"{olds[1]}|0", f"{olds[1]}|9"]})
    assert part.status_code == 200 and 'class="error-banner"' in part.text, part.text
    assert "is not an unclassified line" in part.text and "prepare again" not in part.text, part.text
    assert "Excluded lines" in part.text and "All lines are classified" in part.text
    assert f'value="{olds[0]}|0"' in part.text and f'value="{olds[1]}|0"' in part.text

    back = await ui(auth, "POST", f"{page}/lines/unmark", data={"digest": _digest(part), "selected": [f"{olds[1]}|0"]})
    assert back.status_code == 200 and "Next: classify or exclude" in back.text, back.text
    excluded = await ui(auth, "POST", f"{page}/lines/exclude",
                        data={"digest": _digest(back), "reason": "Not ours", "selected": [f"{olds[1]}|0"]})
    assert excluded.status_code == 200 and "Next: classify or exclude" not in excluded.text, excluded.text

    ready = await ui(auth, "POST", f"{page}/prepare")
    assert f"Next: Mark filed records these figures and locks the books through {end()}" in ready.text, ready.text
    current = await ui(auth, "POST", f"{base}/303/{period('zzES', 0)}/prepare")
    assert f"Next: Mark filed once the period has ended on {end(0)}" in current.text, current.text

    assert (await ui(auth, "POST", f"{page}/file", data={"idempotency_key": uuid.uuid4().hex, "digest": "0" * 64})).status_code == 409
    assert 'name="idempotency_key"' in ready.text
    filed = await ui(auth, "POST", f"{page}/file", data={"idempotency_key": uuid.uuid4().hex, "digest": _digest(ready)})
    assert 'name="idempotency_key"' in filed.text
    # Until the authority answers, the next step is its answer, as Amend would refuse.
    assert filed.status_code == 200 and "has not answered the latest submission" in filed.text, filed.text
    assert f'hx-post="{page}/amend"' in filed.text
    # The lines stay on the filed return's page (tax that arrives later is classified there); Mark filed is gone.
    assert "All lines are classified" in filed.text and 'id="tax-return-excluded"' in filed.text
    assert f'hx-post="{page}/file"' not in filed.text

    # The authority answers the filing; an amendment waits for that.
    assert await _run() == 1
    again = await ui(auth, "POST", f"{page}/prepare")
    assert "Filed. To correct it" in again.text, again.text
    amended = await ui(auth, "POST", f"{page}/amend", data={"idempotency_key": uuid.uuid4().hex, "digest": _digest(again), "reason": "Corrected sales"})
    assert amended.status_code == 200 and "Amendments" in amended.text and "Corrected sales" in amended.text, amended.text
    assert "Amendments" in (await ui(auth, "GET", page)).text

    gone = await ui(auth, "GET", f"{base}/303/not-a-period/export")
    assert gone.status_code == 200 and 'class="error-banner"' in gone.text and "not-a-period" in gone.text, gone.text


def test_tax_return_pages_without_a_session_go_to_sign_in():
    """Mounted where no sign-in guard runs first, the list and a return send a signed-out request
    to sign in without reading the API."""
    from unittest.mock import patch

    from fasthtml.common import FastHTML
    from starlette.testclient import TestClient

    from ui.routes.tax_returns import LIST, setup_routes

    app = FastHTML()
    setup_routes(app)
    with patch("ui.api_client._local_client", side_effect=AssertionError("API called")), TestClient(app) as c:
        for path in (LIST, f"{LIST}/303/2026-1T"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == "/login", (path, r.status_code, r.text)


async def test_filed_return_is_corrected_through_the_step_each_refusal_names(client, session, zz_modules):
    """A filed return is corrected by amendment, and every refusal on the way names a step that
    works: tax that arrives after the filing is classified or excluded, a classification that
    reaches no box is unmarked, and the amendment then records."""
    auth = await zz_company(client, session, "zzPH", "USD")
    c = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                   code("Stray 12", 12, "sales", report_tags=["es_303_03"])])
    vat, stray = c["VAT 12"]["id"], c["Stray 12"]["id"]
    per = period("zzPH")
    lines, amend = _path("2550Q", per, "lines"), _path("2550Q", per, "amend")

    async def adjustment(memo: str) -> None:
        ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
            "ts": day(), "memo": memo, "idempotency_token": uuid.uuid4().hex,
            "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0},
                        {"account": "2120", "debit": 0.0, "credit": 5.0}]}))

    async def marked(action: str, row: dict, digest: str, **body):
        return await post(client, auth, f"{lines}/{action}", {
            "doc_id": row["doc_id"], "line_index": row["line_index"], "digest": digest, **body})

    await _issued(client, auth, "invoice", [line(100.0, vat)], day())
    await adjustment("Before filing")
    ret = await _prepare(client, auth, "2550Q", per)
    [used] = ret["unclassified"]
    ok(await marked("classify", used, ret["digest"], code_id=vat))
    ret = await _prepare(client, auth, "2550Q", per)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    [filed] = await _events(session, auth, "tax_return.filed")

    # The correction: the period is unlocked and tax with no document is posted into it.
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": None}))
    await adjustment("After filing")
    ret = await _prepare(client, auth, "2550Q", per)
    [late] = ret["unclassified"]
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Late adjustment", "digest": ret["digest"]})
    assert r.status_code == 409 and "tax_return.err_unclassified" in r.text, r.text
    # The filed return's page offers the step: the hint names it and the bulk actions are there.
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    for text in ("Next: classify or exclude every unclassified line, then Amend with the reason.",
                 f"/reports/tax-returns/2550Q/{per}/lines/classify", "After filing"):
        assert text in page.text, text

    # err_unclassified names Classify: it works, here with a code that reaches no box.
    r = await marked("classify", late, ret["digest"], code_id=stray)
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "2550Q", per)
    assert [(row["ref_id"], row["step"]) for row in ret["unboxed"]] == [("After filing", "unmark")]
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    assert "then Amend with the reason" in page.text
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Late adjustment", "digest": ret["digest"]})
    assert r.status_code == 409, r.text
    # A filed return cannot be filed again (err_overlap), so the step ends in Amend, in the
    # refusal and beside the line on the page.
    [step] = [also["params"]["step"] for also in r.json()["detail"]["also"]]
    assert step["message_key"] == "tax_return.no_box_step_unmark_amend", step
    assert step["message"].endswith("then Amend with the reason.") and "file again" not in step["message"], step
    listed = page.text.split('id="tax-return-no-box-table"')[1].split("</table>")[0]
    assert step["message"] in listed and "file again" not in listed, listed
    again = await _file(client, auth, "2550Q", per, ret["digest"])
    assert again.status_code == 409 and "tax_return.err_overlap" in again.text, again.text

    # The no-box refusal names Unmark: it works on a mark made after the filing.
    r = await marked("unmark", late, ret["digest"])
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "2550Q", per)
    assert [row["ref_id"] for row in ret["unclassified"]] == ["After filing"]

    # err_unclassified names Exclude: it works, and the amendment the refusals named records.
    r = await marked("exclude", late, ret["digest"], reason="Not VAT")
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "2550Q", per)
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Late adjustment", "digest": ret["digest"]})
    assert r.status_code == 200 and r.json()["status"] == "amended", r.text
    # This module sends no return to an authority, so the amendment opens no operation.
    assert r.json()["operation_id"] is None
    assert await _events(session, auth, "tax_return.filed") == [filed]


async def test_line_misclassified_before_filing_is_moved_to_its_box_by_amendment(client, session, zz_modules):
    """A line classified with the wrong code and filed is unmarked, classified with the right
    code and amended: the amendment carries the tax in the right box and names the marks it
    used, and the filing stays as it was recorded."""
    auth = await zz_company(client, session, "zzPH", "USD")
    c = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                   code("Exempt", 12, "sales", report_tags=["ph_exempt"])])
    per = period("zzPH")
    lines, amend = _path("2550Q", per, "lines"), _path("2550Q", per, "amend")
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "Adjustment", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0},
                    {"account": "2120", "debit": 0.0, "credit": 5.0}]}))
    ret = await _prepare(client, auth, "2550Q", per)
    [row] = ret["unclassified"]
    body = {"doc_id": row["doc_id"], "line_index": row["line_index"]}
    key = f"{row['doc_id']}:{row['line']}"
    ok(await post(client, auth, f"{lines}/classify", {**body, "digest": ret["digest"], "code_id": c["VAT 12"]["id"]}))
    ret = await _prepare(client, auth, "2550Q", per)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    [filed] = await _events(session, auth, "tax_return.filed")
    assert {b["box"]: b["tax"] for b in filed["boxes"] if b["box"] in ("31A", "32A")} == {"31A": 5.0, "32A": 0.0}
    assert filed["marks"] == [key]

    # Classify answers with the step to take first; the step works on the mark the filing used.
    r = await post(client, auth, f"{lines}/classify", {**body, "digest": ret["digest"], "code_id": c["Exempt"]["id"]})
    assert r.status_code == 422 and "tax_return.err_marked" in r.text and "unmark it first" in r.text, r.text
    ok(await post(client, auth, f"{lines}/unmark", {**body, "digest": ret["digest"]}))
    # Until the line is marked again the amendment is refused, naming it.
    ret = await _prepare(client, auth, "2550Q", per)
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Wrong box", "digest": ret["digest"]})
    assert r.status_code == 409 and "tax_return.err_unclassified" in r.text and "Adjustment" in r.text, r.text
    ok(await post(client, auth, f"{lines}/classify", {**body, "digest": ret["digest"], "code_id": c["Exempt"]["id"]}))
    ret = await _prepare(client, auth, "2550Q", per)
    amended = ok(await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Wrong box", "digest": ret["digest"]}))

    newest = amended["amendments"][-1]
    assert {b["box"]: b["tax"] for b in newest["boxes"] if b["box"] in ("31A", "32A")} == {"31A": 0.0, "32A": 5.0}
    assert newest["marks"] == [key] and newest["reason"] == "Wrong box"
    assert await _events(session, auth, "tax_return.filed") == [filed]


async def test_filed_return_page_moves_a_classified_line_to_another_box(client, session, zz_modules):
    """On the page of a filed return the lines of a box are ticked and unmarked, classified
    again with the right code and amended."""
    auth = await zz_company(client, session, "zzPH", "USD")
    c = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                   code("Exempt", 12, "sales", report_tags=["ph_exempt"])])
    per = period("zzPH")
    page = f"/reports/tax-returns/2550Q/{per}"
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "Adjustment", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0},
                    {"account": "2120", "debit": 0.0, "credit": 5.0}]}))
    [row] = (await _prepare(client, auth, "2550Q", per))["unclassified"]
    picked = f"{row['doc_id']}|{row['line_index']}"

    async def marked(action: str, shown, **fields):
        r = await ui(auth, "POST", f"{page}/lines/{action}", data={"digest": _digest(shown), "selected": [picked], **fields})
        assert r.status_code == 200 and 'class="error-banner"' not in r.text, r.text
        return r

    shown = await marked("classify", await ui(auth, "POST", f"{page}/prepare"), code_id=c["VAT 12"]["id"])
    filed = await ui(auth, "POST", f"{page}/file", data={"idempotency_key": uuid.uuid4().hex, "digest": _digest(await ui(auth, "POST", f"{page}/prepare"))})
    assert filed.status_code == 200 and "Filed. To correct it" in filed.text, filed.text

    # The box's lines carry the tick and the Unmark that takes the classification off.
    opened = await ui(auth, "GET", page, params={"box": "31A"})
    lines = opened.text.split('id="tax-return-box-table"')[1].split("</table>")[0]
    assert f'value="{picked}"' in lines and "Adjustment" in lines, lines
    assert 'id="bulkbar-tax-return-box"' in opened.text, opened.text
    shown = await marked("unmark", opened)
    assert "Next: classify or exclude every unclassified line, then Amend" in shown.text, shown.text
    await marked("classify", shown, code_id=c["Exempt"]["id"])
    shown = await ui(auth, "POST", f"{page}/prepare")
    amended = await ui(auth, "POST", f"{page}/amend", data={"idempotency_key": uuid.uuid4().hex, "digest": _digest(shown), "reason": "Wrong box"})
    assert amended.status_code == 200 and 'class="error-banner"' not in amended.text, amended.text
    ret = await _prepare(client, auth, "2550Q", per)
    assert (ret["status"], _box(ret, "31A")[1], _box(ret, "32A")[1]) == ("amended", 0.0, 5.0)


_LINE_STATES = ("unclassified", "classified", "excluded")
_RETURN_STATES = ("prepared", "filed", "amended", "rejected")
# What a mark action answers on a line in each state: None when it is recorded, else the refusal
# and the step it names. The state of the return is not in the key: the answer is the same in all of them.
_MARK_CONTRACT = {
    ("unclassified", "classify"): None, ("unclassified", "exclude"): None,
    ("unclassified", "unmark"): ("err_not_marked", None),
    **{(state, action): None if action == "unmark" else ("err_marked", "unmark")
       for state in ("classified", "excluded") for action in ("classify", "exclude", "unmark")}}


def test_mark_column_follows_the_live_actions_and_statuses():
    from ui.routes.tax_returns import _LINE_ACTIONS, _STATUSES

    assert set(_MARK_CONTRACT) == {(state, action) for state in _LINE_STATES for action in _LINE_ACTIONS}
    assert set(_STATUSES) | {"rejected"} == set(_RETURN_STATES)


@pytest.mark.parametrize("state", _RETURN_STATES)
async def test_every_mark_action_leads_to_a_recorded_return_in_every_state(client, session, zz_modules, data_dir,
                                                                           _authority, state):
    """Classify, exclude and unmark on an unclassified, a classified and an excluded line of a
    return that is prepared, filed, amended or rejected by the authority: each action is
    recorded or names a step that then is, the answer is the same in every state of the return,
    and the filing or the amendment then records the figures the marks give."""
    import celerp_l10n_zzes.compliance as zzes

    auth, g, loc = await _setup(client, session, "zzES")
    c = await codes(client, auth, [code("IVA 21", 21, "sales", report_tags=["es_303_03"]),
                                   code("Other box", 21, "sales", report_tags=["es_303_28"])])
    first, other = c["IVA 21"]["id"], c["Other box"]["id"]
    per = "2026-3T"
    path = f"/tax-returns/303/{per}"
    cells = [(line_state, action) for line_state in _LINE_STATES for action in ("classify", "exclude", "unmark")]
    amount = {cell: float(2 ** n) for n, cell in enumerate(cells)}
    memo = {cell: f"{cell[0]} then {cell[1]}" for cell in cells}
    where: dict[tuple, dict] = {}
    named: dict[tuple, str] = {}  # each cell's line, as a mark records it

    async def prepared() -> dict:
        ret = ok(await post(client, auth, f"{path}/prepare"))
        for row in ret["unclassified"]:
            cell = next(cell for cell in cells if memo[cell] == row["ref_id"])
            where[cell] = {"doc_id": row["doc_id"], "line_index": row["line_index"]}
            named[cell] = f"{row['doc_id']}:{row['line']}"
        return ret

    async def posted(line_state: str) -> None:
        for cell in cells:
            if cell[0] == line_state:
                ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
                    "ts": "2026-08-10", "memo": memo[cell], "idempotency_token": uuid.uuid4().hex,
                    "entries": [{"account": "1111", "debit": amount[cell], "credit": 0.0},
                                {"account": "2120", "debit": 0.0, "credit": amount[cell]}]}))

    async def marked(action: str, cell: tuple, code_id: str = other):
        body = {"classify": {"code_id": code_id}, "exclude": {"reason": "Not VAT"}, "unmark": {}}[action]
        return await post(client, auth, f"{path}/lines/{action}", {
            **where[cell], "digest": (await prepared())["digest"], **body})

    async def submitted(reason: str):
        ret = await prepared()
        if state in ("prepared", "rejected"):  # a rejected filing was never accepted: it is filed again
            return await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": ret["digest"]})
        return await post(client, auth, f"{path}/amend", {"idempotency_key": uuid.uuid4().hex, "reason": reason, "digest": ret["digest"]})

    def figures(ret: dict) -> tuple[float, float, set]:
        return _box(ret, "03")[1], _box(ret, "28")[1], {e["doc_id"] for e in ret["excluded"]}

    # The lines the return's first figures use: three classified into box 03, three excluded.
    await posted("classified")
    await posted("excluded")
    await prepared()
    for cell in cells:
        if cell[0] != "unclassified":
            assert (await marked({"classified": "classify", "excluded": "exclude"}[cell[0]], cell, first)).status_code == 200
    used = sorted(named.values())
    ret = await prepared()
    in_first = sum(amount[cell] for cell in cells if cell[0] == "classified")
    assert figures(ret) == (in_first, 0.0, {where[cell]["doc_id"] for cell in cells if cell[0] == "excluded"})

    # The return reaches its state, and three more lines arrive unclassified.
    if state != "prepared":
        zzes.SCRIPT["send"] = "rejected" if state == "rejected" else "accepted"
        ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": ret["digest"]}))
        assert await _run() == 1
        zzes.SCRIPT.clear()
        if state == "amended":
            ok(await post(client, auth, f"{path}/amend", {"idempotency_key": uuid.uuid4().hex, "reason": "Sent again", "digest": ret["digest"]}))
            assert await _run() == 1
        view = ok(await client.get(path, headers=auth["headers"]))
        assert (view["status"], view["authority"]["state"]) == {
            "filed": ("filed", "accepted"), "amended": ("amended", "accepted"), "rejected": ("filed", "rejected")}[state]
        assert (view["amendments"] or [view["filed"]])[-1]["marks"] == used
        ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": None}))
    before = [await _events(session, auth, f"tax_return.{event}") for event in ("filed", "amended")]
    await posted("unclassified")
    assert (await prepared())["status"] == ("prepared" if state == "prepared" else state.replace("rejected", "filed"))

    # Every cell: the action is recorded, or its refusal names a step that is and the action then is.
    for cell in cells:
        line_state, action = cell
        r, expected = await marked(action, cell), _MARK_CONTRACT[cell]
        if expected is None:
            assert r.status_code == 200, (cell, r.text)
            continue
        refusal, step = expected
        assert r.status_code == 422 and f"tax_return.{refusal}" in r.text, (cell, r.text)
        if step:
            assert t(f"tax_return.btn_{step}").lower() in r.json()["detail"]["message"].lower(), (cell, r.text)
            assert (await marked(step, cell)).status_code == 200, cell
            assert (await marked(action, cell)).status_code == 200, cell

    # A line left unmarked holds the submission back by name; classified, it lets it through.
    open_cells = [cell for cell in cells if cell[1] == "unmark"]
    r = await submitted("Corrected")
    assert r.status_code == 409 and "tax_return.err_unclassified" in r.text, r.text
    assert all(memo[cell] in r.text for cell in open_cells), r.text
    for cell in open_cells:
        assert (await marked("classify", cell)).status_code == 200, cell
    done = ok(await submitted("Corrected"))
    in_other = sum(amount[cell] for cell in cells if cell[1] != "exclude")
    assert figures(await prepared()) == (0.0, in_other, {where[cell]["doc_id"] for cell in cells if cell[1] == "exclude"})
    newest = (done["amendments"] or [done["filed"]])[-1]
    assert _box(newest, "03")[1] == 0.0 and _box(newest, "28")[1] == in_other
    assert newest["marks"] == sorted(named.values())
    if state != "prepared":
        # The earlier submissions stay as they were recorded, and the correction reaches the authority.
        after = [await _events(session, auth, f"tax_return.{event}") for event in ("filed", "amended")]
        again = state == "rejected"  # filed again: one more filing, no amendment
        assert after[0][:len(before[0])] == before[0] and len(after[0]) == len(before[0]) + again
        assert after[1][:len(before[1])] == before[1] and len(after[1]) == len(before[1]) + (not again)
        assert done["operation_id"] and await _run() == 1
        assert ok(await client.get(path, headers=auth["headers"]))["authority"]["state"] == "accepted"


@pytest.mark.parametrize("outstanding", [56.0, 42.0, 28.0, 0.0], ids=["all-open", "quarter-used", "half-used", "all-used"])
async def test_a_credit_note_imported_against_a_void_cash_basis_invoice_is_listed_as_its_entries_moved(
        client, session, zz_modules, outstanding):
    """A cash-basis invoice voided, then a credit note of 50 + 6 tax imported against it with
    ``outstanding`` of its 56 still open: the note's issue puts its 6 pending and the release of
    its open credit takes back the open part's share of it, while the used part's stays pending
    as the import found it paid out (as with none of it open), so none of it falls due. Each
    quarter's box lists exactly what the ledger moved on the output tax account (nothing) and
    nothing is left to classify by hand."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    auth, c = await _es(client, session)
    gone = await _issued(client, auth, "invoice", [line(300.0, c["caja"])], day(-1, 5))
    ok(await post(client, auth, f"/docs/{gone['id']}/void", {"reason": "Cancelled", "idempotency_key": uuid.uuid4().hex}))
    session.expire_all()
    state = (await session.execute(select(Projection.state).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == gone["id"]))).scalar_one()
    tax = {**state["line_items"][0]["taxes"][0], "amount": 6.0}
    if "base" in tax:
        tax["base"] = 50.0
    ok(await client.post("/docs/import", headers=auth["headers"], json={
        "entity_id": f"doc:CNV-{uuid.uuid4().hex[:12]}", "event_type": "doc.created", "source": "csv",
        "idempotency_key": uuid.uuid4().hex,
        "data": {"doc_type": "credit_note", "status": "final", "original_doc_id": gone["id"], "issue_date": day(-1, 20),
                 "subtotal": 50.0, "tax": 6.0, "total": 56.0, "amount_outstanding": outstanding,
                 "line_items": [{"name": "Credit", "quantity": 1, "unit_price": 50.0, "line_total": 50.0,
                                 "taxes": [tax]}]}}))
    assert await _by_quarter(client, auth, "03", "tax_output") == [(0.0, 0.0, 0), (0.0, 0.0, 0)]



async def test_a_cash_basis_supplier_credit_note_applied_to_its_bill_lists_what_its_application_made_due(
        client, session, zz_modules):
    """A cash-basis bill of 1000 and a supplier credit note of 100 against it, both at 12%: the
    note is applied to the bill on its issue, which makes 12 of the bill's input tax due and takes
    the note's 12 back, so the quarter's box 28 lists what the ledger moved on the input tax
    account (nothing) and nothing is left to classify by hand."""
    auth = await zz_company(client, session, "zzES", "EUR")
    vat = (await codes(client, auth, [code("Input VAT 12", 12, "purchase", cash_basis=True,
                                           report_tags=["es_303_28"])], "purchase"))["Input VAT 12"]["id"]
    bill = await _issued(client, auth, "bill", [line(1000.0, vat)], day(-1, 5))
    await _issued(client, auth, "debit_note", [line(100.0, vat)], day(-1, 6), original_doc_id=bill["id"])
    ret = await _prepare(client, auth, "303", period("zzES"))
    assert ret["unclassified"] == []
    assert _box(ret, "28")[1] == ret["reconciliation"]["tax_input"]["ledger"] == 0.0


_CASH_FX = {"sales": ("es_303_03", "tax_output"), "purchase": ("es_303_28", "tax_input")}


@pytest.mark.parametrize("rate", [0.1004, 0.1002])
@pytest.mark.parametrize("doc_type", ["invoice", "credit_note", "bill"])
async def test_foreign_tax_over_several_codes_books_its_converted_whole(client, session, zz_modules, data_dir,
                                                                         doc_type, rate):
    """A foreign-currency document whose tax sits on two cash-basis codes books that tax converted
    once and split over the codes, so at any rate it is issued, no line of its entry is below zero,
    the pending tax is exactly the converted tax and nothing is due on the side's tax account
    before payment; paid in full a quarter later, nothing stays pending and that return reconciles."""
    from celerp.services.money import to_base
    from tax_money_support import _posted_lines, roles

    side = "purchase" if doc_type == "bill" else "sales"
    tag, role = _CASH_FX[side]
    auth = await zz_company(client, session, "zzES", "EUR")
    ok(await store_credential(client, auth, "celerp_l10n_zzes"))
    c = await codes(client, auth, [code("Caja 10", 10, side, cash_basis=True, report_tags=[tag]),
                                   code("Caja 21", 21, side, cash_basis=True, report_tags=[tag])], side)
    doc_id = await doc(client, auth, doc_type, [line(150.0, c["Caja 10"]["id"]), line(300.0, c["Caja 21"]["id"])],
                       issue_date=day(-2, 5), currency="USD", conversion_rate=rate)
    d = await finalized(client, auth, doc_id)
    posted = await _posted_lines(session, auth)
    assert [e for e in posted if float(e.get("debit") or 0) < 0 or float(e.get("credit") or 0) < 0] == [], posted
    books = await roles(session, auth)
    assert abs(books.get(f"{role}_pending", 0)) == to_base(d["tax"], rate, "EUR"), books
    assert round(books.get(role, 0), 2) == 0.0, books
    issued = await _prepare(client, auth, "303", period("zzES", -2))
    assert issued["reconciliation"][role]["ledger"] == 0.0, issued["reconciliation"][role]
    if doc_type == "credit_note":
        return
    ok(await pay(client, auth, doc_id, d["total"], date=day(-1, 5)))
    paid = await _prepare(client, auth, "303", period("zzES", -1))
    assert round((await roles(session, auth)).get(f"{role}_pending", 0), 2) == 0.0
    assert paid["unreconciled"] is None and paid["fileable"] is True, paid["reconciliation"][role]


@pytest.mark.parametrize("parts", [(15.0, 63.0), (15.0, 63.0, 7.77)], ids=["two-codes", "three-codes"])
def test_sale_tax_over_cash_basis_codes_splits_the_converted_whole_at_every_rate(parts):
    """Every four-decimal rate from 0.0001 to 1.9: a sale's tax on cash-basis codes only is booked
    on their pending targets in parts that add up to the converted tax, none below zero and none
    left for the output tax account."""
    from celerp.accounting_roles import R
    from celerp.services.auto_je import _sale_tax_lines
    from celerp.services.money import to_base

    acc = {R.TAX_OUTPUT: "2120", R.TAX_OUTPUT_PENDING: "2125"}
    wrong = []
    for n in range(1, 19001):
        rate = n / 10000
        doc = {"currency": "USD", "conversion_rate": rate, "tax": sum(parts),
               "line_items": [{"taxes": [{"code_id": f"c{i}", "amount": a, "cash_basis": True}]}
                              for i, a in enumerate(parts)]}
        tax = to_base(sum(parts), rate, "EUR")
        booked = _sale_tax_lines(doc, acc, "EUR")
        credits = [line["credit"] for line, _ in booked]
        if (any(c < 0 for c in credits) or any(target is None for _, target in booked)
                or round(sum(credits), 2) != tax):
            wrong.append((rate, credits))
    assert wrong == [], f"{len(wrong)} rates, first {wrong[:5]}"


@pytest.mark.parametrize("action", ["file", "amend", "refile"])
@pytest.mark.parametrize("held", ["credential_missing", "transport_absent", "module_off", "both_present"])
async def test_return_readiness_reads_submission_preconditions(client, session, zz_modules, data_dir, _authority,
                                                               monkeypatch, held, action):
    """A return reads ready to file (or to amend, once filed; or to file again, once the
    authority rejected its filing) exactly when Mark filed (or Amend) goes through. With the
    module's credential missing, its return transport not running or the module not in use, the
    return is not shown ready, the action is refused before any operation is opened, and the
    page names that refusal and its way out instead of a generic next step."""
    from html import escape

    import celerp_l10n_zzes.compliance as script
    from celerp.compliance import credentials, operations
    from celerp.modules import slots
    from test_l10n_c_issuance import _op_state

    zzes = COUNTRY_MODULE["zzES"]
    auth, g, _loc = await _setup(client, session, "zzES")
    path, page_path, document = "/tax-returns/303/2026-3T", "/reports/tax-returns/303/2026-3T", "tax_return:303:2026-3T"
    if action != "file":
        prepared = ok(await post(client, auth, f"{path}/prepare"))
        script.SCRIPT["send"] = "rejected" if action == "refile" else "accepted"
        filed = ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex,
                                                              "digest": prepared["digest"]}))
        assert await _run() == 1 and await _op_state(session, filed["operation_id"]) == script.SCRIPT["send"]
        script.SCRIPT.clear()
    elif held == "module_off":
        prepared = ok(await post(client, auth, f"{path}/prepare"))
    if held == "credential_missing":
        await credentials.end(session, await credentials.get(session, auth["company_id"], g["handle"]))
        await session.commit()
    elif held == "transport_absent":
        slots.unregister_module(zzes)
        next(admit(monkeypatch, zzes, handlers={
            ("authority_transport", "return"): "test_l10n_c_issuance:NoSuchTransport"}))
    elif held == "module_off":
        slots.unregister_module(zzes)

    if held == "module_off":  # read only: prepare, like every action, is refused
        digest = prepared["digest"]
        prepared = ok(await client.get(path, headers=auth["headers"]))
        prepared["digest"] = digest
    else:
        prepared = ok(await post(client, auth, f"{path}/prepare"))
    ready = prepared.get("amendable" if action == "amend" else "fileable")
    page = (await ui(auth, "GET", page_path)).text
    session.expire_all()
    opened = await operations.for_document(session, auth["company_id"], document)
    body = {"reason": "Corrected"} if action == "amend" else {}
    r = await post(client, auth, f"{path}/{action.removeprefix('re')}", {"idempotency_key": uuid.uuid4().hex, **body,
                                                     "digest": prepared["digest"]})
    assert ready is (r.status_code == 200), (ready, r.status_code, r.text[:300])
    if held == "both_present":
        assert r.status_code == 200, r.text
        return
    key = {"credential_missing": "compliance.issue_credential", "transport_absent": "compliance.issue_transport",
           "module_off": "tax_return.err_module_off"}[held]
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == key, r.text
    session.expire_all()
    assert await operations.for_document(session, auth["company_id"], document) == opened
    message = r.json()["detail"]["message"]
    assert any(m in page for m in (message, escape(message), escape(message, quote=False))), message
    generic = t("tax_return.next_amend") if action == "amend" else t("tax_return.next_wait", end="2026-09-30")
    assert generic not in page


async def test_a_filing_sent_again_after_a_later_filing_answers_its_own_operation(client, session, zz_modules,
                                                                                    data_dir, _authority):
    """The request of a filing the authority rejected, sent again after the return was filed
    again under another key (that filing unanswered, then accepted, then amended): each request
    is the submission it made and answers its own operation, while the return stays on the
    newer filing. Nothing is opened, recorded, locked or sent, and either key with another
    request is refused as a reused key."""
    import celerp_l10n_zzes.compliance as zzes
    from sqlalchemy import func, select

    from celerp.compliance import operations
    from celerp.models.ledger import LedgerEntry

    auth, _g, _loc = await _setup(client, session, "zzES")
    path, document = "/tax-returns/303/2026-3T", "tax_return:303:2026-3T"

    async def submit(action: str, key: str, **body) -> dict:
        digest = ok(await post(client, auth, f"{path}/prepare"))["digest"]
        return ok(await post(client, auth, f"{path}/{action}", {"idempotency_key": key, "digest": digest, **body}))

    async def books() -> tuple:
        session.expire_all()
        ops = [[(r.seq, r.state) for r in await operations.history(session, auth["company_id"], o.operation_id)]
               for o in await operations.for_document(session, auth["company_id"], document)]
        events = await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"]))
        return ops, events, await _lock(client, auth), len(zzes.CALLS)

    zzes.SCRIPT["send"] = "rejected"
    try:
        first = await submit("file", "a" * 32)
        assert await _run() == 1
    finally:
        zzes.SCRIPT.clear()
    second = await submit("file", "b" * 32)
    a, b = first["operation_id"], second["operation_id"]
    assert a and b and a != b
    sent = {"a": {"idempotency_key": "a" * 32, "digest": first["digest"]},
            "b": {"idempotency_key": "b" * 32, "digest": second["digest"]}}

    async def replay(stage: str):
        before = await books()
        for _ in range(2):
            for key, op in (("a", a), ("b", b)):
                got = ok(await post(client, auth, f"{path}/file", sent[key]))
                assert got["operation_id"] == op, (stage, key, got["operation_id"], op)
                assert got["filed"]["operation_id"] == b, (stage, got["filed"])
            for key in ("a", "b"):
                r = await post(client, auth, f"{path}/file", {**sent[key], "digest": "0" * 64})
                assert r.status_code == 409 and r.json()["detail"]["message_key"] == "request.key_reused", r.text
        assert await books() == before, (stage, before, await books())
        assert before[0][0][-1][1] == "rejected", before[0]

    await replay("later filing unanswered")
    assert await _run() == 1
    await replay("later filing accepted")
    amended = await submit("amend", "c" * 32, reason="A late invoice")
    assert amended["operation_id"] not in (a, b) and await _run() == 1
    await replay("after an amendment")


# What the return shows for its filing: ``own`` (the operation the company opened), ``held``
# (one the company opened for another return or another document), ``missing`` (none the
# company holds), ``theirs`` (another company's).
@pytest.mark.parametrize("sent, shown, answer", [
    (None, {"operation_id": "own"}, None),
    ("own", {"operation_id": "missing"}, "own"),
    ("other return", {"operation_id": "own", "restored_from": "other return"}, None),
    ("invoice", {"operation_id": "own", "restored_from": "invoice"}, None),
    ("missing", {"operation_id": "own", "restored_from": "missing"}, "own"),
    ("missing", {"operation_id": "own", "restored_from": "missing", "amended": True}, "own"),
    ("missing", {"operation_id": "own"}, None),
    ("missing", {"operation_id": "gone", "restored_from": "missing"}, None),
    ("missing", {"operation_id": "invoice", "restored_from": "missing"}, None),
    ("theirs", {"operation_id": "theirs"}, None),
    ("theirs", {"operation_id": "own", "restored_from": "theirs"}, "own"),
], ids=["no-operation", "held-not-shown", "other-return-held", "invoice-held", "carried", "carried-by-amendment",
        "not-carried", "carried-as-gone", "carried-as-invoice", "another-company", "another-company-carried"])
async def test_a_submission_sent_again_answers_only_an_operation_of_its_own_return(client, session, zz_modules, data_dir,
                                                                                   _authority, sent, shown, answer):
    """The operation a submission sent again answers: the company's own ``return`` operation of
    this return that opened it, shown on the return or not. Only where the company holds no
    operation of that id is the one a restore carried it as looked up, and either way an
    operation of another return, another document or another company is never answered and
    never makes way for another lookup."""
    from dataclasses import replace

    from celerp.compliance import operations, returns
    from celerp.models.company import Company

    auth, g, _loc = await _setup(client, session, "zzES")
    other, og, _ = await _setup(client, session, "zzES")
    path = "/tax-returns/303/2026-3T"
    digest = ok(await post(client, auth, f"{path}/prepare"))["digest"]
    own = ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": digest}))
    opening = {"kind": "return", "series": "return:303", "number": "2026-2T", "module": g["module"],
               "module_version": "0.1.0", "actor": None, "submission": {}}
    ids = {"own": own["operation_id"], "missing": f"op_{uuid.uuid4().hex}", "gone": f"op_{uuid.uuid4().hex}",
           "other return": await operations.open_operation(session, auth["company_id"],
                                                           document_id="tax_return:303:2026-2T", **opening),
           "invoice": await operations.open_operation(session, auth["company_id"], **{
               **opening, "document_id": str(uuid.uuid4()), "kind": "invoice", "series": "invoice",
               "number": "INV-0001"}),
           "theirs": await operations.open_operation(session, other["company_id"], **{
               **opening, "document_id": "tax_return:303:2026-3T", "number": "2026-3T", "module": og["module"]})}
    await session.commit()
    company = await session.get(Company, auth["company_id"])
    ret = await returns.resolve(session, company, "303", "2026-3T")
    assert ret.stored["filed"]["operation_id"] == ids["own"]
    entry = {k: ids[v] for k, v in shown.items() if k != "amended"}
    stored = ({**ret.stored, "filed": {"operation_id": ids["gone"]}, "amendments": [entry]} if shown.get("amended")
              else {**ret.stored, "filed": entry, "amendments": []})
    got = await returns._own_operation(session, auth["company_id"], replace(ret, stored=stored),
                                       ids[sent] if sent else None)
    assert got == (ids[answer] if answer else None), (sent, shown, got, ids)


# A classify or exclude mark decides the figure of exactly the line the person marked, through any
# later edit of the document, or stops applying; it never moves to another line.
_MARKED_ITEMS = [{"description": "Ours", "quantity": 1, "unit_price": 1000.0, "line_total": 1000.0,
                  "taxes": [{**_old_tax("Old VAT 7%", 7.0, 0), "amount": 70.0}]},
                 {"description": "Not ours", "quantity": 1, "unit_price": 500.0, "line_total": 500.0,
                  "taxes": [{**_old_tax("Old VAT 7%", 7.0, 0), "amount": 35.0}]}]


async def _two_line_marked(client, session, zz_modules, data_dir) -> tuple[dict, str, str]:
    """A zzES company with an issued two-line invoice from before tax codes, its first line
    classified under IVA 21 and its second excluded as not ours; answers (auth, doc id, period)."""
    from celerp.services.auto_je import _emit_auto_posted_je

    auth, c = await _es(client, session)
    per = period("zzES")
    doc_id = "doc:OLD-2L"
    await _emit_doc(session, auth, doc_id, {
        "doc_type": "invoice", "status": "final", "ref_id": "OLD-2L", "contact_name": "Buyer", "issue_date": day(),
        "currency": "EUR", "subtotal": 1500.0, "tax": 105.0, "total": 1605.0, "amount_paid": 0.0,
        "amount_outstanding": 1605.0, "line_items": _MARKED_ITEMS})
    await _emit_auto_posted_je(
        session, company_id=auth["company_id"], user_id=auth["user_id"], je_id=f"je:auto:{doc_id}:fin",
        record_id=doc_id, idem_create=uuid.uuid4().hex, idem_posted=uuid.uuid4().hex, memo="OLD-2L",
        metadata_={"source_doc": doc_id}, ts=f"{day()}T00:00:00+00:00",
        entries=[{"account": "1120", "debit": 1605.0, "credit": 0.0},
                 {"account": "4100", "debit": 0.0, "credit": 1500.0},
                 {"account": "2120", "debit": 0.0, "credit": 105.0}])
    await session.commit()
    lines = _path("303", per, "lines")
    ret = await _prepare(client, auth, "303", per)
    ok(await post(client, auth, f"{lines}/exclude", {"doc_id": doc_id, "line_index": 1, "reason": "Not ours",
                                                     "digest": ret["digest"]}))
    ok(await post(client, auth, f"{lines}/classify", {"doc_id": doc_id, "line_index": 0, "code_id": c["iva"],
                                                      "digest": (await _prepare(client, auth, "303", per))["digest"]}))
    return auth, doc_id, per


async def test_exclusion_follows_the_line_not_its_position(client, session, zz_modules, data_dir):
    auth, doc_id, per = await _two_line_marked(client, session, zz_modules, data_dir)
    r = await post(client, auth, f"/docs/{doc_id}/revert-to-draft", {})
    assert r.status_code == 200, r.text
    r = await patch_doc(client, auth, doc_id, "line_items", list(reversed(_MARKED_ITEMS)))
    assert r.status_code == 200, r.text
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "303", per)
    assert [e.get("base") for e in ret["excluded"]] in ([500.0], []), ret["excluded"]


_FRESH = {"description": "Fresh", "quantity": 1, "unit_price": 200.0, "line_total": 200.0,
          "taxes": [{**_old_tax("Old VAT 7%", 7.0, 0), "amount": 14.0}]}
_EDITS = {
    "reorder": lambda ls: list(reversed(ls)),
    "insert": lambda ls: [_FRESH, *ls],
    "remove_excluded": lambda ls: [ls[0]],
    "remove_classified": lambda ls: [ls[1]],
    "reissue": lambda ls: ls,
}


@pytest.mark.parametrize("edit", list(_EDITS))
async def test_a_mark_decides_only_the_line_it_was_made_on(client, session, zz_modules, data_dir, edit):
    """Oracle from the lines' own amounts: the classified line (1000.00 at 21%) alone is placed in
    box 03 while it exists, the excluded line (500.00) alone is excluded while it exists, a line
    added after the marks is unclassified, and a line that is gone is neither placed nor excluded."""
    auth, doc_id, per = await _two_line_marked(client, session, zz_modules, data_dir)
    before = await _prepare(client, auth, "303", per)
    assert [(e["base"], e["reason"]) for e in before["excluded"]] == [(500.0, "Not ours")], before["excluded"]
    assert before["unclassified"] == [], before["unclassified"]
    assert _box(before, "03") == (1000.0, 70.0), before["boxes"]
    r = await post(client, auth, f"/docs/{doc_id}/revert-to-draft", {})
    assert r.status_code == 200, r.text
    stored = (await get(client, auth, doc_id))["line_items"]
    assert all(li.get("line_id") for li in stored), stored
    kept = _EDITS[edit](stored)
    r = await patch_doc(client, auth, doc_id, "line_items", kept)
    assert r.status_code == 200, r.text
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "303", per)
    descriptions = {li["description"] for li in kept}
    assert [(e["base"], e["reason"]) for e in ret["excluded"]] == (
        [(500.0, "Not ours")] if "Not ours" in descriptions else []), ret["excluded"]
    assert sorted(u["base"] for u in ret["unclassified"]) == ([200.0] if "Fresh" in descriptions else []), \
        ret["unclassified"]
    assert _box(ret, "03") == ((1000.0, 70.0) if "Ours" in descriptions else (0.0, 0.0)), ret["boxes"]


async def test_a_reorder_posted_without_line_ids_leaves_both_lines_unclassified(client, session, zz_modules, data_dir):
    """Lines reordered and posted without their ids are new lines (normalize_line_ids: neither
    keeps its position's item or description): neither mark lands on the other line, both lines
    show as unclassified, and the return is refused for filing until they are marked again."""
    auth, doc_id, per = await _two_line_marked(client, session, zz_modules, data_dir)
    r = await post(client, auth, f"/docs/{doc_id}/revert-to-draft", {})
    assert r.status_code == 200, r.text
    stored = (await get(client, auth, doc_id))["line_items"]
    bare = [{k: v for k, v in li.items() if k != "line_id"} for li in reversed(stored)]
    r = await patch_doc(client, auth, doc_id, "line_items", bare)
    assert r.status_code == 200, r.text
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, r.text
    ret = await _prepare(client, auth, "303", per)
    assert ret["excluded"] == [], ret["excluded"]
    assert _box(ret, "03") == (0.0, 0.0), ret["boxes"]
    assert sorted(u["base"] for u in ret["unclassified"]) == [500.0, 1000.0], ret["unclassified"]
    assert not ret["fileable"], ret


async def test_a_mark_on_tax_no_line_carries_stays_on_it_when_the_lines_change(client, session, zz_modules, data_dir):
    """Output tax an invoice's entry moved with no line to carry it is one row of its own; a mark
    names it by its role, so it keeps deciding that row when the document's line count changes."""
    from celerp.events.engine import emit_event
    from celerp.services.auto_je import _emit_auto_posted_je

    auth, _ = await _es(client, session)
    per = period("zzES")
    doc_id = "doc:ENTRY-ROW"
    items = [{"description": name, "quantity": 1, "unit_price": 500.0, "line_total": 500.0, "taxes": []}
             for name in ("First", "Second")]
    await _emit_doc(session, auth, doc_id, {
        "doc_type": "invoice", "status": "final", "ref_id": "ENTRY-ROW", "contact_name": "Buyer",
        "issue_date": day(), "currency": "EUR", "subtotal": 1000.0, "tax": 0.0, "total": 1000.0,
        "amount_paid": 0.0, "amount_outstanding": 1000.0, "line_items": items})
    await _emit_auto_posted_je(
        session, company_id=auth["company_id"], user_id=auth["user_id"], je_id=f"je:auto:{doc_id}:fin",
        record_id=doc_id, idem_create=uuid.uuid4().hex, idem_posted=uuid.uuid4().hex, memo="ENTRY-ROW",
        metadata_={"source_doc": doc_id}, ts=f"{day()}T00:00:00+00:00",
        entries=[{"account": "1120", "debit": 1070.0, "credit": 0.0},
                 {"account": "4100", "debit": 0.0, "credit": 1000.0},
                 {"account": "2120", "debit": 0.0, "credit": 70.0}])
    await session.commit()
    ret = await _prepare(client, auth, "303", per)
    [row] = ret["unclassified"]
    assert row["source"] == "entry" and row["tax"] == 70.0, row
    ok(await post(client, auth, f"{_path('303', per, 'lines')}/exclude", {
        "doc_id": doc_id, "line_index": row["line_index"], "reason": "Not ours", "digest": ret["digest"]}))
    await emit_event(session, company_id=auth["company_id"], entity_id=doc_id, entity_type="doc",
                     event_type="doc.updated", actor_id=auth["user_id"], location_id=None, source="api",
                     idempotency_key=uuid.uuid4().hex, metadata_={},
                     data={"fields_changed": {"line_items": {"old": items, "new": items[:1]}}})
    await session.commit()
    ret = await _prepare(client, auth, "303", per)
    assert [(e["source"], e["tax"]) for e in ret["excluded"]] == [("entry", 70.0)], ret["excluded"]
    assert ret["unclassified"] == [], ret["unclassified"]


def test_a_held_submission_s_figures_are_compared_as_held_never_refused_as_if_typed():
    """Recording a submission again compares its figures with the ones held by box (labels and
    order aside). The held ones were read and stored once; comparing them must not read them
    again at the door a typed amount passes, which would refuse a figure the person never typed."""
    from celerp.compliance.returns import _changes

    held = {"references": ["R-1"], "acknowledgement": "A-1", "day": "2026-01-31", "outcome": "accepted",
            "provenance": "recorded", "unresolved": False,
            "boxes": [{"box": "1", "label": "Sales", "base": 100.005, "tax": 7.0}]}
    stated = {"reference": "R-1", "acknowledgement": "A-1", "submitted_on": "2026-01-31", "outcome": "accepted",
              "boxes": [{"box": "1", "label": "Sales now", "base": 100.01, "tax": 7.0}]}
    assert _changes(held, stated) == ({"boxes": stated["boxes"]}, {"boxes"})
    same = {**stated, "boxes": [{"box": "1", "label": "Other", "base": 100.005, "tax": 7}]}
    assert _changes(held, same) == ({}, set())
