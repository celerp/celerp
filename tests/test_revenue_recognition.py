# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Deferred revenue: schedules made at finalize, monthly recognition runs, their posting by
hand or by the dispatcher, reversal, amendments, credit notes and the roll-forward.

Initial conditions per test: a fresh company with the seeded chart (4100 Sales Revenue,
1120 the receivable, 2160 Deferred Revenue). The business day is frozen per test, so the
invoice entry and the runs it plans fall on known dates. A service from 1 January to
31 March 2026 is 90 days: 900.00 recognizes 310.00, 280.00 and 310.00. An item recognizes
over its service period only when its own flag says so; nothing that existed before does.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.auto_je import finalized_entry_day
from test_credit_note_settlement_owned import _post
from test_income_accounts import _category, _draft, _item, _line
from test_set_aside_older_paths import _net

pytestmark = pytest.mark.asyncio

LAPSED = "Automatic recognition stopped: authorization lapsed"


def _freeze(monkeypatch, day: str) -> None:
    """Every business-day decision sees noon UTC on ``day``."""
    from celerp.services import business_time

    instant = datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(business_time, "datetime", _Frozen)


def _key(r) -> str:
    return r.json()["detail"]["message_key"]


def _service(item, amount, start="2026-01-01", end="2026-03-31", name="Annual plan", **extra) -> dict:
    return _line(item, name, amount, service_start=start, service_end=end, **extra)


async def _deferred_item(client, auth, name="Annual plan", **fields) -> str:
    return await _item(client, auth, name, recognize_over_service_period=True, **fields)


async def _invoice(client, auth, lines: list[dict], **extra) -> str:
    doc = await _draft(client, auth, "invoice", lines, **extra)
    r = await _post(client, auth, f"/docs/{doc}/finalize")
    assert r.status_code == 200, r.text
    return doc


async def _schedules(session, auth, doc: str | None = None) -> list[dict]:
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "rev_schedule"))).scalars().all()
    return [{"id": r.entity_id, **r.state} for r in rows if doc is None or r.state.get("doc_id") == doc]


async def _runs(client, auth) -> list[dict]:
    r = await client.get("/accounting/recognition", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return r.json()["runs"]


def _by_month(runs: list[dict]) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for run in runs:
        out.setdefault(run["month"], []).append((run["segment"], run["amount"], run["status"]))
    return {m: sorted(v) for m, v in out.items()}


async def _post_month(client, auth, month: str, **body):
    return await _post(client, auth, f"/accounting/recognition/{month}/post", body)


async def _reverse_month(client, auth, month: str, **body):
    return await _post(client, auth, f"/accounting/recognition/{month}/reverse", body)


async def _run_entries(session, auth) -> list[dict]:
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like("je:auto:rev:%")))).scalars().all()
    return [{"id": r.entity_id, **r.state} for r in rows]


async def _authorize(client, headers, enabled=True):
    return await client.put("/accounting/recognition/setting", headers=headers, json={"enabled": enabled})


async def _tick(session, auth, day: str):
    """One dispatcher pass for the company on ``day``, unattended, in the test's transaction."""
    from contextlib import asynccontextmanager

    from celerp.events.engine import unattended
    from celerp_docs import periodic

    @asynccontextmanager
    async def factory():
        yield session

    await unattended(lambda: periodic.run_company(factory, uuid.UUID(str(auth["company_id"])),
                                                  today=date.fromisoformat(day)))


async def _member(client, session, auth, role: str) -> tuple[dict, str]:
    from test_helpers import invite_user

    email = f"{role}-{uuid.uuid4().hex[:8]}@test.test"
    headers = {"Authorization": f"Bearer {await invite_user(client, session, auth['headers'], email, role)}"}
    users = (await client.get("/companies/me/users", headers=auth["headers"])).json()["items"]
    return headers, next(str(u.get("id") or u.get("user_id")) for u in users if u["email"] == email)


async def _setting(session, auth) -> dict:
    from celerp.models.company import Company

    session.expire_all()
    return (await session.get(Company, auth["company_id"])).settings or {}


# ── schedules at finalize ────────────────────────────────────────────────────────────────

async def test_deferral_policy_creates_schedule_with_posting_off(client, session, auth, monkeypatch):
    """A line selling an item that recognizes over its service period credits Deferred revenue
    and makes a schedule holding the source line, account, period, amount, rate and basis;
    automatic posting is off and nothing is recognized until a run posts."""
    _freeze(monkeypatch, "2026-01-05")
    plan, other = await _deferred_item(client, auth), await _item(client, auth, "Setup fee")
    doc = await _invoice(client, auth, [_service(plan, 900), _line(other, "Setup fee", 100)])
    [schedule] = await _schedules(session, auth, doc)
    deferred = schedule["deferred_account"]
    line_id = (await client.get(f"/docs/{doc}", headers=auth["headers"])).json()["line_items"][0]["line_id"]
    assert schedule["id"] == f"rev:{doc}:{line_id}" and schedule["line_id"] == line_id
    assert schedule["account"] == "4100" and schedule["basis"] == "daily" and schedule["fund_id"] is None
    assert schedule["source_je"] == f"je:auto:{doc}:fin" and schedule["rate"] == 1
    assert schedule["segments"] == [{"start": "2026-01-01", "end": "2026-03-31", "amount": 900.0}]
    assert await _net(session, auth, deferred) == -900.0 and await _net(session, auth, "4100") == -100.0
    setting = (await client.get("/accounting/recognition/setting", headers=auth["headers"])).json()
    assert setting == {"enabled": False, "by": None, "at": None, "lapsed": None}
    assert await _run_entries(session, auth) == []


async def test_existing_items_never_deferred(client, session, auth, monkeypatch):
    """An item made without the flag, even on a line with a service period, posts its revenue
    as every sale did and makes no schedule."""
    _freeze(monkeypatch, "2026-01-05")
    item = await _item(client, auth, "Consulting")
    assert not (await client.get(f"/items/{item}", headers=auth["headers"])).json().get("recognize_over_service_period")
    doc = await _invoice(client, auth, [_service(item, 900)])
    assert await _schedules(session, auth, doc) == []
    assert await _net(session, auth, "4100") == -900.0 and await _net(session, auth, "1120") == 900.0


async def test_deposits_and_restricted_gifts_never_deferred(client, session, auth, monkeypatch):
    """A flagged item in a gift category makes no schedule, and a deposit (a payment taken on
    an invoice on deposit terms) is cash, never a schedule or revenue."""
    _freeze(monkeypatch, "2026-01-05")
    donation = await _category(client, auth, "Donation")
    r = await client.put(f"/companies/me/categories/{donation}/gift", headers=auth["headers"], json={"gift": True})
    assert r.status_code == 200, r.text
    gift = await _deferred_item(client, auth, "Annual gift", category=donation)
    doc = await _invoice(client, auth, [_service(gift, 300, name="Annual gift")])
    assert await _schedules(session, auth, doc) == [] and await _net(session, auth, "4100") == -300.0

    plain = await _item(client, auth, "Workshop")
    deposit = await _invoice(client, auth, [_line(plain, "Workshop", 200)], payment_terms="Deposit (50%)")
    r = await _post(client, auth, f"/docs/{deposit}/payment", {
        "amount": 100, "method": "cash", "payment_date": "2026-01-05", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    assert await _schedules(session, auth) == [] and await _net(session, auth, "4100") == -500.0


async def _sales_agreement(client, auth) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "subscription_invoice", "contact_id": "contact:test-001", "frequency": "monthly",
        "start_date": "2026-01-01", "line_items": [{"description": "Support plan", "quantity": 1,
                                                    "unit_price": 310.0, "line_total": 310.0}]})
    assert r.status_code in (200, 201), r.text
    eid = r.json()["id"]
    assert (await _post(client, auth, f"/subscriptions/{eid}/activate")).status_code == 200
    return eid


async def _bill_due(client, auth, eid: str) -> str:
    r = await _post(client, auth, f"/subscriptions/{eid}/generate-due", {"request_key": str(uuid.uuid4())})
    assert r.status_code == 200, r.text
    return r.json()["doc_id"]


async def test_agreement_flag_defers_its_bills(client, session, auth, monkeypatch):
    """An agreement set to recognize over the service period defers what it bills from then
    on, over each bill's period, even for lines with no item; a bill made before stays as
    it posted, and the flag reads off until it is set."""
    _freeze(monkeypatch, "2026-01-05")
    eid = await _sales_agreement(client, auth)
    agreement = (await client.get(f"/docs/{eid}", headers=auth["headers"])).json()
    assert agreement.get("recognize_over_service_period") in (None, False)
    january = await _bill_due(client, auth, eid)
    assert await _schedules(session, auth, january) == []
    r = await client.patch(f"/subscriptions/{eid}/schedule", headers=auth["headers"],
                           json={"recognize_over_service_period": True})
    assert r.status_code == 200, r.text
    assert (await client.get(f"/docs/{eid}", headers=auth["headers"])).json()["recognize_over_service_period"] is True
    _freeze(monkeypatch, "2026-02-03")
    february = await _bill_due(client, auth, eid)
    [schedule] = await _schedules(session, auth, february)
    assert schedule["segments"] == [{"start": "2026-02-01", "end": "2026-02-28", "amount": 310.0}]
    assert await _net(session, auth, schedule["deferred_account"]) == -310.0


async def test_agreement_flag_refuses_a_value_not_on_or_off(client, auth, monkeypatch):
    _freeze(monkeypatch, "2026-01-05")
    eid = await _sales_agreement(client, auth)
    r = await client.patch(f"/subscriptions/{eid}/schedule", headers=auth["headers"],
                           json={"recognize_over_service_period": "sometimes"})
    assert r.status_code == 422, r.text
    assert (await client.get(f"/docs/{eid}", headers=auth["headers"])).json().get("recognize_over_service_period") is None


async def test_deferred_line_needs_service_period(client, session, auth, monkeypatch):
    """Finalize refuses a deferred line with no service period, or one ending before it starts,
    naming the line; nothing posts."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    for line in (_line(plan, "Annual plan", 900), _service(plan, 900, start="2026-03-01", end="2026-02-01")):
        doc = await _draft(client, auth, "invoice", [line])
        r = await _post(client, auth, f"/docs/{doc}/finalize")
        assert r.status_code == 422 and _key(r) == "recognition.err_service_period", r.text
        assert await _schedules(session, auth, doc) == []


# ── runs ─────────────────────────────────────────────────────────────────────────────────

async def test_partial_first_period_daily_share(client, session, auth, monkeypatch):
    """A service from 20 January for 90 days recognizes 12 days' share in January, and the last
    run is exactly what is left."""
    _freeze(monkeypatch, "2026-01-20")
    plan = await _deferred_item(client, auth)
    doc = await _invoice(client, auth, [_service(plan, 900, start="2026-01-20", end="2026-04-19")])
    [schedule] = await _schedules(session, auth, doc)
    _freeze(monkeypatch, "2026-05-02")
    assert _by_month(await _runs(client, auth)) == {
        "2026-01": [(0, 120.0, "outstanding")], "2026-02": [(0, 280.0, "outstanding")],
        "2026-03": [(0, 310.0, "outstanding")], "2026-04": [(0, 190.0, "outstanding")]}
    for month in ("2026-01", "2026-02", "2026-03", "2026-04"):
        assert (await _post_month(client, auth, month)).status_code == 200
    assert await _net(session, auth, schedule["deferred_account"], prefix="je:") == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -900.0
    [jan] = [e for e in await _run_entries(session, auth) if ":2026-01:" in e["id"]]
    assert jan["ts"].startswith("2026-01-31")


async def test_recognition_run_idempotent_per_schedule_period(client, session, auth, monkeypatch):
    """A run posted by hand, posted again, and then reached by the dispatcher is one entry; the
    repeat answers with that entry."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    _freeze(monkeypatch, "2026-02-03")
    first = await _post_month(client, auth, "2026-01")
    again = await _post_month(client, auth, "2026-01")
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert again.json()["runs"] == first.json()["runs"] and first.json()["runs"][0]["je_id"]
    assert (await _authorize(client, auth["headers"])).status_code == 200
    await _tick(session, auth, "2026-02-03")
    assert len(await _run_entries(session, auth)) == 1


async def test_missed_run_stays_outstanding_and_visible(client, session, auth, monkeypatch):
    """Months that ended unposted stay outstanding in the list, the roll-forward and the summary;
    the dispatcher catches up only the latest ended month, never the older ones."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    _freeze(monkeypatch, "2026-04-05")
    runs = _by_month(await _runs(client, auth))
    assert runs == {"2026-01": [(0, 310.0, "outstanding")], "2026-02": [(0, 280.0, "outstanding")],
                    "2026-03": [(0, 310.0, "outstanding")]}
    summary = (await client.get("/accounting/recognition/summary", headers=auth["headers"])).json()
    assert summary["outstanding"] == 3 and summary["months"] == ["2026-01", "2026-02", "2026-03"]
    roll = (await client.get("/accounting/recognition/roll-forward", headers=auth["headers"],
                             params={"date_from": "2026-01-01", "date_to": "2026-03-31"})).json()
    assert sorted(r["month"] for r in roll["outstanding"]) == ["2026-01", "2026-02", "2026-03"]
    assert (await _authorize(client, auth["headers"])).status_code == 200
    await _tick(session, auth, "2026-04-05")
    runs = _by_month(await _runs(client, auth))
    assert runs["2026-03"] == [(0, 310.0, "posted")]
    assert runs["2026-01"] == [(0, 310.0, "outstanding")] and runs["2026-02"] == [(0, 280.0, "outstanding")]


async def test_closed_period_run_refused(client, session, auth, monkeypatch):
    """A run in a locked month is refused with the lock date and the first open day; posting it
    on that day is a recorded choice, any other day is refused, and a repeat returns the entry."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    _freeze(monkeypatch, "2026-02-10")
    r = await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": "2026-01-31"})
    assert r.status_code == 200, r.text
    r = await _post_month(client, auth, "2026-01")
    assert r.status_code == 409 and _key(r) == "recognition.err_month_locked", r.text
    assert r.json()["detail"]["params"]["lock_date"] == "2026-01-31"
    assert r.json()["detail"]["params"]["first_open"] == "2026-02-01"
    r = await _post_month(client, auth, "2026-01", post_on="2026-02-05")
    assert r.status_code == 422 and _key(r) == "recognition.err_post_on", r.text
    assert await _run_entries(session, auth) == []
    posted = await _post_month(client, auth, "2026-01", post_on="2026-02-01")
    assert posted.status_code == 200, posted.text
    [entry] = await _run_entries(session, auth)
    assert entry["ts"].startswith("2026-02-01")
    repeat = await _post_month(client, auth, "2026-01", post_on="2026-02-01")
    assert repeat.json()["runs"] == posted.json()["runs"] and len(await _run_entries(session, auth)) == 1


async def test_recognition_reverse_refuses_unposted_run(client, session, auth, monkeypatch):
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    _freeze(monkeypatch, "2026-02-03")
    r = await _reverse_month(client, auth, "2026-01")
    assert r.status_code == 409 and _key(r) == "recognition.err_run_not_posted", r.text
    assert await _run_entries(session, auth) == []


async def test_run_reversal_reopens_run(client, session, auth, monkeypatch):
    """Reverse posts the run's lines swapped and the run is outstanding again; a repeat finds it
    outstanding; posting it again is a new entry. A reversal in a locked month takes the first
    open day only as the recorded choice."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    doc = await _invoice(client, auth, [_service(plan, 900)])
    [schedule] = await _schedules(session, auth, doc)
    _freeze(monkeypatch, "2026-02-03")
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    r = await _reverse_month(client, auth, "2026-01")
    assert r.status_code == 200, r.text
    assert _by_month(await _runs(client, auth))["2026-01"] == [(0, 310.0, "outstanding")]
    assert await _net(session, auth, schedule["deferred_account"], prefix="je:") == -900.0
    again = await _reverse_month(client, auth, "2026-01")
    assert again.status_code == 200 and again.json() == r.json()
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    ids = sorted(e["id"] for e in await _run_entries(session, auth))
    assert len(ids) == 3 and any(i.endswith(":2") for i in ids) and any(i.endswith(":reversal") for i in ids)

    assert (await client.post("/accounting/period-lock", headers=auth["headers"],
                              json={"lock_date": "2026-01-31"})).status_code == 200
    r = await _reverse_month(client, auth, "2026-01")
    assert r.status_code == 409 and _key(r) == "recognition.err_month_locked", r.text
    r = await _reverse_month(client, auth, "2026-01", reverse_on="2026-02-01")
    assert r.status_code == 200, r.text
    assert _by_month(await _runs(client, auth))["2026-01"] == [(0, 310.0, "outstanding")]


# ── automatic posting ────────────────────────────────────────────────────────────────────

async def test_auto_post_recognition_requires_authorization(client, session, auth):
    """Automatic posting is off by default; only a member who manages accounting turns it on,
    which records who and when; turning it off clears the record."""
    viewer, _ = await _member(client, session, auth, "viewer")
    r = await _authorize(client, viewer)
    assert r.status_code == 403, r.text
    assert "recognition" not in ((await _setting(session, auth)).get("consents") or {})
    r = await _authorize(client, auth["headers"])
    assert r.status_code == 200, r.text
    consent = (await _setting(session, auth))["consents"]["recognition"]
    assert consent["by"] == str(auth["user_id"]) and consent["at"]
    assert (await _authorize(client, auth["headers"], enabled=False)).status_code == 200
    assert "recognition" not in ((await _setting(session, auth)).get("consents") or {})


@pytest.mark.parametrize("lapse", ["permission", "deactivated"])
async def test_recognition_autopost_stops_when_authorizer_loses_permission(client, session, auth, monkeypatch, lapse):
    """The dispatcher checks the authorizer on every pass: once they lose manage_accounting (moved to
    a role without it) or are deactivated it posts nothing and the summary says so; a manual post still works."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    manager, manager_id = await _member(client, session, auth, "manager")
    assert (await _authorize(client, manager)).status_code == 200
    await _tick(session, auth, "2026-02-02")
    assert _by_month(await _runs(client, auth))["2026-01"] == [(0, 310.0, "posted")]
    if lapse == "permission":
        r = await client.patch(f"/companies/me/users/{manager_id}", headers=auth["headers"], json={"role": "viewer"})
    else:
        r = await client.patch(f"/companies/me/users/{manager_id}", headers=auth["headers"], json={"is_active": False})
    assert r.status_code == 200, r.text
    _freeze(monkeypatch, "2026-03-02")
    await _tick(session, auth, "2026-03-02")
    assert _by_month(await _runs(client, auth))["2026-02"] == [(0, 280.0, "outstanding")]
    summary = (await client.get("/accounting/recognition/summary", headers=auth["headers"])).json()
    assert summary["lapsed"] and summary["message"] == LAPSED
    assert (await _post_month(client, auth, "2026-02")).status_code == 200
    assert len(await _run_entries(session, auth)) == 2


async def test_recognition_autopost_keeps_to_the_pass_budget(client, session, auth, monkeypatch):
    """One dispatcher pass posts at most its budget of runs and reports only what it posted;
    the next pass posts the rest, and a pass with nothing left reports nothing."""
    from celerp_docs import periodic

    monkeypatch.setattr(periodic, "BUDGET", 1)
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    await _invoice(client, auth, [_service(plan, 900)])
    await _invoice(client, auth, [_service(plan, 600)])
    assert (await _authorize(client, auth["headers"])).status_code == 200
    reports = []
    real = periodic._run_operation

    async def spy(*args, **kwargs):
        report = await real(*args, **kwargs)
        if args[2]["handler"].endswith("recognition:run_due"):
            reports.append(report.done)
        return report

    monkeypatch.setattr(periodic, "_run_operation", spy)
    for _ in range(3):
        await _tick(session, auth, "2026-02-02")
        assert len(await _run_entries(session, auth)) == min(len(reports), 2)
    assert reports == [1, 1, 0]
    assert [s for _, _, s in _by_month(await _runs(client, auth))["2026-01"]] == ["posted", "posted"]


# ── amendments, credits and the source ───────────────────────────────────────────────────

async def test_mid_term_amendment_replans_remainder(client, session, auth, monkeypatch):
    """An amendment closes the segment the day before it takes effect and plans what is left
    over the new period; the posted January run is untouched. One effective inside a posted
    run is refused, and so is a new total finer than the currency's minor unit."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    doc = await _invoice(client, auth, [_service(plan, 900)])
    [schedule] = await _schedules(session, auth, doc)
    _freeze(monkeypatch, "2026-02-03")
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    [jan] = await _run_entries(session, auth)
    path = f"/accounting/recognition/schedules/{schedule['id']}/amend"
    r = await _post(client, auth, path, {"effective": "2026-01-10", "service_end": "2026-04-30", "reason": "Extended"})
    assert r.status_code == 409 and _key(r) == "recognition.err_amend_posted", r.text
    r = await _post(client, auth, path, {"effective": "2026-02-15", "service_end": "2026-04-30", "amount": 1000.004})
    assert r.status_code == 422 and _key(r) == "acct.err_amount_minor_unit", r.text   # never rounded to 1000.00
    r = await _post(client, auth, path, {"effective": "2026-02-15", "service_end": "2026-04-30", "reason": "Extended"})
    assert r.status_code == 200, r.text
    [amended] = await _schedules(session, auth, doc)
    assert amended["segments"] == [{"start": "2026-01-01", "end": "2026-02-14", "amount": 450.0},
                                   {"start": "2026-02-15", "end": "2026-04-30", "amount": 450.0}]
    assert amended["amendments"][0]["kind"] == "amend" and amended["amendments"][0]["reason"] == "Extended"
    _freeze(monkeypatch, "2026-05-02")
    assert _by_month(await _runs(client, auth)) == {
        "2026-01": [(0, 310.0, "posted")], "2026-02": [(0, 140.0, "outstanding"), (1, 84.0, "outstanding")],
        "2026-03": [(1, 186.0, "outstanding")], "2026-04": [(1, 180.0, "outstanding")]}
    assert [e for e in await _run_entries(session, auth) if e["id"] == jan["id"]] == [jan]


async def test_cancellation_credit_note_reduces_unrecognized_first(client, session, auth, monkeypatch):
    """A credit note on a scheduled line takes Deferred revenue down first and the revenue
    account only for what was already recognized; the rest is planned again."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    doc = await _invoice(client, auth, [_service(plan, 900)])
    [schedule] = await _schedules(session, auth, doc)
    deferred = schedule["deferred_account"]
    line_id = schedule["line_id"]
    _freeze(monkeypatch, "2026-02-10")
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    note = await _draft(client, auth, "credit_note", [_line(plan, "Annual plan", 100, source_line_id=line_id)],
                        original_doc_id=doc)
    assert (await _post(client, auth, f"/docs/{note}/finalize")).status_code == 200
    assert await _net(session, auth, deferred, prefix="je:") == -490.0
    assert await _net(session, auth, "4100", prefix="je:") == -310.0
    [s] = await _schedules(session, auth, doc)
    assert s["segments"][-1] == {"start": "2026-02-01", "end": "2026-03-31", "amount": 490.0}
    assert s["amendments"][-1]["kind"] == "credit"
    _freeze(monkeypatch, "2026-03-10")
    assert _by_month(await _runs(client, auth))["2026-02"][-1] == (1, 232.54, "outstanding")
    assert (await _post_month(client, auth, "2026-02")).status_code == 200
    note = await _draft(client, auth, "credit_note", [_line(plan, "Annual plan", 400, source_line_id=line_id)],
                        original_doc_id=doc)
    assert (await _post(client, auth, f"/docs/{note}/finalize")).status_code == 200
    assert await _net(session, auth, deferred, prefix="je:") == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -400.0
    assert all(run["amount"] == 0 for run in await _runs(client, auth) if run["month"] == "2026-03")


async def _roll(client, auth, date_to: str) -> dict:
    r = await client.get("/accounting/recognition/roll-forward", headers=auth["headers"],
                         params={"date_from": "2026-01-01", "date_to": date_to})
    assert r.status_code == 200, r.text
    return r.json()


async def _held(client, session, auth, deferred: str, date_to: str = "2026-12-31") -> float:
    """What the schedules still hold unrecognized, which is what Deferred revenue holds: on the
    roll-forward through ``date_to`` and, to the end of the year, on the account itself."""
    roll = await _roll(client, auth, date_to)
    assert roll["closing"] == roll["liability"], roll
    if date_to == "2026-12-31":
        assert -await _net(session, auth, deferred, prefix="je:") == roll["closing"]
    return roll["closing"]


async def _credited_plan(client, session, auth, monkeypatch, amount=100, on="2026-02-10"):
    """A 900 plan over January to March invoiced on 5 January, then on day ``on`` every month
    ended is recognized and a note credits ``amount`` on the plan's line: (invoice, schedule,
    note, item)."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    doc = await _invoice(client, auth, [_service(plan, 900)])
    [schedule] = await _schedules(session, auth, doc)
    _freeze(monkeypatch, on)
    if on > "2026-02":
        assert (await _post_month(client, auth, "2026-01")).status_code == 200
    note = await _note(client, auth, doc, [_line(plan, "Annual plan", amount, source_line_id=schedule["line_id"])])
    return doc, schedule, note, plan


async def _note(client, auth, doc: str, lines: list[dict]) -> str:
    note = await _draft(client, auth, "credit_note", lines, original_doc_id=doc)
    assert (await _post(client, auth, f"/docs/{note}/finalize")).status_code == 200
    return note


async def _void(client, auth, note: str):
    r = await _post(client, auth, f"/docs/{note}/void", {"reason": "Issued in error"})
    assert r.status_code == 200, r.text


async def _unvoid(client, auth, note: str):
    r = await _post(client, auth, f"/docs/{note}/unvoid", {})
    assert r.status_code == 200, r.text


async def _credits(session, auth, doc: str) -> list[float]:
    [s] = await _schedules(session, auth, doc)
    return [a["amount"] for a in s["amendments"] if a["kind"] == "credit"]


async def test_restoring_a_voided_credit_note_credits_what_the_schedule_plans_then(client, session, auth, monkeypatch):
    """A note takes 100 off the plan, is voided, and both months left are recognized while it
    stands void: all 590 goes to revenue. Restoring it then finds nothing planned, so its 100
    comes off the revenue account. The schedule holds what Deferred revenue holds at every step,
    and the runs posted are the ones still standing."""
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    assert await _held(client, session, auth, deferred) == 490.0
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 590.0
    _freeze(monkeypatch, "2026-04-02")
    for month, left in (("2026-02", 310.0), ("2026-03", 0.0)):
        assert (await _post_month(client, auth, month)).status_code == 200
        assert await _held(client, session, auth, deferred) == left
    runs = sorted(e["id"] for e in await _run_entries(session, auth) if e["status"] == "posted")
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -800.0
    assert await _credits(session, auth, doc) == [100.0, -100.0, 0.0]
    assert sorted(e["id"] for e in await _run_entries(session, auth) if e["status"] == "posted") == runs
    for day in ("2026-01-31", "2026-02-09", "2026-02-10", "2026-02-28", "2026-03-31"):
        await _held(client, session, auth, deferred, day)


async def test_a_note_voided_after_its_months_were_recognized_plans_its_credit_on_the_next_open_day(
        client, session, auth, monkeypatch):
    """The plan's months are all recognized with the note standing, then the note is voided:
    the 100 it took is owed again and the service has ended, so it is planned on the first day
    no run covers and April's run recognizes it. Restoring the note before that run takes it
    off Deferred revenue again."""
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    _freeze(monkeypatch, "2026-04-02")
    for month in ("2026-02", "2026-03"):
        assert (await _post_month(client, auth, month)).status_code == 200
    assert await _held(client, session, auth, deferred) == 0.0
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 100.0
    [s] = await _schedules(session, auth, doc)
    assert s["segments"][-1] == {"start": "2026-04-01", "end": "2026-04-01", "amount": 100.0}
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0
    await _void(client, auth, note)
    _freeze(monkeypatch, "2026-05-02")
    assert (await _post_month(client, auth, "2026-04")).status_code == 200
    assert await _held(client, session, auth, deferred) == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -900.0


async def test_a_note_issued_while_another_stands_void_leaves_the_restored_one_what_is_left(
        client, session, auth, monkeypatch):
    """One note is void when a second credits 500 of the 590 still planned. Restoring the first
    takes the 90 left off Deferred revenue and its other 10 off revenue; voiding the second
    then plans its 500 again."""
    doc, schedule, note, plan = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    await _void(client, auth, note)
    second = await _note(client, auth, doc, [_line(plan, "Annual plan", 500, source_line_id=schedule["line_id"])])
    assert await _held(client, session, auth, deferred) == 90.0
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -300.0
    await _void(client, auth, second)
    assert await _held(client, session, auth, deferred) == 500.0
    assert await _net(session, auth, "4100", prefix="je:") == -300.0


async def test_a_note_taken_back_to_draft_and_issued_again_credits_the_schedule_once(client, session, auth, monkeypatch):
    """Back to draft gives the plan its 100 again; issuing the note again takes it off once."""
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    r = await _post(client, auth, f"/docs/{note}/revert-to-draft", {})
    assert r.status_code == 200, r.text
    assert await _held(client, session, auth, deferred) == 590.0
    assert (await _post(client, auth, f"/docs/{note}/finalize")).status_code == 200
    assert await _held(client, session, auth, deferred) == 490.0
    assert await _credits(session, auth, doc) == [100.0, -100.0, 100.0]


async def test_a_plan_credited_in_full_keeps_its_period_through_void_and_restore(client, session, auth, monkeypatch):
    """A note credits the whole plan in its first month: the schedule plans
    nothing and keeps its period. Voiding the note plans the 900 over the same days again,
    restoring it plans nothing again, and the months post nothing."""
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch, amount=900, on="2026-01-20")
    deferred = schedule["deferred_account"]
    assert await _held(client, session, auth, deferred) == 0.0
    [s] = await _schedules(session, auth, doc)
    assert s["segments"] == [{"start": "2026-01-01", "end": "2026-03-31", "amount": 0.0}]
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 900.0
    [s] = await _schedules(session, auth, doc)
    assert s["segments"] == [{"start": "2026-01-01", "end": "2026-03-31", "amount": 900.0}]
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == 0.0
    _freeze(monkeypatch, "2026-04-02")
    assert all(run["amount"] == 0 for run in await _runs(client, auth))


async def test_a_schedule_left_with_no_segment_takes_its_voided_credit_back(client, session, auth, monkeypatch):
    """A schedule an earlier release credited in full holds no segment. Voiding that note plans
    its 900 again on the first day of the note's month, and restoring it takes it off again."""
    from celerp.events.engine import emit_event

    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch, amount=900, on="2026-01-20")
    deferred = schedule["deferred_account"]
    await emit_event(session, company_id=auth["company_id"], entity_id=schedule["id"], entity_type="rev_schedule",
                     event_type="rev_schedule.amended", actor_id=None, location_id=None, source="test",
                     idempotency_key=uuid.uuid4().hex, metadata_={},
                     data={"segments": [], "amendment": {"kind": "amend", "effective": "2026-01-20", "at": "2026-01-20T00:00:00+00:00"}})
    await session.commit()
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 900.0
    [s] = await _schedules(session, auth, doc)
    assert s["segments"] == [{"start": "2026-01-01", "end": "2026-01-01", "amount": 900.0}]
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0


async def test_a_voided_note_on_a_plan_and_a_sale_gives_each_its_part_back(client, session, auth, monkeypatch):
    """An invoice of a 900 plan and 100 of room hire, January recognized, and an unlinked note
    of 200: the plan's share comes off Deferred revenue and the room hire's off its account.
    Voiding the note gives both back, restoring it takes the same parts again."""
    _freeze(monkeypatch, "2026-01-05")
    plan = await _deferred_item(client, auth)
    hire = await _item(client, auth, "Room hire", income_account="4300")
    doc = await _invoice(client, auth, [_service(plan, 900), _line(hire, "Room hire", 100)])
    [schedule] = await _schedules(session, auth, doc)
    deferred = schedule["deferred_account"]
    _freeze(monkeypatch, "2026-02-10")
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    note = await _note(client, auth, doc, [_line(None, "Goodwill", 200)])
    assert await _held(client, session, auth, deferred) == 410.0
    assert await _net(session, auth, "4300", prefix="je:") == -80.0
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 590.0
    assert await _net(session, auth, "4300", prefix="je:") == -100.0
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 410.0
    assert await _net(session, auth, "4300", prefix="je:") == -80.0
    assert await _net(session, auth, "4100", prefix="je:") == -310.0


async def test_a_note_posted_before_notes_recorded_their_spread_is_restored_on_what_is_planned(
        client, session, auth, monkeypatch):
    """A note whose entry holds no record of its spread is voided, the plan's last months are
    recognized, and it is restored: it reads what the schedule plans then, as a note issued
    today does, never the 100 its first entry took off Deferred revenue."""
    from sqlalchemy import update

    from celerp.models.ledger import LedgerEntry
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    rows = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == f"je:auto:{note}:fin",
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().all()
    assert rows and any("revenue_spread" in (row.metadata_ or {}) for row in rows)
    for row in rows:
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == row.id).values(
            metadata_={k: v for k, v in (row.metadata_ or {}).items() if k not in ("revenue_spread", "revenue_linked")}))
    await session.commit()
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 590.0
    _freeze(monkeypatch, "2026-04-02")
    for month in ("2026-02", "2026-03"):
        assert (await _post_month(client, auth, month)).status_code == 200
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 0.0
    assert await _net(session, auth, "4100", prefix="je:") == -800.0


async def test_a_note_an_earlier_release_voided_is_restored_on_the_plan_without_its_old_credit(
        client, session, auth, monkeypatch):
    """An earlier release voided a note and left its 100 on the schedule. Restored now, the note
    takes 100 off the plan once: the schedule holds what Deferred revenue holds, through a
    second void and restore too."""
    from celerp.services import auto_je

    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]

    async def kept(*args, **kwargs):
        return None

    with monkeypatch.context() as earlier_release:
        earlier_release.setattr(auto_je, "withdraw_schedule_credits", kept)
        await _void(client, auth, note)
    assert await _credits(session, auth, doc) == [100.0]
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 490.0
    assert await _credits(session, auth, doc) == [100.0, -100.0, 100.0]
    await _void(client, auth, note)
    assert await _held(client, session, auth, deferred) == 590.0
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 490.0


async def test_a_note_restored_into_a_locked_period_credits_the_schedule_on_the_day_it_posts(
        client, session, auth, monkeypatch):
    """February is locked while the note stands void. Restoring it posts its entry on an open
    day and credits the schedule that day, so the roll-forward reconciles before and after."""
    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    await _void(client, auth, note)
    _freeze(monkeypatch, "2026-03-05")
    assert (await _post_month(client, auth, "2026-02")).status_code == 200
    r = await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": "2026-02-28"})
    assert r.status_code == 200, r.text
    await _unvoid(client, auth, note)
    assert await _held(client, session, auth, deferred) == 210.0
    assert await _held(client, session, auth, deferred, "2026-02-28") == 310.0
    [s] = await _schedules(session, auth, doc)
    [copy] = [r for r in (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.like(f"je:auto:{note}:%unvoid%")))).scalars()]
    posted_on = str(copy.state["ts"])[:10]
    assert posted_on > "2026-02-28" and s["amendments"][-1]["effective"] == posted_on
    day_before = (date.fromisoformat(posted_on) - timedelta(days=1)).isoformat()
    assert await _held(client, session, auth, deferred, day_before) == 310.0
    assert await _held(client, session, auth, deferred, posted_on) == 210.0


async def test_voiding_a_note_again_takes_its_credit_back_once(client, session, auth, monkeypatch):
    """The void's posting step run a second time finds the note credited nowhere and writes
    nothing; a second note issued beside the first takes what the first left."""
    from celerp.services import auto_je

    doc, schedule, note, plan = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    second = await _note(client, auth, doc, [_line(plan, "Annual plan", 50, source_line_id=schedule["line_id"])])
    assert await _held(client, session, auth, deferred) == 440.0
    await _void(client, auth, note)
    for _ in range(2):
        await auto_je.void_for_doc_voided(session, company_id=auth["company_id"], user_id=None, doc_id=note)
        await session.commit()
    assert await _held(client, session, auth, deferred) == 540.0
    assert await _credits(session, auth, doc) == [100.0, 50.0, -100.0]
    await _void(client, auth, second)
    assert await _held(client, session, auth, deferred) == 590.0


async def test_a_note_s_entry_the_doctor_voids_for_want_of_an_issue_gives_its_credit_back(
        client, session, auth, monkeypatch):
    """A note whose history holds no issue keeps an entry it never earned. The doctor voids that
    entry, and the 100 the note took off the plan goes back on the schedule with it."""
    from sqlalchemy import delete

    from celerp.models.ledger import LedgerEntry

    doc, schedule, note, _ = await _credited_plan(client, session, auth, monkeypatch)
    deferred = schedule["deferred_account"]
    assert await _held(client, session, auth, deferred) == 490.0
    await session.execute(delete(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == note,
        LedgerEntry.event_type == "doc.finalized"))
    await session.commit()
    r = await client.post("/admin/doctor?checks=uncaused_recognition_jes&fix=true", headers=auth["headers"])
    assert r.status_code == 200, r.text
    [found] = [c for c in r.json()["results"] if c["check"] == "uncaused_recognition_jes"]
    assert (found["found"], found["fixed"]) == (1, 1), found
    assert await _held(client, session, auth, deferred) == 590.0
    assert await _credits(session, auth, doc) == [100.0, -100.0]


async def test_change_fund_on_a_credited_plan_keeps_each_fund_reconciled_through_the_note_s_void(
        client, session, auth, monkeypatch):
    """An imported invoice of a plan on one fund, January recognized, and a note crediting 100.
    Change fund on the invoice waits for the note to be voided; with it void the plan moves to
    the new fund holding its 590, and the note restored takes its 100 off that fund: the
    schedule holds what Deferred revenue holds, in total and fund by fund, at every step."""
    from test_change_fund import _change_doc
    from test_fund_movements import _setup
    from test_outside_lines import _issued_import

    async def held() -> float:
        r = await client.get("/accounting/recognition/roll-forward", headers=auth["headers"],
                             params={"date_from": "2026-01-01", "date_to": "2026-12-31", "by_fund": "true"})
        assert r.status_code == 200, r.text
        assert all(b["closing"] == b["liability"] for b in [r.json(), *r.json()["by_fund"].values()]), r.json()
        return r.json()["closing"]

    _freeze(monkeypatch, "2026-01-05")
    f = await _setup(client, auth)
    plan = await _deferred_item(client, auth)
    doc = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [_issued_import(doc, [_service(plan, 900)])], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    [schedule] = await _schedules(session, auth, doc)
    _freeze(monkeypatch, "2026-02-10")
    assert (await _post_month(client, auth, "2026-01")).status_code == 200
    note = await _note(client, auth, doc, [_line(plan, "Annual plan", 100, source_line_id=schedule["line_id"])])
    assert await held() == 490.0
    r = await _change_doc(client, session, auth, doc, document=f["U2"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_settled", r.text
    await _void(client, auth, note)
    assert await held() == 590.0
    r = await _change_doc(client, session, auth, doc, document=f["U2"])
    assert r.status_code == 200, r.text
    assert await held() == 590.0
    await _unvoid(client, auth, note)
    assert await held() == 490.0
    r = await client.get("/accounting/recognition/roll-forward", headers=auth["headers"],
                         params={"date_from": "2026-01-01", "date_to": "2026-12-31", "by_fund": "true"})
    assert r.json()["by_fund"][f["U2"]]["closing"] == 490.0
