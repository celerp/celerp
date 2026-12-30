# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Journal report, general ledger, statements of account, and manual journal entries.

Covers:
  - POST /accounting/journal-entries: validation (balance, accounts, leaf-only,
    line shape), period lock, idempotent double-submit, role gates
  - POST /accounting/journal-entries/{id}/void: manual-only, period lock,
    idempotent re-void, reports drop voided entries
  - POST /accounting/journal-entries/bulk-void: per-entry refusals, the batch
    carrying on past one, the selection cap, idempotence, the permission gate
  - GET /accounting/journal: filtering, deterministic order, totals, doc refs,
    FX resolution (doc-level and per-payment rates), source typing
  - GET /accounting/general-ledger: opening/period/closing math, sign
    conventions, trial-balance agreement, zero-sum balance check
  - GET /accounting/soa/{contact_id}: running balance, opening collapse,
    excluded drafts/voids/voided payments, merged-contact redirect signal,
    aging agreement (base currency)
  - POST /accounting/close-year: real-endpoint regression for the
    account_type/cogs fixes
"""

from __future__ import annotations

from decimal import Decimal
import uuid

import pytest

from ui.i18n import refusal_text, t
from celerp.services.permissions import missing_permission_text


async def _reg(client) -> str:
    addr = f"jgs-{uuid.uuid4().hex[:8]}@jgs.test"
    r = await client.post("/auth/register", json={
        "company_name": "JgsCo", "email": addr, "name": "Admin", "password": "validpass1"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _ids(tok: str) -> tuple[uuid.UUID, uuid.UUID]:
    """The registering company and user, read from its own token."""
    from celerp.services.auth import decode_access_token
    claims = decode_access_token(tok)
    return uuid.UUID(str(claims["company_id"])), uuid.UUID(str(claims["sub"]))


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


async def _user_with_role(client, session, admin_token: str, role: str) -> str:
    addr = f"{role}-{uuid.uuid4().hex[:8]}@jgs.test"
    r = await client.post(
        "/companies/me/users",
        json={"name": role.title(), "email": addr, "password": "testpass123", "role": role},
        headers=_h(admin_token),
    )
    assert r.status_code == 200, r.text
    from test_helpers import clear_sessions as _clear_tracker
    await _clear_tracker(session)
    r2 = await client.post("/auth/login", json={"email": addr, "password": "testpass123"})
    assert r2.status_code == 200, r2.text
    return r2.json()["access_token"]


async def _post_manual_je(client, tok, entries, ts="2026-01-15", memo="Adjustment", token=None):
    payload = {
        "ts": ts, "memo": memo, "entries": entries,
        "idempotency_token": token or uuid.uuid4().hex,
    }
    r = await client.post("/accounting/journal-entries", headers=_h(tok), json=payload)
    return r


def _fx(line: dict, currency: str, rate: float) -> dict:
    """The same line, typed in a foreign currency at a rate."""
    return {**line, "currency": currency, "rate": rate}


async def _thb(client, tok):
    """Put the company on a base currency that is not the tested foreign one."""
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})


def _bal(entry_lines):
    """Simple balanced pair: debit bank 1111, credit sales 4100."""
    return [
        {"account": "1111", "debit": entry_lines, "credit": 0},
        {"account": "4100", "debit": 0, "credit": entry_lines},
    ]


async def _journal(client, tok, **params):
    r = await client.get("/accounting/journal", headers=_h(tok), params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _invoice(client, tok, total=100.0, contact_id=None, currency=None, rate=None,
                   issue_date="2026-02-01"):
    payload = {
        "doc_type": "invoice",
        "contact_id": contact_id or "contact:1",
        "issue_date": issue_date,
        "line_items": [{"name": "Widget", "quantity": 1, "unit_price": total, "line_total": total}],
        "subtotal": total, "tax": 0.0, "total": total,
    }
    if currency:
        payload["currency"] = currency
        payload["conversion_rate"] = rate
    r = await client.post("/docs", headers=_h(tok), json=payload)
    assert r.status_code == 200, r.text
    return r.json()["id"]


# ---------------------------------------------------------------------------
# Manual journal entries: create
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_manual_je_posts_and_reaches_reports(client):
    tok = await _reg(client)
    r = await _post_manual_je(client, tok, _bal(150.0))
    assert r.status_code == 200, r.text
    je_id = r.json()["je_id"]
    assert je_id.startswith("je:manual:")

    data = await _journal(client, tok)
    match = [e for e in data["entries"] if e["je_id"] == je_id]
    assert len(match) == 1
    assert match[0]["je_type"] == "manual"
    assert match[0]["status"] == "posted"

    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_from": "2026-01-01", "date_to": "2026-01-31"})).json()
    cash = [l for l in tb["lines"] if l["code"] == "1111"]
    assert cash and Decimal(cash[0]["total_debit"]) == Decimal("150.0")

    ledger = (await client.get("/accounting/ledger/1111", headers=_h(tok))).json()
    assert any(l["je_id"] == je_id for l in ledger["lines"])


@pytest.mark.asyncio
async def test_manual_je_unbalanced_rejected(client):
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 100.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 90.0},
    ])
    assert r.status_code == 422
    assert "balance" in refusal_text(r.json()["detail"]).lower()
    assert (await _journal(client, tok))["entries"] == start["entries"]


@pytest.mark.asyncio
async def test_manual_je_line_validation(client):
    tok = await _reg(client)

    # Unknown account
    r = await _post_manual_je(client, tok, [
        {"account": "9999", "debit": 10.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422

    # Inactive account
    await client.patch("/accounting/accounts/1140", headers=_h(tok), json={"is_active": False})
    r = await _post_manual_je(client, tok, [
        {"account": "1140", "debit": 10.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422

    # Both sides on one line
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 10.0, "credit": 10.0},
        {"account": "4100", "debit": 0, "credit": 0},
    ])
    assert r.status_code == 422

    # Negative amount
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": -10.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": -10.0},
    ])
    assert r.status_code == 422

    # Single line
    r = await _post_manual_je(client, tok, [{"account": "1111", "debit": 10.0, "credit": 0}])
    assert r.status_code == 422

    # Zero total
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 0},
    ])
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_manual_je_parent_account_rejected(client):
    """1130 has child accounts (1130-P etc.); parents are grouping rollups,
    so postings belong on leaf accounts and the parent is refused."""
    tok = await _reg(client)
    r = await _post_manual_je(client, tok, [
        {"account": "1130", "debit": 10.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422
    assert r.json()["detail"]["message_key"] == "posting.destination.header"
    assert r.json()["detail"]["params"] == {"code": "1130"}


@pytest.mark.asyncio
async def test_manual_je_locked_period_rejected(client):
    tok = await _reg(client)
    r = await client.post("/accounting/period-lock", headers=_h(tok),
                          json={"lock_date": "2026-01-31"})
    assert r.status_code == 200
    r = await _post_manual_je(client, tok, _bal(10.0), ts="2026-01-15")
    assert r.status_code == 422
    assert "locked" in refusal_text(r.json()["detail"]).lower()
    # After the lock date it posts fine
    r = await _post_manual_je(client, tok, _bal(10.0), ts="2026-02-01")
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_manual_je_double_submit_dedupes(client):
    tok = await _reg(client)
    shared = uuid.uuid4().hex
    r1 = await _post_manual_je(client, tok, _bal(25.0), token=shared)
    r2 = await _post_manual_je(client, tok, _bal(25.0), token=shared)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["je_id"] == r2.json()["je_id"]
    entries = (await _journal(client, tok))["entries"]
    assert len([e for e in entries if e["je_id"] == r1.json()["je_id"]]) == 1
    # A retry that arrives after its period was locked still answers with the entry it posted.
    assert (await client.post("/accounting/period-lock", headers=_h(tok), json={"lock_date": "2026-01-31"})).status_code == 200
    r3 = await _post_manual_je(client, tok, _bal(25.0), token=shared)
    assert r3.status_code == 200, r3.text
    assert r3.json() == r1.json()


# ---------------------------------------------------------------------------
# Manual journal entries: void
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_void_manual_je(client):
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    je_id = (await _post_manual_je(client, tok, _bal(80.0))).json()["je_id"]

    r = await client.post(f"/accounting/journal-entries/{je_id}/void",
                          headers=_h(tok), json={"reason": "Entered twice"})
    assert r.status_code == 200, r.text

    data = await _journal(client, tok)
    entry = [e for e in data["entries"] if e["je_id"] == je_id][0]
    assert entry["status"] == "void"
    assert entry["void_reason"] == "Entered twice"
    # Voided entries are visible in the journal but out of the totals and reports
    assert Decimal(data["total_debit"]) == Decimal(start["total_debit"])
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok))).json()
    cash = [l for l in tb["lines"] if l["code"] == "1111"]
    assert not cash or Decimal(cash[0]["total_debit"]) == 0

    # Re-void is an idempotent no-op
    r2 = await client.post(f"/accounting/journal-entries/{je_id}/void",
                           headers=_h(tok), json={})
    assert r2.status_code == 200


@pytest.mark.asyncio
async def test_void_auto_je_rejected(client):
    tok = await _reg(client)
    inv = await _invoice(client, tok)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200

    data = await _journal(client, tok)
    auto = [e for e in data["entries"] if e["je_type"] != "manual"]
    assert auto, "finalize should have posted an automatic entry"
    r = await client.post(f"/accounting/journal-entries/{auto[0]['je_id']}/void",
                          headers=_h(tok), json={})
    assert r.status_code == 422
    assert "document" in refusal_text(r.json()["detail"]).lower()


@pytest.mark.asyncio
async def test_void_unknown_je_404(client):
    """The 404 must come from the handler rejecting an unknown entry, not from
    the route being absent: the same route voids a real entry, and the refusal
    carries the route's own message rather than the unknown-address one.
    """
    tok = await _reg(client)
    je_id = (await _post_manual_je(client, tok, _bal(10.0))).json()["je_id"]

    real = await client.post(f"/accounting/journal-entries/{je_id}/void",
                             headers=_h(tok), json={})
    assert real.status_code == 200, real.text  # the route exists and works

    r = await client.post("/accounting/journal-entries/je:manual:nope/void",
                          headers=_h(tok), json={})
    assert r.status_code == 404
    assert r.json()["detail"] != t("error.api_not_found", "en")


@pytest.mark.asyncio
async def test_void_in_locked_period_reverses_on_an_open_date(client):
    """The entry stays posted in its locked period and its reversal posts on the
    business date today, through the same accounts."""
    tok = await _reg(client)
    je_id = (await _post_manual_je(client, tok, _bal(30.0), ts="2026-01-15")).json()["je_id"]
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2026-01-31"})
    r = await client.post(f"/accounting/journal-entries/{je_id}/void",
                          headers=_h(tok), json={"reason": "too late"})
    assert r.status_code == 200, r.text
    reversed_on = r.json()["reversed_on"]
    assert reversed_on > "2026-01-31"
    entries = {e["je_id"]: e for e in (await _journal(client, tok))["entries"]}
    assert entries[je_id]["status"] == "posted" and entries[je_id]["ts"] == "2026-01-15"
    assert entries[f"{je_id}:reversal"]["ts"] == reversed_on


@pytest.mark.asyncio
async def test_void_with_no_open_date_is_refused(client):
    """A lock that covers today leaves no open date for the reversal."""
    tok = await _reg(client)
    je_id = (await _post_manual_je(client, tok, _bal(30.0), ts="2026-01-15")).json()["je_id"]
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2999-12-31"})
    r = await client.post(f"/accounting/journal-entries/{je_id}/void",
                          headers=_h(tok), json={"reason": "too late"})
    assert r.status_code == 422
    assert r.json()["detail"]["message_key"] == "accounting.reversal_no_open_date"
    # Entry is still posted
    entry = [e for e in (await _journal(client, tok))["entries"] if e["je_id"] == je_id][0]
    assert entry["status"] == "posted"


@pytest.mark.asyncio
async def test_role_gates_on_new_endpoints(client, session):
    admin = await _reg(client)
    je_id = (await _post_manual_je(client, admin, _bal(10.0))).json()["je_id"]
    operator = await _user_with_role(client, session, admin, "operator")

    assert (await client.get("/accounting/journal", headers=_h(operator))).status_code == 403
    assert (await client.get("/accounting/general-ledger", headers=_h(operator))).status_code == 403
    assert (await client.get("/accounting/soa/contact:x", headers=_h(operator))).status_code == 403
    r = await _post_manual_je(client, operator, _bal(10.0))
    assert r.status_code == 403
    r = await client.post(f"/accounting/journal-entries/{je_id}/void",
                          headers=_h(operator), json={})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Manual journal entries: bulk void
# ---------------------------------------------------------------------------

async def _bulk_void(client, tok, je_ids, reason=None, reversal_date=None):
    return await client.post("/accounting/journal-entries/bulk-void", headers=_h(tok),
                             json={"je_ids": je_ids, "reason": reason, "reversal_date": reversal_date})


def _by_id(body: dict) -> dict:
    return {r["je_id"]: r for r in body["results"]}


@pytest.mark.asyncio
async def test_bulk_void_voids_every_manual_entry(client):
    tok = await _reg(client)
    a = (await _post_manual_je(client, tok, _bal(15.0))).json()["je_id"]
    b = (await _post_manual_je(client, tok, _bal(25.0))).json()["je_id"]

    r = await _bulk_void(client, tok, [a, b], reason="Duplicated batch")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["voided"], body["refused"]) == (2, 0)
    assert all(x["status"] == "void" for x in body["results"])

    entries = {e["je_id"]: e for e in (await _journal(client, tok))["entries"]}
    for je_id in (a, b):
        assert entries[je_id]["status"] == "void"
        assert entries[je_id]["void_reason"] == "Duplicated batch"


@pytest.mark.asyncio
async def test_bulk_void_refuses_document_driven_entries_per_entry(client):
    """A refusal is recorded against its own entry and the rest of the batch proceeds."""
    tok = await _reg(client)
    manual = (await _post_manual_je(client, tok, _bal(20.0))).json()["je_id"]
    inv = await _invoice(client, tok)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    auto = [e["je_id"] for e in (await _journal(client, tok))["entries"]
            if e["je_type"] != "manual"]
    assert auto, "finalize should have posted an automatic entry"

    r = await _bulk_void(client, tok, [manual, auto[0]], reason="Cleanup")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["voided"], body["refused"]) == (1, 1)
    results = _by_id(body)
    assert results[manual]["status"] == "void"
    assert results[auto[0]]["status"] == "refused"
    # The entry is named by its own je_id, which for an automatic entry carries the
    # document it mirrors, and the detail says what to do with it instead.
    assert "document" in results[auto[0]]["detail"].lower()

    entries = {e["je_id"]: e for e in (await _journal(client, tok))["entries"]}
    assert entries[manual]["status"] == "void"
    assert entries[auto[0]]["status"] != "void"


@pytest.mark.asyncio
async def test_bulk_void_respects_the_period_lock(client):
    """With the lock covering today there is no open date for a reversal: refused."""
    tok = await _reg(client)
    locked = (await _post_manual_je(client, tok, _bal(30.0), ts="2026-01-15")).json()["je_id"]
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2999-12-31"})

    r = await _bulk_void(client, tok, [locked], reason="too late")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["voided"], body["refused"]) == (0, 1)
    detail = body["results"][0]["detail"]
    assert detail["message_key"] == "accounting.reversal_no_open_date"
    assert "2999-12-31" in detail["message"]

    entry = [e for e in (await _journal(client, tok))["entries"] if e["je_id"] == locked][0]
    assert entry["status"] == "posted"


@pytest.mark.asyncio
async def test_bulk_void_continues_after_a_refused_entry(client, session):
    """The middle entry is refused; the two around it are voided.

    A refusal in the middle of a selection has to leave the entries after it alone.
    The order matters: an implementation that raised on the first refusal, or that
    left the session unusable for the entries behind it, would void the first and
    lose the third. The chosen reversal date falls before the middle entry, so that
    one is refused; the last sits in the locked period and reverses on that date.
    """
    tok = await _reg(client)
    first = (await _post_manual_je(client, tok, _bal(11.0), ts="2026-03-05")).json()["je_id"]
    middle = (await _post_manual_je(client, tok, _bal(12.0), ts="2026-03-07")).json()["je_id"]
    last = (await _post_manual_je(client, tok, _bal(13.0), ts="2026-01-20")).json()["je_id"]
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2026-01-31"})

    r = await _bulk_void(client, tok, [first, middle, last], reason="Reversed", reversal_date="2026-03-06")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["voided"], body["refused"]) == (2, 1)
    results = _by_id(body)
    assert results[first]["status"] == "void"
    assert results[middle]["status"] == "refused"
    assert results[middle]["detail"]["message_key"] == "accounting.reversal_date_invalid"
    assert results[last]["status"] == "void"

    entries = {e["je_id"]: e for e in (await _journal(client, tok))["entries"]}
    assert entries[middle]["status"] == "posted" and entries[middle]["reversed_on"] is None
    for je in (first, last):
        assert entries[f"{je}:reversal"]["ts"] == "2026-03-06"


@pytest.mark.asyncio
async def test_bulk_void_is_idempotent(client, session):
    """The same request twice leaves one void event, and the second is not an error."""
    from sqlalchemy import select
    from celerp.models.ledger import LedgerEntry

    tok = await _reg(client)
    je_id = (await _post_manual_je(client, tok, _bal(40.0))).json()["je_id"]

    first = await _bulk_void(client, tok, [je_id], reason="Once")
    assert first.status_code == 200, first.text
    second = await _bulk_void(client, tok, [je_id], reason="Twice")
    assert second.status_code == 200, second.text
    assert Decimal(second.json()["voided"]) == Decimal("1")
    assert second.json()["results"][0]["void_reason"] == "Once"

    events = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.entity_id == je_id,
        LedgerEntry.event_type == "acc.journal_entry.voided"))).scalars().all()
    assert len(events) == 1


@pytest.mark.asyncio
async def test_bulk_void_requires_manage_accounting(client, session):
    """Reading the books is not changing them: a report-only grant cannot void."""
    from test_helpers import grant_permission
    admin = await _reg(client)
    je_id = (await _post_manual_je(client, admin, _bal(10.0))).json()["je_id"]
    reader = await _user_with_role(client, session, admin, "operator")
    await grant_permission(client, _h(admin), "view_financial_reports", "operator")
    assert (await client.get("/accounting/journal", headers=_h(reader))).status_code == 200

    r = await _bulk_void(client, reader, [je_id], reason="Not mine to void")
    assert r.status_code == 403, r.text
    assert refusal_text(r.json()["detail"]) == missing_permission_text("manage_accounting")
    entry = [e for e in (await _journal(client, admin))["entries"] if e["je_id"] == je_id][0]
    assert entry["status"] == "posted"


@pytest.mark.asyncio
async def test_bulk_void_caps_the_selection(client):
    """Over the cap is refused with the count and the limit, not truncated silently."""
    tok = await _reg(client)
    r = await _bulk_void(client, tok, [f"je:manual:{i}" for i in range(201)])
    assert r.status_code == 422, r.text
    assert "201" in refusal_text(r.json()["detail"]) and "200" in refusal_text(r.json()["detail"])

    empty = await _bulk_void(client, tok, [" ", ""])
    assert empty.status_code == 422, empty.text


# ---------------------------------------------------------------------------
# Journal report
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_journal_date_filter_and_order(client):
    tok = await _reg(client)
    ids = {}
    for ts in ("2026-01-10", "2026-01-20", "2026-02-05"):
        ids[ts] = (await _post_manual_je(client, tok, _bal(10.0), ts=ts)).json()["je_id"]

    data = await _journal(client, tok, date_from="2026-01-01", date_to="2026-01-31")
    got = [e["je_id"] for e in data["entries"]]
    assert [e["ts"] for e in data["entries"]] == ["2026-01-10", "2026-01-20"]
    assert ids["2026-01-10"] in got and ids["2026-01-20"] in got
    assert ids["2026-02-05"] not in got
    # Edge dates are inclusive
    edge = await _journal(client, tok, date_from="2026-01-10", date_to="2026-01-10")
    assert [e["je_id"] for e in edge["entries"]] == [ids["2026-01-10"]]
    assert Decimal(edge["total_debit"]) == Decimal("10.0")
    assert Decimal(edge["total_credit"]) == Decimal("10.0")


@pytest.mark.asyncio
async def test_entries_of_one_day_list_in_posting_order(client):
    """Entries sharing a date read in the order they were posted, in the journal, an
    account's ledger and the general ledger's lines, not in the order of their random ids."""
    tok = await _reg(client)
    posted = [(await _post_manual_je(client, tok, _bal(float(n)), ts="2026-03-03")).json()["je_id"]
              for n in range(1, 9)]
    journal = await _journal(client, tok, date_from="2026-03-03", date_to="2026-03-03")
    assert [e["je_id"] for e in journal["entries"]] == posted
    ledger = (await client.get("/accounting/ledger/1111", headers=_h(tok))).json()
    assert [l["je_id"] for l in ledger["lines"]] == posted
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok), params={
        "date_from": "2026-03-01", "date_to": "2026-03-31", "include_lines": "true"})).json()
    cash = next(r for r in gl["rows"] if r["code"] == "1111")
    assert [l["je_id"] for l in cash["lines"]] == posted


@pytest.mark.asyncio
async def test_journal_doc_ref_and_doc_level_fx(client):
    tok = await _reg(client)
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})

    fx_inv = await _invoice(client, tok, total=100.0, currency="USD", rate=35.0)
    assert (await client.post(f"/docs/{fx_inv}/finalize", headers=_h(tok))).status_code == 200
    base_inv = await _invoice(client, tok, total=50.0)
    assert (await client.post(f"/docs/{base_inv}/finalize", headers=_h(tok))).status_code == 200

    data = await _journal(client, tok)
    by_doc = {e["source_doc"]["doc_id"]: e for e in data["entries"] if e.get("source_doc")}
    assert fx_inv in by_doc and base_inv in by_doc
    assert by_doc[fx_inv]["source_doc"]["doc_ref"]
    assert by_doc[fx_inv]["fx"] == {"currency": "USD", "rate": 35.0}
    assert by_doc[base_inv]["fx"] is None


@pytest.mark.asyncio
async def test_journal_payment_uses_payment_rate(client):
    tok = await _reg(client)
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})
    inv = await _invoice(client, tok, total=100.0, currency="USD", rate=35.0)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-02-10", "amount": 100.0, "method": "transfer",
        "bank_account": "1111", "conversion_rate": 36.5, "currency": "USD",
    })
    assert r.status_code == 200, r.text

    data = await _journal(client, tok)
    pay = [e for e in data["entries"]
           if e.get("source_doc") and e["source_doc"]["doc_id"] == inv and e["ts"] == "2026-02-10"]
    assert pay, "payment entry missing from journal"
    assert pay[0]["fx"]["rate"] == 36.5


@pytest.mark.asyncio
async def test_journal_source_typing(client):
    tok = await _reg(client)
    # A transfer entry keeps its je_type so the UI never labels it "Manual"
    banks = (await client.get("/accounting/bank-accounts", headers=_h(tok))).json()["items"]
    from_id = banks[0]["id"]
    r = await client.post("/accounting/bank-accounts", headers=_h(tok), json={
        "bank_name": "SCB", "account_number": "9876543210",
        "currency": "USD", "bank_type": "savings"})
    assert r.status_code == 200, r.text
    to_id = r.json()["id"]
    r = await client.post("/accounting/transfers", headers=_h(tok), json={
        "idempotency_key": uuid.uuid4().hex, "from_bank_id": from_id, "to_bank_id": to_id, "amount": 40.0, "date": "2026-01-12"})
    assert r.status_code == 200, r.text
    manual = (await _post_manual_je(client, tok, _bal(5.0))).json()["je_id"]

    data = await _journal(client, tok)
    types = {e["je_id"]: e["je_type"] for e in data["entries"]}
    assert types[manual] == "manual"
    assert "transfer" in [t for i, t in types.items() if i != manual]


# ---------------------------------------------------------------------------
# Extended journal
# ---------------------------------------------------------------------------

async def _extended(client, tok, **params):
    r = await client.get("/accounting/extended-journal", headers=_h(tok), params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _doc_with_items(client, tok, doc_type, items, *, tax=0.0, shipping=0.0,
                          currency=None, rate=None, issue_date="2026-02-01"):
    """A finalized document whose lines are the ones handed in.

    items are (sku, quantity, unit_price) triples; the totals are computed from
    them so the posting and the lines agree unless a test deliberately adds
    shipping the lines do not account for.
    """
    line_items = [{"sku": sku, "name": sku, "quantity": qty, "unit_price": price,
                   "line_total": round(qty * price, 2)}
                  for sku, qty, price in items]
    subtotal = round(sum(li["line_total"] for li in line_items), 2)
    payload = {
        "doc_type": doc_type, "contact_id": "contact:1", "issue_date": issue_date,
        "line_items": line_items, "subtotal": subtotal, "tax": tax,
        "shipping": shipping, "total": round(subtotal + tax + shipping, 2),
    }
    if currency:
        payload["currency"] = currency
        payload["conversion_rate"] = rate
    r = await client.post("/docs", headers=_h(tok), json=payload)
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=_h(tok))).status_code == 200
    return doc_id


def _entry_for(data, doc_id):
    hits = [e for e in data["entries"]
            if (e.get("source_doc") or {}).get("doc_id") == doc_id]
    assert hits, f"no journal entry for {doc_id}"
    return hits[0]


@pytest.mark.asyncio
async def test_extended_journal_splits_a_sale_into_one_row_per_item(client):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice",
                                [("WIDGET", 2, 30.0), ("GIZMO", 1, 40.0)])

    entry = _entry_for(await _extended(client, tok), doc)
    assert entry["items_status"] == "expanded"
    sold = [l for l in entry["lines"] if l.get("item")]
    assert [(l["item"], l["quantity"], l["unit_price"], l["credit"]) for l in sold] == [
        ("WIDGET", 2, 30.0, "60.00"), ("GIZMO", 1, 40.0, "40.00")]
    # The revenue it split is gone, not duplicated: the entry still foots.
    assert sum(Decimal(l["debit"]) for l in entry["lines"]) == sum(Decimal(l["credit"]) for l in entry["lines"]) == 100


@pytest.mark.asyncio
async def test_extended_journal_names_the_item_on_each_line_of_a_purchase(client):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "bill",
                                [("BOLT", 10, 1.5), ("NUT", 20, 0.25)])

    entry = _entry_for(await _extended(client, tok), doc)
    assert entry["items_status"] == "expanded"
    bought = [l for l in entry["lines"] if l.get("item")]
    assert [(l["item"], l["quantity"], l["debit"]) for l in bought] == [
        ("BOLT", 10, "15.00"), ("NUT", 20, "5.00")]
    # A purchase already posts a line per item, so nothing was split.
    assert len(entry["lines"]) == len(_entry_for(await _journal(client, tok), doc)["lines"])


@pytest.mark.asyncio
async def test_extended_journal_leaves_a_manual_entry_untouched(client):
    tok = await _reg(client)
    je_id = (await _post_manual_je(client, tok, _bal(10.0))).json()["je_id"]

    entry = [e for e in (await _extended(client, tok))["entries"] if e["je_id"] == je_id][0]
    assert entry["items_status"] == "no_items"
    assert all("item" not in l for l in entry["lines"])


@pytest.mark.asyncio
async def test_extended_journal_withholds_item_detail_when_amounts_do_not_tie(client):
    tok = await _reg(client)
    # Shipping is charged on the document but is not one of its lines, so the
    # revenue posted is more than the lines account for.
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 60.0)], shipping=40.0)

    entry = _entry_for(await _extended(client, tok), doc)
    assert entry["items_status"] == "untied"
    assert all("item" not in l for l in entry["lines"])


@pytest.mark.asyncio
async def test_extended_journal_leaves_a_payment_alone(client):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 100.0)])
    r = await client.post(f"/docs/{doc}/payment", headers=_h(tok), json={
        "payment_date": "2026-02-10", "amount": 100.0, "method": "transfer",
        "bank_account": "1111"})
    assert r.status_code == 200, r.text

    data = await _extended(client, tok)
    pay = [e for e in data["entries"]
           if (e.get("source_doc") or {}).get("doc_id") == doc and e["ts"] == "2026-02-10"]
    assert pay and pay[0]["items_status"] == "no_items"
    assert all("item" not in l for l in pay[0]["lines"])


@pytest.mark.asyncio
async def test_extended_journal_leaves_a_fulfilment_cost_posting_as_no_items(client, session):
    """The fulfilment posting moves inventory to cost of sales at cost, as one
    figure with no item breakdown of its own, and its cost basis is not meant to
    equal the document's sale-price lines. It has no items to show, so it reads
    `no_items`, not `untied`: tie-checking a cost posting against sale-price lines
    would flag every fulfilled sale as an entry whose figures did not tie."""
    from celerp.services.auto_je import create_for_doc_fulfilled

    tok = await _reg(client)
    # Finalized, so the document is still in the books: this proves the entry reads
    # `no_items` on its own merits, not `no_document` because the doc had gone.
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 60.0)])
    company_id, user_id = _ids(tok)
    r = await client.post("/items", headers=_h(tok), json={
        "sku": "WIDGET-LOT", "name": "Widget", "quantity": 1, "sell_by": "piece", "cost_total": 42.0,
        "status": "available"})  # stock that can be fulfilled, not a draft
    assert r.status_code == 200, r.text
    await create_for_doc_fulfilled(session, company_id=company_id, user_id=user_id,
                                   doc_id=doc, lot_costs={r.json()["id"]: 42.0}, ts="2026-02-02")
    await session.commit()

    entry = next(e for e in (await _extended(client, tok))["entries"]
                 if e["je_id"] == f"je:auto:{doc}:fulfill")
    assert entry["items_status"] == "no_items"
    assert all("item" not in l for l in entry["lines"])


@pytest.mark.asyncio
async def test_extended_journal_survives_a_deleted_source_document(client, session):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 100.0)])
    from sqlalchemy import delete
    from celerp.models.projections import Projection
    await session.execute(delete(Projection).where(Projection.entity_id == doc))
    await session.commit()

    entry = _entry_for(await _extended(client, tok), doc)
    assert entry["items_status"] == "no_document"
    assert sum(Decimal(l["credit"]) for l in entry["lines"]) == 100


@pytest.mark.asyncio
async def test_extended_journal_foreign_rows_foot_to_the_posting(client):
    tok = await _reg(client)
    await _thb(client, tok)
    # Three thirds of a dollar: converting each and converting their sum differ,
    # which is exactly the case the expanded rows have to absorb.
    doc = await _doc_with_items(client, tok, "invoice",
                                [("A", 1, 33.33), ("B", 1, 33.33), ("C", 1, 33.34)],
                                currency="USD", rate=35.0)

    ext = _entry_for(await _extended(client, tok), doc)
    classical = _entry_for(await _journal(client, tok), doc)
    assert ext["items_status"] == "expanded"
    rows = [l for l in ext["lines"] if l.get("item")]
    assert [l["fx_credit"] for l in rows] == ["33.33", "33.33", "33.34"]
    posted = [l["credit"] for l in classical["lines"] if l["account"] == "4100"][0]
    assert sum(Decimal(l["credit"]) for l in rows) == Decimal(posted)


@pytest.mark.asyncio
async def test_extended_journal_agrees_with_the_classical_journal(client):
    tok = await _reg(client)
    await _doc_with_items(client, tok, "invoice", [("WIDGET", 2, 30.0), ("GIZMO", 1, 40.0)])
    await _doc_with_items(client, tok, "bill", [("BOLT", 10, 1.5)], issue_date="2026-02-03")
    await _post_manual_je(client, tok, _bal(12.0), ts="2026-02-05")

    classical = await _journal(client, tok)
    extended = await _extended(client, tok)
    assert [e["je_id"] for e in extended["entries"]] == [e["je_id"] for e in classical["entries"]]
    assert extended["total_debit"] == classical["total_debit"]
    assert extended["total_credit"] == classical["total_credit"]


@pytest.mark.asyncio
async def test_extended_journal_requires_view_financial_reports(client, session):
    admin = await _reg(client)
    operator = await _user_with_role(client, session, admin, "operator")
    assert (await client.get("/accounting/extended-journal",
                             headers=_h(operator))).status_code == 403


# ---------------------------------------------------------------------------
# Journal filters
# ---------------------------------------------------------------------------

async def _two_entries(client, tok) -> tuple[str, str]:
    """A receivable sale and an unrelated bank payment, in that order."""
    sale = (await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 40.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 40.0},
    ], ts="2026-01-10", memo="Quarterly retainer")).json()["je_id"]
    bank = (await _post_manual_je(client, tok, [
        {"account": "2110", "debit": 25.0, "credit": 0},
        {"account": "1111", "debit": 0, "credit": 25.0},
    ], ts="2026-01-11", memo="Supplier settled")).json()["je_id"]
    return sale, bank


@pytest.mark.asyncio
async def test_journal_search_by_account_returns_whole_entries(client):
    """An entry is shown whole or not at all: half an entry does not balance."""
    tok = await _reg(client)
    sale, bank = await _two_entries(client, tok)

    data = await _journal(client, tok, q="4100")
    assert [e["je_id"] for e in data["entries"]] == [sale]
    assert bank not in [e["je_id"] for e in data["entries"]]
    assert sorted(l["account"] for l in data["entries"][0]["lines"]) == ["1120", "4100"]
    assert data["filtered"] is True


@pytest.mark.asyncio
async def test_journal_search_totals_are_the_filtered_totals(client):
    """The totals foot to what was shown, so a filtered page cross-foots."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    await _two_entries(client, tok)

    data = await _journal(client, tok, q="4100")
    assert Decimal(data["total_debit"]) == Decimal("40.0")
    assert Decimal(data["total_credit"]) == Decimal("40.0")
    whole = await _journal(client, tok)
    assert Decimal(whole["total_debit"]) - Decimal(start["total_debit"]) == Decimal("65.0")
    assert whole["filtered"] is False


@pytest.mark.asyncio
async def test_journal_search_reaches_memo_account_and_document(client):
    """One term reaches every place a reader would look for an entry: the memo,
    an account code, an account name, and the source document."""
    tok = await _reg(client)
    sale, bank = await _two_entries(client, tok)
    doc_id = await _doc_with_items(client, tok, "invoice", [("Widget", 1, 30.0)],
                                   issue_date="2026-01-12")
    ref = _entry_for(await _journal(client, tok), doc_id)["source_doc"]["doc_ref"]

    by_memo = await _journal(client, tok, q="RETAINER")
    assert [e["je_id"] for e in by_memo["entries"]] == [sale]

    by_account_name = await _journal(client, tok, q="accounts payable")
    assert [e["je_id"] for e in by_account_name["entries"]] == [bank]

    by_account_code = await _journal(client, tok, q="2110")
    assert [e["je_id"] for e in by_account_code["entries"]] == [bank]

    by_doc = await _journal(client, tok, q=ref.lower())
    assert [(e.get("source_doc") or {}).get("doc_id") for e in by_doc["entries"]] == [doc_id]


@pytest.mark.asyncio
async def test_journal_search_by_amount_matches_either_side(client):
    """A reader chasing a figure does not know which side it was posted on."""
    tok = await _reg(client)
    sale, bank = await _two_entries(client, tok)

    assert [e["je_id"] for e in (await _journal(client, tok, q="40"))["entries"]] == [sale]
    assert [e["je_id"] for e in (await _journal(client, tok, q="25.00"))["entries"]] == [bank]
    none = await _journal(client, tok, q="99")
    assert none["entries"] == []
    assert Decimal(none["total_debit"]) == Decimal("0")
    assert none["filtered"] is True


@pytest.mark.asyncio
async def test_journal_search_commas_are_or(client):
    """A comma widens the search: each term is tried on its own, the way the
    inventory box reads a run of scanned codes."""
    tok = await _reg(client)
    sale, bank = await _two_entries(client, tok)

    both = await _journal(client, tok, q="4100, 2110")
    assert [e["je_id"] for e in both["entries"]] == [sale, bank]
    # A text term and a figure term in the same box, still an OR.
    mixed = await _journal(client, tok, q="settled, 40")
    assert [e["je_id"] for e in mixed["entries"]] == [sale, bank]
    # One term alone still narrows to what it matches.
    assert [e["je_id"] for e in (await _journal(client, tok, q="4100"))["entries"]] == [sale]


@pytest.mark.asyncio
async def test_blank_search_is_no_filter(client):
    """Clearing the box submits it empty, which is not an invalid value, and a
    stray comma leaves no term rather than matching everything."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    await _two_entries(client, tok)

    for blank in ("", "  ", ",", " , "):
        data = await _journal(client, tok, q=blank)
        assert len(data["entries"]) == len(start["entries"]) + 2, blank
        assert data["filtered"] is False, blank


@pytest.mark.asyncio
async def test_journal_search_unmatched_term_is_empty_not_refused(client):
    """A term that matches nothing answers with an empty, clearly filtered book,
    not a refusal: any string is a valid thing to type into a search box."""
    tok = await _reg(client)
    await _two_entries(client, tok)

    for term in ("9999", "abc", "-5"):
        data = await _journal(client, tok, q=term)
        assert data["entries"] == [], term
        assert data["filtered"] is True, term


@pytest.mark.asyncio
async def test_journal_search_cap_is_422(client):
    """The search is capped, and the refusal says what the cap is."""
    tok = await _reg(client)
    r = await client.get("/accounting/journal", headers=_h(tok), params={"q": "x" * 201})
    assert r.status_code == 422, r.text
    assert "200" in refusal_text(r.json()["detail"])
    assert (await client.get("/accounting/journal", headers=_h(tok),
                             params={"q": "x" * 200})).status_code == 200


@pytest.mark.asyncio
async def test_extended_journal_applies_the_same_search(client):
    """The twin narrows identically, or the two books disagree under a search."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    sale, _bank = await _two_entries(client, tok)

    data = await _extended(client, tok, q="4100")
    assert [e["je_id"] for e in data["entries"]] == [sale]
    assert data["filtered"] is True
    classical = await _journal(client, tok, q="4100")
    assert [e["je_id"] for e in data["entries"]] == [e["je_id"] for e in classical["entries"]]
    assert data["total_debit"] == classical["total_debit"]
    assert data["total_credit"] == classical["total_credit"]

    blank = await _extended(client, tok, q="")
    assert len(blank["entries"]) == len(start["entries"]) + 2
    assert blank["filtered"] is False


@pytest.mark.asyncio
async def test_journal_search_keeps_voids_out_of_the_totals(client):
    """A search changes which entries are shown, not how a void is counted."""
    tok = await _reg(client)
    sale, _bank = await _two_entries(client, tok)
    assert (await client.post(f"/accounting/journal-entries/{sale}/void",
                              headers=_h(tok),
                              json={"reason": "Duplicated"})).status_code == 200

    data = await _journal(client, tok, q="4100")
    assert [e["je_id"] for e in data["entries"]] == [sale]
    assert data["entries"][0]["status"] == "void"
    assert Decimal(data["total_debit"]) == Decimal("0")
    assert Decimal(data["total_credit"]) == Decimal("0")


# ---------------------------------------------------------------------------
# General ledger
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_general_ledger_opening_period_closing(client):
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0), ts="2026-01-10")
    await _post_manual_je(client, tok, _bal(40.0), ts="2026-02-10")

    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_from": "2026-02-01", "date_to": "2026-02-28"})).json()
    rows = {r["code"]: r for r in gl["rows"]}
    cash = rows["1111"]
    assert Decimal(cash["opening"]) == Decimal("100.0")
    assert Decimal(cash["debit"]) == Decimal("40.0")
    assert Decimal(cash["closing"]) == Decimal("140.0")
    # Credit-normal account shows positive balances for credit surpluses
    sales = rows["4100"]
    assert Decimal(sales["opening"]) == Decimal("100.0")
    assert Decimal(sales["closing"]) == Decimal("140.0")
    assert gl["balanced"] is True
    # Rows come sorted by account code
    codes = [r["code"] for r in gl["rows"]]
    assert codes == sorted(codes)


@pytest.mark.asyncio
async def test_gl_totals_carry_no_opening_or_closing(client):
    """The total row sums debits and credits only: signed opening and closing
    balances of mixed account types add up to nothing a reader can use."""
    tok = await _reg(client)
    # A period before the company's first posting: nothing to total.
    empty = (await client.get("/accounting/general-ledger", headers=_h(tok),
                              params={"date_from": "2000-01-01", "date_to": "2000-01-31"})).json()
    assert set(empty["totals"]) == {"debit", "credit"}
    assert empty["totals"] == {"debit": "0.00", "credit": "0.00"}
    assert empty["balanced"] is True

    await _post_manual_je(client, tok, _bal(100.0), ts="2026-01-10")
    await _post_manual_je(client, tok, _bal(40.0), ts="2026-02-10")
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_from": "2026-02-01", "date_to": "2026-02-28"})).json()
    assert set(gl["totals"]) == {"debit", "credit"}
    assert Decimal(gl["totals"]["debit"]) == Decimal("40.0")
    assert Decimal(gl["totals"]["credit"]) == Decimal("40.0")
    assert gl["balanced"] is True


@pytest.mark.asyncio
async def test_gl_balanced_uses_raw_balances_not_signed_totals(client, monkeypatch):
    """Balanced is the raw debit-positive closing sum near zero. A balanced
    ledger's signed closing balances do not net to zero (cash and sales both
    read positive), so a rule on signed totals would call it unbalanced."""
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0), ts="2026-01-10")
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok))).json()
    rows = {r["code"]: r for r in gl["rows"]}
    assert Decimal(rows["1111"]["closing"]) + Decimal(rows["4100"]["closing"]) == Decimal("200.0")
    assert gl["balanced"] is True

    from celerp_accounting import routes as acct_routes
    real = acct_routes.journal_rows

    async def _with_a_lone_debit(session, company_id):
        rows = list(await real(session, company_id))
        rows.append(("je:lone", {"entries": [{"account": "1111", "debit": 5.0, "credit": 0}]},
                     "2026-01-11"))
        return rows

    monkeypatch.setattr(acct_routes, "journal_rows", _with_a_lone_debit)
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok))).json()
    assert gl["balanced"] is False


@pytest.mark.asyncio
async def test_general_ledger_agrees_with_trial_balance(client):
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(75.0), ts="2026-01-10")
    await _post_manual_je(client, tok, [
        {"account": "6100", "debit": 20.0, "credit": 0},
        {"account": "1111", "debit": 0, "credit": 20.0},
    ], ts="2026-01-20")

    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()
    tb_net = {l["code"]: l["net"] for l in tb["lines"]}
    for row in gl["rows"]:
        signed = Decimal(row["closing"])
        if row["account_type"] not in ("asset", "expense", "cogs"):
            signed = -signed
        assert signed == Decimal(tb_net.get(row["code"], 0.0)), row["code"]


# ---------------------------------------------------------------------------
# Statement of account
# ---------------------------------------------------------------------------

async def _contact(client, tok, name="Cust", ctype="customer") -> str:
    r = await client.post("/crm/contacts", headers=_h(tok),
                          json={"name": name, "contact_type": ctype})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_soa_running_balance(client):
    tok = await _reg(client)
    contact = await _contact(client, tok)

    inv = await _invoice(client, tok, total=100.0, contact_id=contact, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-01-20", "amount": 40.0, "method": "transfer", "bank_account": "1111"})
    assert r.status_code == 200, r.text

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert soa["contact"]["id"] == contact
    assert Decimal(soa["opening_balance"]) == 0
    dates = [r["date"] for r in soa["rows"]]
    assert dates == sorted(dates)
    assert Decimal(soa["rows"][-1]["balance"]) == Decimal("60.0")
    assert Decimal(soa["closing_balance"]) == Decimal("60.0")


@pytest.mark.asyncio
async def test_soa_opening_collapse_and_exclusions(client):
    tok = await _reg(client)
    contact = await _contact(client, tok)

    early = await _invoice(client, tok, total=100.0, contact_id=contact, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{early}/finalize", headers=_h(tok))).status_code == 200
    late = await _invoice(client, tok, total=30.0, contact_id=contact, issue_date="2026-02-10")
    assert (await client.post(f"/docs/{late}/finalize", headers=_h(tok))).status_code == 200
    # A draft never shows on a statement
    await _invoice(client, tok, total=999.0, contact_id=contact, issue_date="2026-02-15")

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok),
                            params={"date_from": "2026-02-01", "date_to": "2026-02-28"})).json()
    assert Decimal(soa["opening_balance"]) == Decimal("100.0")
    assert len(soa["rows"]) == 1
    assert Decimal(soa["closing_balance"]) == Decimal("130.0")

    # Voided payment drops off the statement
    r = await client.post(f"/docs/{late}/payment", headers=_h(tok), json={
        "payment_date": "2026-02-20", "amount": 30.0, "method": "transfer", "bank_account": "1111"})
    assert r.status_code == 200
    before = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert Decimal(before["closing_balance"]) == Decimal("100.0")
    r = await client.post(f"/docs/{late}/void-payment", headers=_h(tok), json={
        "payment_index": 0, "void_reason": "test"})
    assert r.status_code == 200, r.text
    after = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert Decimal(after["closing_balance"]) == Decimal("130.0")


@pytest.mark.asyncio
async def test_soa_unknown_and_empty_contact(client):
    tok = await _reg(client)
    assert (await client.get("/accounting/soa/contact:missing", headers=_h(tok))).status_code == 404

    quiet = await _contact(client, tok, name="Quiet")
    soa = (await client.get(f"/accounting/soa/{quiet}", headers=_h(tok))).json()
    assert soa["rows"] == []
    assert Decimal(soa["opening_balance"]) == Decimal("0")
    assert Decimal(soa["closing_balance"]) == Decimal("0")


@pytest.mark.asyncio
async def test_soa_merged_contact_redirect_signal(client):
    tok = await _reg(client)
    loser = await _contact(client, tok, name="Old Name")
    winner = await _contact(client, tok, name="New Name")
    r = await client.post("/crm/contacts/merge", headers=_h(tok),
                          json={"target_contact_id": winner, "source_contact_ids": [loser]})
    assert r.status_code == 200, r.text

    soa = await client.get(f"/accounting/soa/{loser}", headers=_h(tok))
    assert soa.status_code == 200
    assert soa.json()["merged_into"] == winner


@pytest.mark.asyncio
async def test_soa_agrees_with_ar_aging(client):
    tok = await _reg(client)
    contact = await _contact(client, tok)
    inv = await _invoice(client, tok, total=200.0, contact_id=contact, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-01-20", "amount": 50.0, "method": "transfer", "bank_account": "1111"})

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    aging = (await client.get("/reports/ar-aging", headers=_h(tok))).json()
    mine = [c for c in aging["lines"] if c["customer_id"] == contact]
    assert mine, f"contact missing from aging: {aging}"
    aging_total = mine[0]["total"]
    assert Decimal(soa["closing_balance"]) == Decimal(aging_total)


@pytest.mark.asyncio
async def test_soa_agrees_with_ar_aging_with_open_credit_note(client):
    """An issued credit note the customer has not used yet lowers what they owe on the
    aging report exactly as it does on their statement."""
    tok = await _reg(client)
    contact = await _contact(client, tok)
    inv = await _invoice(client, tok, total=200.0, contact_id=contact, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "credit_note", "contact_id": contact, "issue_date": "2026-01-10",
        "line_items": [{"name": "Goodwill", "quantity": 1, "unit_price": 50.0, "line_total": 50.0}],
        "subtotal": 50.0, "tax": 0.0, "total": 50.0})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    assert (await client.post(f"/docs/{cn}/finalize", headers=_h(tok))).status_code == 200

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    aging = (await client.get("/reports/ar-aging", headers=_h(tok))).json()
    (mine,) = [c for c in aging["lines"] if c["customer_id"] == contact]
    assert Decimal(soa["closing_balance"]) == Decimal("150.0")
    assert Decimal(mine["total"]) == Decimal(soa["closing_balance"])


@pytest.mark.asyncio
async def test_soa_dual_role_contact_nets(client):
    """A contact that is both customer and supplier: their bill offsets the
    invoice in the running balance instead of stacking in one direction."""
    tok = await _reg(client)
    contact = await _contact(client, tok, name="Both Ways", ctype="both")

    inv = await _invoice(client, tok, total=100.0, contact_id=contact, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "bill", "contact_id": contact, "issue_date": "2026-01-10",
        "line_items": [{"name": "Supplies", "quantity": 1, "unit_price": 40.0, "line_total": 40.0}],
        "subtotal": 40.0, "tax": 0.0, "total": 40.0,
    })
    assert r.status_code == 200, r.text
    bill = r.json()["id"]
    assert (await client.post(f"/docs/{bill}/finalize", headers=_h(tok))).status_code == 200

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert Decimal(soa["closing_balance"]) == Decimal("60.0")
    kinds = {row["kind"]: row for row in soa["rows"]}
    assert Decimal(kinds["invoice"]["debit"]) > Decimal("0") and Decimal(kinds["invoice"]["credit"]) == Decimal("0")
    assert Decimal(kinds["bill"]["credit"]) > Decimal("0") and Decimal(kinds["bill"]["debit"]) == Decimal("0")


@pytest.mark.asyncio
async def test_manual_je_rejects_non_finite_amounts(client):
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": "nan", "credit": 0},
        {"account": "4100", "debit": 0, "credit": "nan"},
    ])
    assert r.status_code == 422
    errors = r.json()["detail"]
    assert {e["loc"][-1] for e in errors} == {"debit", "credit"}
    assert all("valid number" in e["msg"] for e in errors)
    assert (await _journal(client, tok))["entries"] == start["entries"]


@pytest.mark.asyncio
async def test_journal_fx_survives_payment_deletion(client):
    """Deleting a payment tombstones it in place; a surviving payment JE
    keeps resolving its own exchange rate, never another payment's."""
    tok = await _reg(client)
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})
    inv = await _invoice(client, tok, total=100.0, currency="USD", rate=35.0)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    for date_amt_rate in (("2026-02-05", 30.0, 34.0), ("2026-02-10", 40.0, 36.5)):
        d, amt, rate = date_amt_rate
        r = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
            "payment_date": d, "amount": amt, "method": "transfer",
            "bank_account": "1111", "currency": "USD", "conversion_rate": rate})
        assert r.status_code == 200, r.text

    r = await client.delete(f"/docs/{inv}/payments/0", headers=_h(tok))
    assert r.status_code == 200, r.text

    data = await _journal(client, tok)
    surviving = [e for e in data["entries"]
                 if e.get("source_doc") and e["source_doc"]["doc_id"] == inv
                 and e["ts"] == "2026-02-10" and e["status"] == "posted"]
    assert surviving
    # Deletion tombstones in place, so the surviving JE's stored index still
    # points at its own payment and resolves its own rate. It must never show
    # the deleted payment's 34.0.
    fx = surviving[0].get("fx") or {}
    assert fx.get("rate") == 36.5


@pytest.mark.asyncio
async def test_journal_fx_keeps_own_rate_when_earlier_payment_survives(client):
    """Deleting the LAST payment leaves earlier indices intact: the surviving
    payment JE still resolves its own payment-specific rate."""
    tok = await _reg(client)
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})
    inv = await _invoice(client, tok, total=100.0, currency="USD", rate=35.0)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    for d, amt, rate in (("2026-02-05", 30.0, 34.0), ("2026-02-10", 40.0, 36.5)):
        r = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
            "payment_date": d, "amount": amt, "method": "transfer",
            "bank_account": "1111", "currency": "USD", "conversion_rate": rate})
        assert r.status_code == 200, r.text

    r = await client.delete(f"/docs/{inv}/payments/1", headers=_h(tok))
    assert r.status_code == 200, r.text

    data = await _journal(client, tok)
    surviving = [e for e in data["entries"]
                 if e.get("source_doc") and e["source_doc"]["doc_id"] == inv
                 and e["ts"] == "2026-02-05" and e["status"] == "posted"]
    assert surviving
    assert (surviving[0].get("fx") or {}).get("rate") == 34.0


@pytest.mark.asyncio
async def test_trial_balance_requires_manager(client, session):
    admin = await _reg(client)
    operator = await _user_with_role(client, session, admin, "operator")
    assert (await client.get("/accounting/trial-balance", headers=_h(operator))).status_code == 403
    assert (await client.get("/accounting/trial-balance", headers=_h(admin))).status_code == 200


# Every field a manual entry request carries, and how a retry under the same token changes
# it. The token is bound to the whole request, so each change is a different request and is
# refused; the census test below keeps this list and the request model in step.
_CHANGED_REQUEST = {
    "ts": lambda req, ids: {**req, "ts": "2026-01-16"},
    "memo": lambda req, ids: {**req, "memo": "Other adjustment"},
    "entries": lambda req, ids: {**req, "entries": req["entries"] + [
        {"account": "1111", "debit": 1.0, "credit": 0}, {"account": "4100", "debit": 0, "credit": 1.0}]},
    "entries.account": lambda req, ids: {**req, "entries": [
        req["entries"][0], {**req["entries"][1], "account": "4200"}]},
    "entries.debit": lambda req, ids: {**req, "entries": _bal(26.0)},
    "entries.credit": lambda req, ids: {**req, "entries": [
        {**req["entries"][0], "debit": 0, "credit": 25.0}, {**req["entries"][1], "debit": 25.0, "credit": 0}]},
    "entries.contact": lambda req, ids: {**req, "entries": [
        req["entries"][0], {**req["entries"][1], "contact": ids["contact"]}]},
    "entries.currency": lambda req, ids: {**req, "entries": [_fx(line, "EUR", 1.0) for line in req["entries"]]},
    "entries.rate": lambda req, ids: {**req, "entries": [{**line, "rate": 35.0} for line in req["entries"]]},
    "entries.fund_id": lambda req, ids: {**req, "entries": [
        {**line, "fund_id": ids["fund"]} for line in req["entries"]]},
}
_FX_REQUEST = {"ts": "2026-01-15", "memo": "Adjustment",
               "entries": [_fx(line, "EUR", 34.0) for line in _bal(25.0)]}
# Request fields a retry may change: the token itself.
_NOT_COMPARED = {"idempotency_token"}


def _request_fields() -> set[str]:
    from celerp_accounting.routes import ManualJECreate, ManualJELine
    line = {f"entries.{name}" for name in ManualJELine.model_fields}
    return set(ManualJECreate.model_fields) | line


def test_every_manual_entry_request_field_is_bound_to_its_token():
    assert _request_fields() - _NOT_COMPARED == set(_CHANGED_REQUEST)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(_CHANGED_REQUEST))
async def test_manual_je_token_reuse_with_any_other_request_is_refused(client, field):
    """A retry under a used token posts nothing when ANY part of the request differs (a
    line's party, fund, currency or rate as much as its amounts), and the same request
    again answers with the entry it first posted."""
    tok = await _reg(client)
    await client.put("/accounting/funds/setting", headers=_h(tok), json={"enabled": True})
    r = await client.post("/accounting/funds", headers=_h(tok), json={
        "request_key": uuid.uuid4().hex, "name": "Library gift", "restricted": False})
    assert r.status_code == 200, r.text
    ids = {"contact": await _contact(client, tok), "fund": r.json()["id"]}
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    request = _FX_REQUEST if field == "entries.rate" else {
        "ts": "2026-01-15", "memo": "Adjustment", "entries": _bal(25.0)}
    shared = uuid.uuid4().hex
    first = await client.post("/accounting/journal-entries", headers=_h(tok),
                              json={**request, "idempotency_token": shared})
    assert first.status_code == 200, first.text
    changed = _CHANGED_REQUEST[field](request, ids)
    assert changed != request
    alone = await client.post("/accounting/journal-entries", headers=_h(tok),
                              json={**changed, "idempotency_token": uuid.uuid4().hex})
    assert alone.status_code == 200, alone.text  # the changed request is a valid entry
    await client.post(f"/accounting/journal-entries/{alone.json()['je_id']}/void", headers=_h(tok), json={})

    again = await client.post("/accounting/journal-entries", headers=_h(tok),
                              json={**changed, "idempotency_token": shared})
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["message_key"] == "request.key_reused"
    retry = await client.post("/accounting/journal-entries", headers=_h(tok),
                              json={**request, "idempotency_token": shared})
    assert retry.status_code == 200, retry.text
    assert retry.json()["je_id"] == first.json()["je_id"]
    posted = [e for e in (await _journal(client, tok))["entries"]
              if e not in start["entries"] and e["status"] == "posted"]
    assert [e["je_id"] for e in posted] == [first.json()["je_id"]]


@pytest.mark.asyncio
async def test_revert_to_draft_blocked_in_locked_period(client):
    """Reverting an invoice voids its finalize entry, so a lock on that
    period must block the revert instead of letting the books change."""
    tok = await _reg(client)
    inv = await _invoice(client, tok, total=100.0, issue_date="2026-01-10")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2026-01-31"})

    r = await client.post(f"/docs/{inv}/revert-to-draft", headers=_h(tok), json={})
    assert r.status_code == 422, r.text
    assert "locked" in refusal_text(r.json()["detail"]).lower()
    # The finalize entry still stands
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2026-01-31"})).json()
    ar = [l for l in tb["lines"] if l["code"] == "1120"]
    assert ar and Decimal(ar[0]["total_debit"]) == Decimal("100.0")

    # Unlock and the revert goes through
    await client.post("/accounting/period-lock", headers=_h(tok), json={"lock_date": None})
    r = await client.post(f"/docs/{inv}/revert-to-draft", headers=_h(tok), json={})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_delete_payment_blocked_in_locked_period(client):
    tok = await _reg(client)
    inv = await _invoice(client, tok, total=100.0, issue_date="2026-01-10")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-01-15", "amount": 100.0, "method": "transfer", "bank_account": "1111"})
    assert r.status_code == 200
    await client.post("/accounting/period-lock", headers=_h(tok),
                      json={"lock_date": "2026-01-31"})

    r = await client.delete(f"/docs/{inv}/payments/0", headers=_h(tok))
    assert r.status_code == 422, r.text
    assert "locked" in refusal_text(r.json()["detail"]).lower()


@pytest.mark.asyncio
async def test_batch_import_tolerates_null_amounts(client):
    """External serializers emit explicit nulls for optional numerics; the
    shape-permissive import contract must keep accepting them."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    r = await client.post("/accounting/import/batch", headers=_h(tok), json={"records": [{
        "entity_id": f"je:{uuid.uuid4()}",
        "event_type": "acc.journal_entry.created",
        "data": {"status": "posted", "ts": "2026-01-15", "entries": [
            {"account": "1111", "debit": 10.0, "credit": None},
            {"account": "4100", "debit": None, "credit": 10.0, "fx_rate": None, "fund_id": None},
        ]},
        "source": "test",
        "idempotency_key": str(uuid.uuid4()),
    }]})
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["created"]) == Decimal("1")
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok))).json()
    bank = [l for l in tb["lines"] if l["code"] == "1111"]
    assert bank and Decimal(bank[0]["total_debit"]) == Decimal("10.0")

    # The journal renders the same entry, its null amounts read as zero.
    entries = [e for e in (await _journal(client, tok))["entries"] if e not in start["entries"]]
    assert len(entries) == 1
    assert [l["account"] for l in entries[0]["lines"]] == ["1111", "4100"]


@pytest.mark.asyncio
async def test_ledger_buckets_by_literal_code_only(client):
    """An entry posted to an account that later gained an account under it (so it is now
    a parent) shows on the parent's own ledger and nowhere else, matching how TB/GL/journal
    bucket it."""
    tok = await _reg(client)
    r = await client.post("/accounting/import/batch", headers=_h(tok), json={"records": [{
        "entity_id": f"je:{uuid.uuid4()}",
        "event_type": "acc.journal_entry.created",
        "data": {"status": "posted", "ts": "2026-01-10", "entries": [
            {"account": "1140", "debit": 70.0, "credit": 0},
            {"account": "3200", "debit": 0, "credit": 70.0},
        ]},
        "source": "test", "idempotency_key": str(uuid.uuid4()),
    }]})
    assert r.status_code == 200 and Decimal(r.json()["created"]) == Decimal("1"), r.text
    r = await client.post("/accounting/accounts", headers=_h(tok), json={
        "code": "1140-C", "name": "Child", "account_type": "asset", "parent_code": "1140"})
    assert r.status_code == 200, r.text

    parent = (await client.get("/accounting/ledger/1140", headers=_h(tok))).json()
    assert any(Decimal(l["debit"]) == Decimal("70.0") for l in parent["lines"])
    child = (await client.get("/accounting/ledger/1140-C", headers=_h(tok))).json()
    assert not any(Decimal(l["debit"]) == Decimal("70.0") for l in child["lines"])

    gl = (await client.get("/accounting/general-ledger", headers=_h(tok))).json()
    rows = {r["code"]: r for r in gl["rows"]}
    assert Decimal(rows["1140"]["closing"]) == Decimal("70.0")
    assert "1140-C" not in rows or Decimal(rows["1140-C"]["closing"]) == 0


@pytest.mark.asyncio
async def test_general_ledger_include_lines(client):
    """include_lines returns per-account detail bucketed by the same scan as
    the summary, with running math that ties opening to closing."""
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0), ts="2026-01-10", memo="early")
    await _post_manual_je(client, tok, _bal(40.0), ts="2026-02-10", memo="late")

    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_from": "2026-02-01", "date_to": "2026-02-28",
                                   "include_lines": "true"})).json()
    rows = {r["code"]: r for r in gl["rows"]}
    bank = rows["1111"]
    assert Decimal(bank["opening"]) == Decimal("100.0")
    assert len(bank["lines"]) == 1
    assert bank["lines"][0]["memo"] == "late"
    assert Decimal(bank["opening"]) + Decimal(bank["lines"][0]["debit"]) - Decimal(bank["lines"][0]["credit"]) == Decimal(bank["closing"])


@pytest.mark.asyncio
async def test_general_ledger_rows_carry_debit_normal(client):
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(50.0), ts="2026-01-10")
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok))).json()
    rows = {r["code"]: r for r in gl["rows"]}
    assert rows["1111"]["debit_normal"] is True
    assert rows["4100"]["debit_normal"] is False


# ---------------------------------------------------------------------------
# Party subledgers: contact filtering on the ledger and the general ledger
# ---------------------------------------------------------------------------

async def _finalized_invoice(client, tok, contact, total, issue_date):
    """An invoice that has reached the books, so its JE carries the party."""
    doc = await _invoice(client, tok, total=total, contact_id=contact, issue_date=issue_date)
    r = await client.post(f"/docs/{doc}/finalize", headers=_h(tok))
    assert r.status_code == 200, r.text
    return doc


async def _ledger(client, tok, code, **params):
    r = await client.get(f"/accounting/ledger/{code}", headers=_h(tok), params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _gl_rows(client, tok, **params):
    r = await client.get("/accounting/general-ledger", headers=_h(tok), params=params)
    assert r.status_code == 200, r.text
    data = r.json()
    return data, {row["code"]: row for row in data["rows"]}


@pytest.mark.asyncio
async def test_ledger_rejects_a_contact_filter_that_matches_no_contact(client):
    """A mistyped contact must not read as "this customer owes nothing".

    The contact filter is what turns a control account into a subledger, so an
    id that matches nothing has to be refused rather than answered with an
    empty statement the reader cannot tell from a settled account.
    """
    tok = await _reg(client)
    r = await client.get("/accounting/ledger/1120", headers=_h(tok),
                         params={"contact_id": "contact:not-a-real-id"})
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("acct.err_contact_pick", "en")


@pytest.mark.asyncio
async def test_ledger_reports_lines_with_no_party_under_the_empty_contact(client):
    """Every line on the control account belongs to exactly one bucket: a
    contact, or the unattributed one. The buckets must sum to the account."""
    tok = await _reg(client)
    contact = await _contact(client, tok, name="Alpha")
    await _finalized_invoice(client, tok, contact, 100.0, "2026-01-05")
    await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 25.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 25.0},
    ], ts="2026-01-07")

    everything = await _ledger(client, tok, "1120")
    party = await _ledger(client, tok, "1120", contact_id=contact)
    unattributed = await _ledger(client, tok, "1120", contact_id="")

    assert Decimal(party["closing_balance"]) == Decimal("100.0")
    assert Decimal(unattributed["closing_balance"]) == Decimal("25.0")
    assert Decimal(party["closing_balance"]) + Decimal(unattributed["closing_balance"]) == Decimal(everything["closing_balance"])


@pytest.mark.asyncio
async def test_general_ledger_filters_by_contact(client):
    """The same filter as the account ledger, on the report it drills down from,
    and the two agree account by account."""
    tok = await _reg(client)
    alpha = await _contact(client, tok, name="Alpha")
    beta = await _contact(client, tok, name="Beta")
    await _finalized_invoice(client, tok, alpha, 100.0, "2026-01-05")
    await _finalized_invoice(client, tok, beta, 250.0, "2026-01-06")

    data, rows = await _gl_rows(client, tok, contact_id=alpha)
    assert data["contact_id"] == alpha
    assert Decimal(rows["1120"]["closing"]) == Decimal("100.0")
    assert Decimal(rows["4100"]["closing"]) == Decimal("100.0")

    led = await _ledger(client, tok, "1120", contact_id=alpha)
    assert Decimal(led["closing_balance"]) == Decimal(rows["1120"]["closing"])


@pytest.mark.asyncio
async def test_general_ledger_contact_filter_surfaces_unattributed_lines(client):
    """A filtered general ledger never quietly loses a line: the per-contact
    views plus the unattributed view add back up to the unfiltered report."""
    tok = await _reg(client)
    alpha = await _contact(client, tok, name="Alpha")
    beta = await _contact(client, tok, name="Beta")
    await _finalized_invoice(client, tok, alpha, 100.0, "2026-01-05")
    await _finalized_invoice(client, tok, beta, 250.0, "2026-01-06")
    await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 25.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 25.0},
    ], ts="2026-01-07")

    _, everything = await _gl_rows(client, tok)
    _, for_alpha = await _gl_rows(client, tok, contact_id=alpha)
    _, for_beta = await _gl_rows(client, tok, contact_id=beta)
    _, unattributed = await _gl_rows(client, tok, contact_id="")

    assert Decimal(unattributed["1120"]["closing"]) == Decimal("25.0")
    parts = sum(Decimal(part["1120"]["closing"]) for part in (for_alpha, for_beta, unattributed))
    assert parts == Decimal(everything["1120"]["closing"])


@pytest.mark.asyncio
async def test_general_ledger_rejects_a_contact_filter_that_matches_no_contact(client):
    tok = await _reg(client)
    r = await client.get("/accounting/general-ledger", headers=_h(tok),
                         params={"contact_id": "contact:not-a-real-id"})
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("acct.err_contact_pick", "en")


# ---------------------------------------------------------------------------
# Account codes with no chart entry
# ---------------------------------------------------------------------------

async def _remove_account(client, session, tok, code) -> None:
    """Leave ``code`` posted but with no chart entry, as books written before every
    journal line was checked against the chart can be. Writers now refuse a code
    the chart does not hold, so a test posts to a real account and then removes it."""
    from sqlalchemy import delete

    from celerp_accounting.models import Account

    r = await client.get("/companies/me", headers=_h(tok))
    assert r.status_code == 200, r.text
    await session.execute(delete(Account).where(
        Account.company_id == uuid.UUID(r.json()["id"]), Account.code == code))
    await session.commit()


async def _import_je(client, tok, entries, ts="2026-01-10", fx=None):
    """Post straight to the projection.

    `fx` writes the entry-level shape used before currency moved to the line,
    which is the only way to produce one now that the writer is gone.
    """
    data = {"status": "posted", "ts": ts, "entries": entries}
    if fx is not None:
        data["fx"] = fx
    r = await client.post("/accounting/import/batch", headers=_h(tok), json={"records": [{
        "entity_id": f"je:{uuid.uuid4()}",
        "event_type": "acc.journal_entry.created",
        "data": data,
        "source": "test", "idempotency_key": str(uuid.uuid4()),
    }]})
    assert r.status_code == 200 and Decimal(r.json()["created"]) == Decimal("1"), r.text


@pytest.mark.asyncio
async def test_ledger_opens_a_posted_code_that_has_no_account_row(client, session):
    """The general ledger lists such a code, so its drilldown must open. The
    type is reported as unknown rather than guessed."""
    tok = await _reg(client)
    r = await client.post("/accounting/accounts", headers=_h(tok), json={
        "code": "9999", "name": "Removed", "account_type": "expense"})
    assert r.status_code == 200, r.text
    await _import_je(client, tok, [
        {"account": "9999", "debit": 70.0, "credit": 0},
        {"account": "3200", "debit": 0, "credit": 70.0},
    ])
    await _remove_account(client, session, tok, "9999")

    led = await _ledger(client, tok, "9999")
    assert led["account_type"] == "unknown"
    assert Decimal(led["closing_balance"]) == Decimal("70.0")


@pytest.mark.asyncio
async def test_ledger_and_general_ledger_agree_on_the_normal_side(client, session):
    """One debit-normal rule for both endpoints: a drilldown can never
    contradict the sign of the report row it was opened from.

    Both accounts here sit outside the five everyday types: "other" is a type
    the chart importer accepts, and 9999 has no chart entry at all.
    """
    tok = await _reg(client)
    r = await client.post("/accounting/accounts", headers=_h(tok), json={
        "code": "9100", "name": "Suspense", "account_type": "other"})
    assert r.status_code == 200, r.text
    r = await client.post("/accounting/accounts", headers=_h(tok), json={
        "code": "9999", "name": "Removed", "account_type": "expense"})
    assert r.status_code == 200, r.text
    await _import_je(client, tok, [
        {"account": "9100", "debit": 0, "credit": 40.0},
        {"account": "9999", "debit": 40.0, "credit": 0},
    ])
    await _remove_account(client, session, tok, "9999")

    _, rows = await _gl_rows(client, tok)
    for code in ("9100", "9999"):
        led = await _ledger(client, tok, code)
        assert Decimal(led["closing_balance"]) == Decimal(rows[code]["closing"]), code
        assert led["account_type"] == rows[code]["account_type"], code
        assert led["debit_normal"] is rows[code]["debit_normal"], code


# ---------------------------------------------------------------------------
# Fiscal year close regression
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_close_year_zeroes_revenue_expense_cogs(client):
    tok = await _reg(client)
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok))).json()
    opening_re = next((l["net"] for l in tb["lines"] if l["code"] == "3200"), 0.0)  # the sample stock's
    await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 500.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 500.0},
    ], ts="2026-03-01")
    await _post_manual_je(client, tok, [
        {"account": "5100", "debit": 120.0, "credit": 0},
        {"account": "1111", "debit": 0, "credit": 120.0},
    ], ts="2026-04-01")
    await _post_manual_je(client, tok, [
        {"account": "6100", "debit": 80.0, "credit": 0},
        {"account": "1111", "debit": 0, "credit": 80.0},
    ], ts="2026-05-01")

    r = await client.post("/accounting/close-year", headers=_h(tok),
                          json={"fiscal_year_end": "2026-12-31"})
    assert r.status_code == 200, r.text

    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2027-01-01"})).json()
    nets = {l["code"]: l["net"] for l in tb["lines"]}
    assert Decimal(nets.get("4100", 0.0)) == 0
    assert Decimal(nets.get("5100", 0.0)) == 0
    assert Decimal(nets.get("6100", 0.0)) == 0
    # Net income 500 - 120 - 80 = 300 lands in retained earnings (credit-normal)
    assert Decimal(nets.get("3200", 0.0)) - Decimal(opening_re) == -Decimal("300.0")


@pytest.mark.asyncio
async def test_close_year_rerun_posts_residual(client):
    """Re-closing a year after an unlock-edit cycle posts a NEW residual
    closing entry instead of silently deduping into the first close."""
    tok = await _reg(client)
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok))).json()
    opening_re = next((l["net"] for l in tb["lines"] if l["code"] == "3200"), 0.0)  # the sample stock's
    await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 500.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 500.0},
    ], ts="2026-03-01")
    r = await client.post("/accounting/close-year", headers=_h(tok),
                          json={"fiscal_year_end": "2026-12-31"})
    assert r.status_code == 200, r.text

    # Unlock, backdate more revenue into the closed year, re-close.
    await client.post("/accounting/period-lock", headers=_h(tok), json={"lock_date": None})
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 200.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 200.0},
    ], ts="2026-06-01")
    assert r.status_code == 200, r.text
    r = await client.post("/accounting/close-year", headers=_h(tok),
                          json={"fiscal_year_end": "2026-12-31"})
    assert r.status_code == 200, r.text

    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2027-01-01"})).json()
    nets = {l["code"]: l["net"] for l in tb["lines"]}
    assert Decimal(nets.get("4100", 0.0)) == 0  # revenue fully closed after the re-run
    assert Decimal(nets.get("3200", 0.0)) - Decimal(opening_re) == -Decimal("700.0")  # both closes in retained earnings


# ---------------------------------------------------------------------------
# Cross-report consistency
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cross_report_consistency(client):
    """One dataset, every report: journal totals == TB totals, GL closings ==
    TB nets, GL balances to zero, SOA closing == aging total."""
    tok = await _reg(client)
    await client.patch("/companies/me/books", headers=_h(tok), json={"currency": "THB"})
    contact = await _contact(client, tok)

    inv = await _invoice(client, tok, total=300.0, contact_id=contact, issue_date="2026-01-10")
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-01-25", "amount": 100.0, "method": "transfer", "bank_account": "1111"})
    await _post_manual_je(client, tok, _bal(60.0), ts="2026-01-15")
    voided = (await _post_manual_je(client, tok, _bal(999.0), ts="2026-01-16")).json()["je_id"]
    await client.post(f"/accounting/journal-entries/{voided}/void", headers=_h(tok),
                      json={"reason": "test"})
    fx = await _invoice(client, tok, total=10.0, currency="USD", rate=35.0, issue_date="2026-01-18")
    assert (await client.post(f"/docs/{fx}/finalize", headers=_h(tok))).status_code == 200

    journal = await _journal(client, tok, date_to="2026-12-31")
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()

    assert Decimal(journal["total_debit"]) == Decimal(tb["total_debit"])
    assert Decimal(journal["total_credit"]) == Decimal(tb["total_credit"])
    assert gl["balanced"] is True
    tb_net = {l["code"]: l["net"] for l in tb["lines"]}
    for row in gl["rows"]:
        signed = Decimal(row["closing"])
        if row["account_type"] not in ("asset", "expense", "cogs"):
            signed = -signed
        assert signed == Decimal(tb_net.get(row["code"], 0.0)), row["code"]

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    aging = (await client.get("/reports/ar-aging", headers=_h(tok))).json()
    mine = [c for c in aging["lines"] if c["customer_id"] == contact]
    aging_total = mine[0]["total"]
    assert Decimal(soa["closing_balance"]) == Decimal(aging_total)


def _dated_report_paths(contact: str) -> list[str]:
    """Every report endpoint that takes a date_from/date_to pair.

    One list, so a date filter that is refused on one report is refused on all
    of them and the tests below cannot drift apart from each other.
    """
    return [
        "/accounting/journal",
        "/accounting/ledger/4100",
        "/accounting/trial-balance",
        "/accounting/general-ledger",
        "/accounting/pnl",
        "/accounting/cash-flow",
        f"/accounting/soa/{contact}",
    ]


@pytest.mark.parametrize("param", ["date_from", "date_to"])
@pytest.mark.parametrize("bad", ["not-a-date", "2026-13-45", "20260105", "2026-W01"])
async def test_report_date_filters_reject_unparsable_dates(client, param, bad):
    """An unparsable filter is refused, not answered with an empty report.

    Silently returning zero rows reads as "no activity in this period" when it
    really means the question was malformed, and an accountant cannot tell the
    two apart from the screen.
    """
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0))
    contact = await _contact(client, tok)

    for path in _dated_report_paths(contact):
        r = await client.get(path, headers=_h(tok), params={param: bad})
        assert r.status_code == 422, f"{path} accepted {bad!r}: {r.text}"
        field = t("label.start_date" if param == "date_from" else "acct.field_end_date", "en")
        assert refusal_text(r.json()["detail"]) == t("acct.err_date_invalid", "en", field=field)


async def test_report_date_filters_reject_an_inverted_range(client):
    """A start date after the end date is refused for the same reason a
    malformed one is: it can only ever produce an empty report, and an empty
    report reads as a settled, quiet period rather than as a bad question.
    """
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0))
    contact = await _contact(client, tok)

    for path in _dated_report_paths(contact):
        r = await client.get(path, headers=_h(tok), params={
            "date_from": "2026-12-31", "date_to": "2026-01-01"})
        assert r.status_code == 422, f"{path} accepted an inverted range: {r.text}"
        detail = refusal_text(r.json()["detail"])
        assert detail == t("acct.err_date_range", "en", start="31 Dec 2026", end="1 Jan 2026"), detail


async def test_report_date_filters_accept_valid_dates(client):
    """The strict check does not reject the dates the UI actually sends,
    including a single-day range where the two ends are equal."""
    tok = await _reg(client)
    await _post_manual_je(client, tok, _bal(100.0))
    contact = await _contact(client, tok)

    for path in _dated_report_paths(contact):
        r = await client.get(path, headers=_h(tok),
                             params={"date_from": "2026-01-01", "date_to": "2026-12-31"})
        assert r.status_code == 200, f"{path}: {r.text}"
        same_day = await client.get(path, headers=_h(tok),
                                    params={"date_from": "2026-01-15", "date_to": "2026-01-15"})
        assert same_day.status_code == 200, f"{path}: {same_day.text}"


# --- Foreign-currency manual journal entries (J2) ---------------------------


async def test_manual_je_line_fx_converts_to_base_and_keeps_the_typed_figures(client):
    """The author types foreign amounts on a line; the server stores base
    currency and keeps the typed figures so an auditor can tie them back."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        _fx({"account": "4100", "debit": 0, "credit": 10.0}, "USD", 35.0),
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    debit_line = next(l for l in entry["lines"] if Decimal(l["debit"]))
    credit_line = next(l for l in entry["lines"] if Decimal(l["credit"]))
    assert Decimal(debit_line["debit"]) == Decimal("350.0") and Decimal(debit_line["fx_debit"]) == Decimal("10.0")
    assert Decimal(credit_line["credit"]) == Decimal("350.0") and Decimal(credit_line["fx_credit"]) == Decimal("10.0")
    assert debit_line["fx_currency"] == "USD" and debit_line["fx_rate"] == 35.0


async def test_manual_je_accepts_rate_below_one_ten_thousandth(client):
    """A rate far below 0.0001 posts and reads back at the precision typed.

    1 LBP is about 0.00001117318 THB. A four-place floor would have refused this
    rate or flattened it to 0.0000, and the base figures derived from it would
    have been wrong by orders of magnitude.
    """
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10_000_000.0, "credit": 0}, "LBP", 0.00001117318),
        {"account": "4100", "debit": 0, "credit": 111.73},
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    fx_line = next(l for l in entry["lines"] if Decimal(l["debit"]))
    assert fx_line["fx_rate"] == 1.117318e-05, "the rate must survive the round trip intact"
    assert Decimal(fx_line["fx_debit"]) == Decimal("10000000.0")
    # 10,000,000 LBP * 0.00001117318 = 111.7318, at THB's two places.
    assert Decimal(fx_line["debit"]) == Decimal("111.73")


async def test_manual_je_carries_a_different_currency_on_each_line(client):
    """One entry, two currencies. Both sides convert to base and balance there,
    which is the whole reason currency belongs to the line."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        _fx({"account": "4100", "debit": 0, "credit": 100.0}, "CNY", 3.5),
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    by_account = {l["account"]: l for l in entry["lines"]}
    assert by_account["1111"]["fx_currency"] == "USD"
    assert by_account["4100"]["fx_currency"] == "CNY"
    assert Decimal(by_account["1111"]["debit"]) == Decimal(by_account["4100"]["credit"]) == Decimal("350.0")


async def test_manual_je_mixes_a_foreign_line_with_a_base_currency_line(client):
    """A line with no currency is a base-currency line and stays annotation-free,
    beside a foreign one in the same entry."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        {"account": "4100", "debit": 0, "credit": 350.0},
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    plain = next(l for l in entry["lines"] if l["account"] == "4100")
    assert plain["fx_currency"] is None and plain["fx_rate"] is None
    assert plain["fx_debit"] is None and plain["fx_credit"] is None


async def test_manual_je_line_in_base_currency_at_rate_one_is_accepted(client):
    """Naming the company currency at par says nothing new, so it is not an
    error; it simply carries no annotation."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "THB", 1.0),
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    assert all(l["fx_currency"] is None for l in entry["lines"])


async def test_manual_je_line_in_base_currency_at_another_rate_rejected(client):
    """A rate against the company's own currency is a mistake, and the message
    names the line so the author knows which one."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "THB", 2.0),
        {"account": "4100", "debit": 0, "credit": 20.0},
    ])
    assert r.status_code == 422
    detail = refusal_text(r.json()["detail"])
    assert "THB" in detail and "Line 1" in detail


async def test_manual_je_line_invalid_currency_code_rejected(client):
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "QQQ", 2.0),
        {"account": "4100", "debit": 0, "credit": 20.0},
    ])
    assert r.status_code == 422
    assert "QQQ" in refusal_text(r.json()["detail"])


@pytest.mark.parametrize("rate", [0, -5.0])
async def test_manual_je_line_nonpositive_rate_rejected(client, rate):
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", rate),
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422
    assert "rate" in refusal_text(r.json()["detail"]).lower()


async def test_manual_je_line_currency_without_a_rate_rejected(client):
    """A currency with no rate is incomplete, not a default of 1.0."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 10.0, "credit": 0, "currency": "USD"},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422
    assert "rate" in refusal_text(r.json()["detail"]).lower()


async def test_manual_je_line_rate_without_a_currency_rejected(client):
    """A rate on its own says nothing: a bare number cannot convert an amount
    from a currency nobody named."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        {"account": "1111", "debit": 10.0, "credit": 0, "rate": 35.0},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422
    assert "currency" in refusal_text(r.json()["detail"]).lower()


async def test_manual_je_balance_is_checked_in_base_currency(client):
    """Balance is judged on the converted figures, because those are what the
    books hold, and the message names the base currency and the short side."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        _fx({"account": "4100", "debit": 0, "credit": 9.0}, "USD", 35.0),
    ])
    assert r.status_code == 422
    detail = refusal_text(r.json()["detail"])
    assert "THB" in detail and "credit" in detail


async def test_manual_je_conversion_difference_is_refused_not_plugged(client):
    """Lines that balance in the foreign currency can convert to base amounts
    that do not. The author decides where that difference belongs, so the entry
    comes back with the gap named rather than a line appearing on its own."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "6100", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6200", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6300", "debit": 33.34, "credit": 0}, "USD", 3.0025),
        _fx({"account": "1111", "debit": 0, "credit": 100.00}, "USD", 3.0025),
    ])
    # 33.33 and 33.34 convert to 100.07, 100.07 and 100.10 = 300.24, while the
    # 100.00 credit converts to 300.25: one satang the debit side is short of.
    assert r.status_code == 422
    detail = refusal_text(r.json()["detail"])
    assert "0.01" in detail and "debit" in detail
    assert (await _journal(client, tok))["entries"] == start["entries"]


async def test_manual_je_the_author_posts_the_difference_themselves(client):
    """The same entry with the difference written as its own line goes through,
    and that line is the author's, on the account they chose."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "6100", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6200", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6300", "debit": 33.34, "credit": 0}, "USD", 3.0025),
        {"account": "6960", "debit": 0.01, "credit": 0},
        _fx({"account": "1111", "debit": 0, "credit": 100.00}, "USD", 3.0025),
    ])
    assert r.status_code == 200, r.text

    j = await _journal(client, tok)
    entry = j["entries"][0]
    assert len(entry["lines"]) == 5
    difference = next(l for l in entry["lines"] if l["account"] == "6960")
    assert Decimal(difference["debit"]) == Decimal("0.01")
    # A base-currency line: no foreign figure, because none was typed.
    assert difference["fx_debit"] is None and difference["fx_currency"] is None
    assert Decimal(j["total_debit"]) == Decimal(j["total_credit"]) == Decimal(start["total_debit"]) + Decimal("300.25")


async def test_manual_je_nothing_is_posted_to_the_difference_account_on_its_own(client):
    """Nothing writes to 6960 automatically any more, so an entry that balances
    in base currency posts exactly the lines it was given."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 50.0, "credit": 0}, "USD", 2.0),
        _fx({"account": "4100", "debit": 0, "credit": 50.0}, "USD", 2.0),
    ])
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    assert len(entry["lines"]) == 2
    assert Decimal(entry["lines"][0]["debit"]) == Decimal("100.0")
    assert all(l["account"] != "6960" for l in entry["lines"])


async def test_manual_je_line_finer_than_its_own_currency_is_refused_and_a_whole_one_converts(client):
    """A typed yen line finer than whole yen, the place the currency itself uses, is refused by
    name, never rounded; a whole yen line books that yen amount at its rate, so it means one figure."""
    tok = await _reg(client)
    await _thb(client, tok)
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 100.5, "credit": 0}, "JPY", 0.25),
        {"account": "4100", "debit": 0, "credit": 25.25},
    ])
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text
    r = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 101, "credit": 0}, "JPY", 0.25),
        {"account": "4100", "debit": 0, "credit": 25.25},
    ])
    assert r.status_code == 200, r.text

    line = next(l for l in (await _journal(client, tok))["entries"][0]["lines"]
                if l["account"] == "1111")
    # 101 yen at 0.25 is 25.25 in the books.
    assert Decimal(line["fx_debit"]) == Decimal("101.0") and Decimal(line["debit"]) == Decimal("25.25")


async def test_manual_je_token_reuse_with_a_different_rate_conflicts(client):
    """Same amounts at a different rate is a different entry, not a retry."""
    tok = await _reg(client)
    await _thb(client, tok)
    token = uuid.uuid4().hex
    first = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        _fx({"account": "4100", "debit": 0, "credit": 10.0}, "USD", 35.0),
    ], token=token)
    assert first.status_code == 200, first.text
    second = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 36.0),
        _fx({"account": "4100", "debit": 0, "credit": 10.0}, "USD", 36.0),
    ], token=token)
    assert second.status_code == 409, second.text


async def test_manual_je_token_reuse_conflicts_when_rate_rounds_to_the_same_base(client):
    """Two rates can convert to identical base figures. Comparing only those
    would read a corrected rate as a retry and silently post nothing."""
    tok = await _reg(client)
    await _thb(client, tok)
    token = uuid.uuid4().hex
    first = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 1.0, "credit": 0}, "USD", 35.001),
        _fx({"account": "4100", "debit": 0, "credit": 1.0}, "USD", 35.001),
    ], token=token)
    assert first.status_code == 200, first.text

    second = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 1.0, "credit": 0}, "USD", 35.004),
        _fx({"account": "4100", "debit": 0, "credit": 1.0}, "USD", 35.004),
    ], token=token)
    assert second.status_code == 409, second.text


async def test_seed_chart_includes_the_fx_difference_account(client):
    tok = await _reg(client)
    chart = (await client.get("/accounting/chart", headers=_h(tok))).json()
    items = chart["items"] if isinstance(chart, dict) else chart
    row = next(a for a in items if a["code"] == "6960")
    assert row["name"] == "Foreign Exchange Difference"
    assert row["account_type"] == "expense" and row["parent_code"] == "6000"


async def test_seed_chart_endpoint_backfills_the_fx_difference_account(client):
    """Re-seeding an existing chart adds 6960 without disturbing the rest."""
    tok = await _reg(client)
    r = await client.post("/accounting/chart/seed", headers=_h(tok))
    assert r.status_code in (200, 409), r.text

    chart = (await client.get("/accounting/chart", headers=_h(tok))).json()
    items = chart["items"] if isinstance(chart, dict) else chart
    row = next(a for a in items if a["code"] == "6960")
    assert row["account_type"] == "expense" and row["parent_code"] == "6000"


async def test_journal_reads_pre_change_entry_level_fx(client):
    """An entry posted before currency moved to the line still reads correctly.

    Stored events are immutable, so entries written in the old shape carry one
    `fx` for the whole entry. Their lines inherit it on read; nothing rewrites
    the event.
    """
    tok = await _reg(client)
    await _thb(client, tok)
    await _import_je(client, tok, [
        {"account": "1111", "debit": 350.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 350.0},
    ], fx={"currency": "USD", "rate": 35.0})

    entry = (await _journal(client, tok))["entries"][0]
    assert all(l["fx_currency"] == "USD" for l in entry["lines"])
    assert all(l["fx_rate"] == 35.0 for l in entry["lines"])


async def test_manual_je_without_fx_is_unchanged(client):
    """J1: an ordinary entry carries no currency, no rate and no foreign
    amounts at all."""
    tok = await _reg(client)
    r = await _post_manual_je(client, tok, _bal(100.0))
    assert r.status_code == 200, r.text

    entry = (await _journal(client, tok))["entries"][0]
    assert entry["fx"] is None
    assert all(l["fx_debit"] is None and l["fx_credit"] is None
               and l["fx_currency"] is None and l["fx_rate"] is None
               for l in entry["lines"])


async def test_void_manual_je_preserves_the_stored_line_fx(client):
    """Voiding removes the entry from the books but not from the record: the
    foreign amounts, currency and rate stay for the audit trail."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    await _thb(client, tok)
    posted = await _post_manual_je(client, tok, [
        _fx({"account": "1111", "debit": 10.0, "credit": 0}, "USD", 35.0),
        _fx({"account": "4100", "debit": 0, "credit": 10.0}, "USD", 35.0),
    ])
    je_id = posted.json()["je_id"]

    v = await client.post(f"/accounting/journal-entries/{je_id}/void", headers=_h(tok),
                          json={"reason": "keyed twice"})
    assert v.status_code == 200, v.text

    entry = next(e for e in (await _journal(client, tok))["entries"] if e["je_id"] == je_id)
    assert entry["status"] == "void"
    line = next(l for l in entry["lines"] if l["fx_debit"])
    assert Decimal(line["fx_debit"]) == Decimal("10.0") and line["fx_currency"] == "USD"
    # Out of the books: a voided entry contributes nothing to the totals.
    assert (await _journal(client, tok))["total_debit"] == start["total_debit"]


async def test_an_entry_posted_before_per_line_currency_still_reads_back(client, session):
    """Stored events are immutable, so an entry recorded when the currency and
    rate belonged to the whole entry has to render now. Its lines inherit it. The
    event is written as an older release stored it, and the records rebuilt from it:
    posted today, its lines would be judged as a new entry's."""
    import json

    from sqlalchemy import text

    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    tok = await _reg(client)
    await _thb(client, tok)
    company_id, _ = _ids(tok)
    je_id = f"je:manual:{uuid.uuid4().hex}"
    await lock_company(session, company_id)
    await session.execute(text(
        "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, idempotency_key) "
        "VALUES (:c, :e, 'journal_entry', 'acc.journal_entry.created', CAST(:d AS json), 'test', :k)"), {
        "c": company_id, "e": je_id, "k": uuid.uuid4().hex, "d": json.dumps({
            "ts": "2026-01-15", "memo": "Historic", "status": "posted", "je_type": "manual",
            "entries": [
                {"account": "1111", "debit": 350.0, "credit": 0.0, "fx_debit": 10.0},
                {"account": "4100", "debit": 0.0, "credit": 350.0, "fx_credit": 10.0},
            ],
            "fx": {"currency": "USD", "rate": 35.0},
        })})
    await ProjectionEngine.rebuild(session, company_id)
    await session.commit()

    entry = next(e for e in (await _journal(client, tok))["entries"] if e["je_id"] == je_id)
    assert all(l["fx_currency"] == "USD" and l["fx_rate"] == 35.0 for l in entry["lines"])
    assert Decimal(next(l for l in entry["lines"] if Decimal(l["debit"]))["fx_debit"]) == Decimal("10.0")


async def test_cross_report_consistency_with_line_fx(client):
    """The journal, trial balance, and general ledger agree once an entry with
    foreign lines and an author-written difference is in the period."""
    tok = await _reg(client)
    await _thb(client, tok)
    await _post_manual_je(client, tok, _bal(100.0), ts="2026-01-10")
    r = await _post_manual_je(client, tok, [
        _fx({"account": "6100", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6200", "debit": 33.33, "credit": 0}, "USD", 3.0025),
        _fx({"account": "6300", "debit": 33.34, "credit": 0}, "USD", 3.0025),
        {"account": "6960", "debit": 0.01, "credit": 0},
        _fx({"account": "1111", "debit": 0, "credit": 100.00}, "USD", 3.0025),
    ], ts="2026-01-11")
    assert r.status_code == 200, r.text

    journal = await _journal(client, tok, date_from="2026-01-01", date_to="2026-12-31")
    tb = (await client.get("/accounting/trial-balance", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()
    gl = (await client.get("/accounting/general-ledger", headers=_h(tok),
                           params={"date_to": "2026-12-31"})).json()

    assert Decimal(journal["total_debit"]) == Decimal(tb["total_debit"])
    assert Decimal(journal["total_credit"]) == Decimal(tb["total_credit"])
    assert gl["balanced"] is True

    tb_net = {l["code"]: l["net"] for l in tb["lines"]}
    assert Decimal(tb_net["6960"]) == Decimal("0.01"), "the difference line must reach the trial balance"
    for row in gl["rows"]:
        signed = Decimal(row["closing"])
        if row["account_type"] not in ("asset", "expense", "cogs"):
            signed = -signed
        assert signed == Decimal(tb_net.get(row["code"], 0.0)), row["code"]

    fx_entry = next(e for e in journal["entries"] if e["ts"] == "2026-01-11")
    assert next(l for l in fx_entry["lines"] if l["account"] == "6100")["fx_debit"] == 33.33


async def test_creating_an_account_with_an_unknown_type_is_rejected(client):
    """An account type the reports cannot classify has no honest sign convention,
    so it is refused at the door rather than reported as something it is not."""
    tok = await _reg(client)
    r = await client.post("/accounting/accounts", json={
        "code": "1191", "name": "Odd", "account_type": "liabilty"}, headers=_h(tok))
    assert r.status_code == 422, r.text
    assert "asset" in r.json()["detail"]["message"] and "liability" in r.json()["detail"]["message"]


async def test_patching_an_account_to_an_unknown_type_is_rejected(client):
    tok = await _reg(client)
    r = await client.patch("/accounting/accounts/1111",
                           json={"account_type": "cash"}, headers=_h(tok))
    assert r.status_code == 422, r.text
    assert "cash" not in r.json()["detail"]["message"]


async def test_the_balance_sheet_rejects_an_unparsable_as_of(client):
    """as_of silently ignored means a balance sheet for the wrong date, reported
    with the same confidence as a right one."""
    tok = await _reg(client)
    r = await client.get("/accounting/balance-sheet?as_of=2026-W01", headers=_h(tok))
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("acct.err_date_invalid", "en", field=t("acct.field_as_of_date", "en"))


def test_the_screen_offers_exactly_the_account_types_the_api_accepts():
    """The chart screen and the API run in separate processes, so the two copies
    of this list can drift silently. The API is the authoritative side."""
    from celerp_accounting.chart_rules import ACCOUNT_TYPES
    from ui.routes.accounting_import import ACCOUNT_TYPES as OFFERED
    assert set(OFFERED) == set(ACCOUNT_TYPES)


# ---------------------------------------------------------------------------
# The statement as a subledger: party on a line, and the tie-out that proves it
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_manual_entry_named_to_a_party_reaches_that_party_statement(client):
    """The point of the line-level contact. An adjustment posted straight to the
    receivable control account is real money the customer owes, and before the
    line could name a party it could only ever sit in the unattributed bucket
    while the customer's own statement said nothing about it."""
    tok = await _reg(client)
    contact = await _contact(client, tok, name="Adjusted Co")

    r = await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 45.0, "credit": 0, "contact": contact},
        {"account": "4100", "debit": 0, "credit": 45.0},
    ], ts="2026-03-05", memo="Rebill of courier cost")
    assert r.status_code == 200, r.text
    je_id = r.json()["je_id"]

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert Decimal(soa["closing_balance"]) == Decimal("45.0")
    row = [x for x in soa["rows"] if x["je_id"] == je_id]
    assert len(row) == 1, f"the entry is missing from the statement: {soa['rows']}"
    assert row[0]["kind"] == "journal"
    assert Decimal(row[0]["debit"]) == Decimal("45.0")

    # And the same line under the control account's own party filter.
    party = await _ledger(client, tok, "1120", contact_id=contact)
    assert Decimal(party["closing_balance"]) == Decimal("45.0")


@pytest.mark.asyncio
async def test_an_entry_with_no_party_stays_off_statements_and_in_the_unattributed_bucket(client):
    """Nothing is silently attributed. An entry nobody named belongs to no
    statement, and it stays visible on the control account so the difference
    between the statements and the balance sheet is always explainable."""
    tok = await _reg(client)
    contact = await _contact(client, tok, name="Named Co")

    assert (await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 30.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 30.0},
    ], ts="2026-03-06")).status_code == 200

    soa = (await client.get(f"/accounting/soa/{contact}", headers=_h(tok))).json()
    assert soa["rows"] == []
    assert Decimal(soa["closing_balance"]) == Decimal("0")

    unattributed = await _ledger(client, tok, "1120", contact_id="")
    assert Decimal(unattributed["closing_balance"]) == Decimal("30.0")


async def _issued_credit_note(client, tok, total, issue_date, contact=None) -> str:
    payload = {
        "doc_type": "credit_note", "issue_date": issue_date,
        "line_items": [{"name": "Returned goods", "quantity": 1,
                        "unit_price": total, "line_total": total}],
        "subtotal": total, "tax": 0.0, "total": total,
    }
    if contact:
        payload["contact_id"] = contact
    r = await client.post("/docs", headers=_h(tok), json=payload)
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    assert (await client.post(f"/docs/{cn}/finalize", headers=_h(tok))).status_code == 200
    return cn


@pytest.mark.asyncio
async def test_a_credit_note_is_attributed_to_its_own_party_not_the_invoiced_one(client):
    """A credit note never puts its rows on a party it does not belong to.

    Applying a credit note to another party's invoice is refused outright, so the
    mismatch cannot be created. Where the note names nobody, its application pays
    down the invoice, so the invoice's side of it is the invoiced party's (their
    statement reads what the invoice reads) and the note's side is nobody's, where
    it cancels the note's own credit.
    """
    tok = await _reg(client)
    invoiced = await _contact(client, tok, name="Invoiced Co")
    other = await _contact(client, tok, name="Other Co")

    invoice = await _finalized_invoice(client, tok, invoiced, 100.0, "2026-01-05")

    mismatched = await _issued_credit_note(client, tok, 40.0, "2026-01-20", contact=other)
    r = await client.post(f"/docs/{mismatched}/apply-to-invoice", headers=_h(tok),
                          json={"target_doc_id": invoice, "amount": 40.0, "date": "2026-01-21"})
    assert r.status_code == 422, r.text
    assert "same contact" in refusal_text(r.json()["detail"])

    unnamed = await _issued_credit_note(client, tok, 40.0, "2026-01-20")
    r = await client.post(f"/docs/{unnamed}/apply-to-invoice", headers=_h(tok),
                          json={"target_doc_id": invoice, "amount": 40.0, "date": "2026-01-21"})
    assert r.status_code == 200, r.text

    soa = (await client.get(f"/accounting/soa/{invoiced}", headers=_h(tok))).json()
    assert all(unnamed not in str(row.get("doc_ref", "")) for row in soa["rows"]), (
        "a credit note naming nobody is not this party's")
    assert Decimal(soa["closing_balance"]) == Decimal("60.0"), (
        "the invoice is paid down by the credit, and so is its party's statement")
    inv_state = (await client.get(f"/docs/{invoice}", headers=_h(tok))).json()
    assert Decimal(inv_state["amount_outstanding"]) == Decimal(soa["closing_balance"])

    unattributed = await _ledger(client, tok, "1120", contact_id="")
    assert Decimal(unattributed["closing_balance"]) == 0, (
        "the note's own credit names nobody, and so does the side of the application that uses it")
    assert len(unattributed["lines"]) == 2, (
        "both are on the control account, where they can be found")


@pytest.mark.asyncio
async def test_every_statement_sums_back_to_the_control_accounts(client):
    """The tie-out, and the reason the statement reads the ledger at all.

    A statement of account is a subledger: every party's statement plus the
    unattributed bucket has to add up to the receivable and payable control
    accounts, or the balance sheet says one thing and the statements say another
    with nothing on screen to explain the difference.

    The fixture is deliberately mixed: two customers with invoices, a payment,
    and an adjustment each side of the attribution line, plus a supplier on the
    payable account, so both control accounts and both signs are in the sum.

    This one is an invariant rather than a defect reproduction. It holds on the
    document-sourced statement too, because there both sides came from the same
    document totals. It is here to stay true afterwards, once the statement is a
    slice of the ledger and any posting at all can reach it."""
    tok = await _reg(client)
    alpha = await _contact(client, tok, name="Alpha")
    beta = await _contact(client, tok, name="Beta")
    gamma = await _contact(client, tok, name="Gamma", ctype="vendor")

    inv_a = await _invoice(client, tok, total=100.0, contact_id=alpha, issue_date="2026-01-05")
    assert (await client.post(f"/docs/{inv_a}/finalize", headers=_h(tok))).status_code == 200
    r = await client.post(f"/docs/{inv_a}/payment", headers=_h(tok), json={
        "payment_date": "2026-01-20", "amount": 40.0, "method": "transfer", "bank_account": "1111"})
    assert r.status_code == 200, r.text

    inv_b = await _invoice(client, tok, total=250.0, contact_id=beta, issue_date="2026-02-01")
    assert (await client.post(f"/docs/{inv_b}/finalize", headers=_h(tok))).status_code == 200

    po = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "purchase_order", "contact_id": gamma, "issue_date": "2026-02-10",
        "line_items": [{"name": "Steel", "quantity": 1, "unit_price": 500.0, "line_total": 500.0}],
        "subtotal": 500.0, "tax": 0.0, "total": 500.0})
    assert po.status_code == 200, po.text
    assert (await client.post(f"/docs/{po.json()['id']}/finalize", headers=_h(tok))).status_code == 200

    assert (await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 15.0, "credit": 0, "contact": beta},
        {"account": "4100", "debit": 0, "credit": 15.0},
    ], ts="2026-02-15")).status_code == 200
    assert (await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 7.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 7.0},
    ], ts="2026-02-16")).status_code == 200

    statements = []
    for cid in (alpha, beta, gamma):
        soa = (await client.get(f"/accounting/soa/{cid}", headers=_h(tok))).json()
        statements.append(Decimal(soa["closing_balance"]))

    # Both reports net debits against credits; the ledger just reports each
    # account on its own normal side, so the payable figures flip to match.
    receivable = await _ledger(client, tok, "1120")
    payable = await _ledger(client, tok, "2110")
    unattributed = (
        Decimal((await _ledger(client, tok, "1120", contact_id=""))["closing_balance"])
        - Decimal((await _ledger(client, tok, "2110", contact_id=""))["closing_balance"])
    )
    control = Decimal(receivable["closing_balance"]) - Decimal(payable["closing_balance"])

    assert sum(statements) + unattributed == control, (
        f"statements {statements} plus unattributed {unattributed} "
        f"do not sum to the control accounts {control}")
    assert receivable["closing_balance"] == "332.00", "the fixture itself moved"
    assert payable["closing_balance"] == "500.00", "the fixture itself moved"


@pytest.mark.asyncio
async def test_a_statement_nets_what_a_party_owes_against_what_it_is_owed(client):
    """One party can be both customer and supplier. The statement is that party's
    net position on both control accounts, debits positive, so what the company
    owes them reads as a negative rather than stacking on the same side."""
    tok = await _reg(client)
    both = await _contact(client, tok, name="Both Ways")

    assert (await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 100.0, "credit": 0, "contact": both},
        {"account": "4100", "debit": 0, "credit": 100.0},
    ], ts="2026-03-01")).status_code == 200
    assert (await _post_manual_je(client, tok, [
        {"account": "6200", "debit": 130.0, "credit": 0},
        {"account": "2110", "debit": 0, "credit": 130.0, "contact": both},
    ], ts="2026-03-02")).status_code == 200

    soa = (await client.get(f"/accounting/soa/{both}", headers=_h(tok))).json()
    assert len(soa["rows"]) == 2
    assert Decimal(soa["closing_balance"]) == -Decimal("30.0"), (
        f"expected a net 30 owed to the party, got {soa['closing_balance']}")


@pytest.mark.asyncio
async def test_a_line_naming_a_contact_that_is_not_there_is_refused(client):
    """A party that resolves to nothing would post to a control account and then
    be missing from every statement, with nothing on screen to say why."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    r = await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 10.0, "credit": 0, "contact": "contact:nobody"},
        {"account": "4100", "debit": 0, "credit": 10.0},
    ])
    assert r.status_code == 422, r.text
    assert "contact:nobody" in refusal_text(r.json()["detail"])
    assert (await _journal(client, tok))["entries"] == start["entries"]


@pytest.mark.asyncio
async def test_an_imported_line_naming_an_unknown_contact_is_refused(client):
    """Same rule at the import boundary, which writes entries without going
    through the manual entry endpoint."""
    tok = await _reg(client)
    start = await _journal(client, tok)  # a new company opens with its sample stock booked
    r = await client.post("/accounting/import/batch", headers=_h(tok), json={"records": [{
        "entity_id": f"je:{uuid.uuid4()}",
        "event_type": "acc.journal_entry.created",
        "data": {"status": "posted", "ts": "2026-01-15", "entries": [
            {"account": "1120", "debit": 10.0, "credit": 0, "contact": "contact:nobody"},
            {"account": "4100", "debit": 0, "credit": 10.0},
        ]},
        "source": "test", "idempotency_key": str(uuid.uuid4()),
    }]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 0, "the entry was imported despite naming no real contact"
    assert any("contact:nobody" in refusal_text(e) for e in body["errors"]), body["errors"]
    assert (await _journal(client, tok))["entries"] == start["entries"]


# ---------------------------------------------------------------------------
# GL impact of one document: GET /accounting/journal/by-doc/{doc_id}
# ---------------------------------------------------------------------------

async def _by_doc(client, tok, doc_id):
    r = await client.get(f"/accounting/journal/by-doc/{doc_id}", headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_by_doc_returns_only_that_documents_entries_with_party_and_items(client):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 2, 30.0), ("GIZMO", 1, 40.0)])
    other = await _doc_with_items(client, tok, "invoice", [("BOLT", 1, 5.0)], issue_date="2026-02-03")
    await _post_manual_je(client, tok, _bal(12.0), ts="2026-02-05")

    impact = await _by_doc(client, tok, doc)
    assert impact["doc_id"] == doc and impact["doc_type"] == "invoice"
    assert {(e.get("source_doc") or {}).get("doc_id") for e in impact["entries"]} == {doc}
    assert other not in str(impact["entries"])
    # The same lines the extended journal shows for that entry, plus the party.
    ext = _entry_for(await _extended(client, tok), doc)
    got = next(e for e in impact["entries"] if e["je_id"] == ext["je_id"])
    assert [(l["account"], l["debit"], l["credit"], l.get("item")) for l in got["lines"]] == \
        [(l["account"], l["debit"], l["credit"], l.get("item")) for l in ext["lines"]]
    assert got["items_status"] == "expanded"
    assert all(l["party_id"] == "contact:1" for l in got["lines"])
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("100.0")


@pytest.mark.asyncio
async def test_by_doc_includes_the_cost_of_sales_and_inventory_legs(client, session):
    from celerp.services.auto_je import create_for_doc_fulfilled

    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 60.0)])
    company_id, user_id = _ids(tok)
    r = await client.post("/items", headers=_h(tok), json={
        "sku": "WIDGET-LOT", "name": "Widget", "quantity": 1, "sell_by": "piece", "cost_total": 42.0,
        "status": "available"})
    assert r.status_code == 200, r.text
    await create_for_doc_fulfilled(session, company_id=company_id, user_id=user_id,
                                   doc_id=doc, lot_costs={r.json()["id"]: 42.0}, ts="2026-02-02")
    await session.commit()

    impact = await _by_doc(client, tok, doc)
    ids = {e["je_id"] for e in impact["entries"]}
    assert f"je:auto:{doc}:fulfill" in ids and len(ids) == 2
    cost = next(e for e in impact["entries"] if e["je_id"].endswith(":fulfill"))
    assert sum(Decimal(l["debit"]) for l in cost["lines"]) == sum(Decimal(l["credit"]) for l in cost["lines"]) == 42
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("102.0")


@pytest.mark.asyncio
async def test_by_doc_includes_related_credit_and_return_postings(client, session):
    from celerp.services.auto_je import _emit_auto_posted_je

    tok = await _reg(client)
    invoice = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 10.0)])
    note = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "credit_note", "contact_id": "contact:1",
        "issue_date": "2026-02-02", "line_items": [],
        "subtotal": 0, "tax": 0, "total": 0,
    })
    assert note.status_code == 200, note.text
    note_id = note.json()["id"]
    company_id, user_id = _ids(tok)
    for suffix, metadata in (
        ("applied", {"doc_id": invoice, "cn_id": note_id, "trigger": "cn.applied"}),
        ("return", {"cn_id": note_id, "trigger": "doc.return_received"}),
    ):
        je_id = f"je:test:{suffix}:{note_id}"
        await _emit_auto_posted_je(
            session, company_id=company_id, user_id=user_id, je_id=je_id, record_id=None,
            idem_create=f"{je_id}:c", idem_posted=f"{je_id}:p",
            memo=suffix, ts="2026-02-02", entries=_bal(5.0), metadata_=metadata,
        )
    await session.commit()

    invoice_ids = {e["je_id"] for e in (await _by_doc(client, tok, invoice))["entries"]}
    note_ids = {e["je_id"] for e in (await _by_doc(client, tok, note_id))["entries"]}
    assert f"je:test:applied:{note_id}" in invoice_ids
    assert f"je:test:applied:{note_id}" in note_ids
    assert f"je:test:return:{note_id}" in note_ids
    assert f"je:test:return:{note_id}" not in invoice_ids
    for entity_id in (invoice, note_id):
        applied = next(e for e in (await _by_doc(client, tok, entity_id))["entries"]
                       if e["je_id"] == f"je:test:applied:{note_id}")
        assert applied["items_status"] == "no_items"
        assert not any(line.get("item") for line in applied["lines"])


@pytest.mark.asyncio
async def test_unclassified_journal_cannot_inherit_invoice_items_by_amount(client, session):
    from celerp.services.auto_je import _emit_auto_posted_je

    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 10.0)])
    company_id, user_id = _ids(tok)
    je_id = f"je:test:unclassified:{doc}"
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=je_id, record_id=None,
        idem_create=f"{je_id}:c", idem_posted=f"{je_id}:p",
        memo="Unclassified journal", ts="2026-02-02", entries=_bal(10.0),
        metadata_={"doc_id": doc},
    )
    await session.commit()
    entry = next(e for e in (await _by_doc(client, tok, doc))["entries"] if e["je_id"] == je_id)
    assert entry["items_status"] == "no_items"
    assert not any(line.get("item") for line in entry["lines"])


@pytest.mark.asyncio
async def test_by_doc_lines_carry_the_documents_contact_as_party(client):
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 10.0)])
    lines = [l for e in (await _by_doc(client, tok, doc))["entries"] for l in e["lines"]]
    assert lines and all(l["party_id"] == "contact:1" and "party_name" in l for l in lines)


@pytest.mark.asyncio
async def test_by_doc_files_a_stale_line_contact_where_the_ledger_does_and_shows_no_id_for_its_name(
        client, session):
    """A line naming a contact that no longer exists sits in the same party bucket as on
    the ledger (_line_party), and has no name rather than its raw id; a line naming no
    contact still falls back to the document's party."""
    from celerp.services.auto_je import _emit_auto_posted_je

    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 1, 10.0)])
    company_id, user_id = _ids(tok)
    je_id = f"je:test:{doc}:stale"
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=je_id, record_id=None,
        idem_create=f"{je_id}:c", idem_posted=f"{je_id}:p", memo="Stale party", ts="2026-02-04",
        entries=[{"account": "1120", "debit": 7.0, "credit": 0, "contact": "contact:gone"},
                 {"account": "4100", "debit": 0, "credit": 7.0}],
        metadata_={"doc_id": doc})
    await session.commit()

    entry = next(e for e in (await _by_doc(client, tok, doc))["entries"] if e["je_id"] == je_id)
    by_account = {l["account"]: l for l in entry["lines"]}
    assert (by_account["1120"]["party_id"], by_account["1120"]["party_name"]) == ("contact:gone", "")
    assert by_account["4100"]["party_id"] == "contact:1"
    ledger = await _ledger(client, tok, "1120")
    assert [l["contact_id"] for l in ledger["lines"] if l["je_id"] == je_id] == ["contact:gone"]


@pytest.mark.asyncio
async def test_by_doc_for_a_draft_or_unposted_document_has_no_entries(client):
    tok = await _reg(client)
    r = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "invoice", "contact_id": "contact:1", "issue_date": "2026-02-01",
        "line_items": [{"name": "Widget", "quantity": 1, "unit_price": 9.0, "line_total": 9.0}],
        "subtotal": 9.0, "tax": 0.0, "total": 9.0})
    assert r.status_code == 200, r.text
    impact = await _by_doc(client, tok, r.json()["id"])
    assert impact["entries"] == [] and impact["status"] == "draft"
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("0")


def test_by_doc_lookup_uses_indexable_postgres_metadata_containment():
    from sqlalchemy.dialects import postgresql, sqlite
    from celerp.services.ledger_sources import SOURCE_KEYS, linked_events

    pg = str(linked_events("doc:sample", "postgresql").compile(dialect=postgresql.dialect()))
    fallback = str(linked_events("doc:sample", "sqlite").compile(dialect=sqlite.dialect()))
    assert pg.count("@>") == len(SOURCE_KEYS)
    assert "CAST" in pg and "JSONB" in pg
    assert "JSON_EXTRACT" in fallback and "@>" not in fallback


@pytest.mark.asyncio
async def test_by_doc_rejects_non_document_projection(client):
    tok = await _reg(client)
    r = await client.get("/accounting/journal/by-doc/contact:1", headers=_h(tok))
    assert r.status_code == 404, r.text


@pytest.mark.asyncio
async def test_by_doc_includes_real_supplier_credit_note_application(client, session):
    from celerp.services.auto_je import _emit_auto_posted_je

    tok = await _reg(client)
    bill = await _doc_with_items(client, tok, "bill", [("STOCK", 1, 10.0)])
    note_resp = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "debit_note", "contact_id": "contact:1",
        "issue_date": "2026-02-02", "line_items": [],
        "subtotal": 0, "tax": 0, "total": 0,
    })
    assert note_resp.status_code == 200, note_resp.text
    note_id = note_resp.json()["id"]
    company_id, user_id = _ids(tok)
    je_id = f"je:test:dnapply:{note_id}"
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=je_id, record_id=None,
        idem_create=f"{je_id}:c", idem_posted=f"{je_id}:p",
        memo="Supplier note", ts="2026-02-02", entries=_bal(10.0),
        metadata_={"doc_id": bill, "dn_id": note_id, "trigger": "dn.applied"},
    )
    await session.commit()
    for entity_id in (bill, note_id):
        found = [e for e in (await _by_doc(client, tok, entity_id))["entries"]
                 if e["je_id"] == je_id]
        assert len(found) == 1
        assert found[0]["items_status"] == "no_items"


@pytest.mark.asyncio
async def test_by_doc_unknown_document_is_not_found(client):
    tok = await _reg(client)
    r = await client.get("/accounting/journal/by-doc/doc:nope", headers=_h(tok))
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_by_doc_requires_view_financial_reports(client, session):
    admin = await _reg(client)
    doc = await _doc_with_items(client, admin, "invoice", [("WIDGET", 1, 10.0)])
    operator = await _user_with_role(client, session, admin, "operator")
    assert (await client.get(f"/accounting/journal/by-doc/{doc}",
                             headers=_h(operator))).status_code == 403


def _item_rows(entry: dict) -> list[tuple]:
    return [(l["account"], l["item"], l["debit"], l["credit"]) for l in entry["lines"] if l.get("item")]


@pytest.mark.asyncio
async def test_by_doc_names_the_items_on_a_purchase_order_receipt(client):
    """A receipt posts the goods a purchase order brought in, so its entry is an item posting."""
    from test_helpers import default_location_id

    tok = await _reg(client)
    r = await client.post("/docs", headers=_h(tok), json={
        "doc_type": "purchase_order", "contact_id": "contact:1", "issue_date": "2026-02-01",
        "line_items": [{"sku": "WIDGET", "name": "WIDGET", "quantity": 2, "unit_price": 50.0,
                        "line_total": 100.0}],
        "subtotal": 100.0, "total": 100.0})
    assert r.status_code == 200, r.text
    po = r.json()["id"]
    r = await client.post(f"/docs/{po}/receive", headers=_h(tok), json={
        "location_id": await default_location_id(client, _h(tok)),
        "received_items": [{"po_line_index": 0, "sku": "WIDGET", "name": "WIDGET",
                            "quantity_received": 2, "receive_as": "stock"}]})
    assert r.status_code == 200, r.text

    impact = await _by_doc(client, tok, po)
    receipt = next(e for e in impact["entries"] if ":rcv" in e["je_id"])
    assert receipt["items_status"] == "expanded"
    assert [(item, debit) for _, item, debit, _ in _item_rows(receipt)] == [("WIDGET", "100.00")]
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("100.0")


@pytest.mark.asyncio
async def test_by_doc_names_the_items_on_an_entry_an_unvoid_restores(client):
    """An unvoid re-posts the entry the void took out; the copy is the same item posting."""
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 2, 30.0), ("GIZMO", 1, 40.0)])
    original = next(e for e in (await _by_doc(client, tok, doc))["entries"])
    assert (await client.post(f"/docs/{doc}/void", headers=_h(tok), json={"reason": "test"})).status_code == 200
    assert (await client.post(f"/docs/{doc}/unvoid", headers=_h(tok), json={})).status_code == 200

    impact = await _by_doc(client, tok, doc)
    restored = next(e for e in impact["entries"] if ":unvoid:" in e["je_id"])
    assert restored["items_status"] == "expanded"
    assert _item_rows(restored) == _item_rows(original)
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("100.0")


@pytest.mark.asyncio
async def test_by_doc_a_locked_void_reversal_carries_no_item_rows(client):
    """A void reaching back into a locked period posts a reversal on an open date. It undoes the
    whole entry, so it names no items: the receivable line it credits is not a sale."""
    tok = await _reg(client)
    doc = await _doc_with_items(client, tok, "invoice", [("WIDGET", 2, 30.0), ("GIZMO", 1, 40.0)])
    r = await client.post("/accounting/period-lock", headers=_h(tok), json={"lock_date": "2026-02-28"})
    assert r.status_code == 200, r.text
    assert (await client.post(f"/docs/{doc}/void", headers=_h(tok), json={"reason": "test"})).status_code == 200

    impact = await _by_doc(client, tok, doc)
    reversal = next(e for e in impact["entries"] if e["je_id"].endswith(":reversal"))
    assert reversal["items_status"] == "no_items"
    assert _item_rows(reversal) == []
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("200.0")


@pytest.mark.asyncio
async def test_by_doc_shows_the_postings_of_a_list(client):
    """An audit List posts its stock adjustment under the List's id, so the List's GL Impact
    holds it, named after the List."""
    tok = await _reg(client)
    r = await client.post("/companies/me/locations", headers=_h(tok), json={"name": "Counted", "type": "warehouse"})
    assert r.status_code == 200, r.text
    loc = r.json()["id"]
    r = await client.post("/items", headers=_h(tok), json={
        "sku": "AUD-1", "name": "Lot", "quantity": 10, "sell_by": "piece",
        "status": "available", "cost_total": 100.0, "location_id": loc})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    audit = (await client.post("/lists/audit", headers=_h(tok), json={"location_id": loc})).json()["id"]
    assert (await client.post(f"/lists/{audit}/finalize", headers=_h(tok))).status_code == 200
    r = await client.patch(f"/lists/{audit}/line/{item}", headers=_h(tok), json={"counted_qty": 8})
    assert r.status_code == 200, r.text
    r = await client.post(f"/lists/{audit}/adjust", headers=_h(tok))
    assert r.status_code == 200, r.text

    impact = await _by_doc(client, tok, audit)
    assert [e["je_id"] for e in impact["entries"]] == [f"je:auto:{audit}:audit:0"]
    entry = impact["entries"][0]
    assert entry["source_doc"]["doc_id"] == audit
    assert entry["items_status"] == "no_items"
    assert Decimal(impact["total_debit"]) == Decimal(impact["total_credit"]) == Decimal("20.0")


async def _issued(client, tok, doc_type: str, total: float, contact_id: str | None, issue_date: str) -> str:
    payload = {
        "doc_type": doc_type, "issue_date": issue_date,
        "line_items": [{"name": "Line", "quantity": 1, "unit_price": total, "line_total": total}],
        "subtotal": total, "tax": 0.0, "total": total,
    }
    if contact_id:
        payload["contact_id"] = contact_id
    r = await client.post("/docs", headers=_h(tok), json=payload)
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=_h(tok))).status_code == 200
    return doc_id


_APPLIED_NOTES = [
    # (note kind, the document it settles, apply route, note named, document named)
    (kind, target, route, note_named, target_named)
    for kind, target, route in (("credit_note", "invoice", "apply-to-invoice"),
                                ("debit_note", "bill", "apply-to-bill"))
    for note_named in (True, False)
    for target_named in (True, False)
    # A supplier credit applies only between two documents of one named supplier.
    if kind == "credit_note" or (note_named and target_named)
]


@pytest.mark.asyncio
@pytest.mark.parametrize("reversed_", [False, True], ids=["posted", "reversed"])
@pytest.mark.parametrize("kind,target,route,note_named,target_named", _APPLIED_NOTES)
async def test_an_applied_note_moves_each_party_by_the_balance_it_moves(
        client, kind, target, route, note_named, target_named, reversed_):
    """A note applied to a document moves the document's party's statement by exactly
    what it takes off the document, and the note's party's (or the unattributed bucket,
    for a note with no party) by what it uses of the note, whether or not the note or
    the document names a party, and again when the application is undone out of a
    locked period. The statements plus the unattributed bucket stay the control account."""
    tok = await _reg(client)
    party = await _contact(client, tok, ctype="customer" if target == "invoice" else "vendor")
    doc = await _issued(client, tok, target, 100.0, party if target_named else None, "2026-01-05")
    note = await _issued(client, tok, kind, 30.0, party if note_named else None, "2026-01-06")
    sign = 1 if target == "invoice" else -1  # a customer owes positive, a supplier is owed negative

    async def closing(contact_id: str) -> Decimal:
        r = await client.get(f"/accounting/soa/{contact_id}", headers=_h(tok))
        assert r.status_code == 200, r.text
        return Decimal(r.json()["closing_balance"])

    async def unattributed() -> Decimal:
        """The control account's lines no party resolves for, debits positive."""
        r = await client.get(f"/accounting/ledger/{'1120' if target == 'invoice' else '2110'}",
                             headers=_h(tok), params={"contact_id": ""})
        assert r.status_code == 200, r.text
        return sum(Decimal(line["debit"]) - Decimal(line["credit"]) for line in r.json()["lines"])

    before = (await closing(party), await unattributed())
    r = await client.post(f"/docs/{note}/{route}", headers=_h(tok),
                          json={"target_doc_id": doc, "amount": 30.0, "date": "2026-01-10"})
    assert r.status_code == 200, r.text
    expected = {party: 0.0, "": 0.0}
    expected[party if target_named else ""] -= sign * 30.0
    expected[party if note_named else ""] += sign * 30.0
    if reversed_:
        r = await client.post("/accounting/period-lock", headers=_h(tok), json={"lock_date": "2026-01-31"})
        assert r.status_code == 200, r.text
        index = next(p["index"] for p in (await client.get(f"/docs/{doc}", headers=_h(tok))).json()["payments"]
                     if p.get("source_doc_id") == note)
        r = await client.post(f"/docs/{doc}/void-payment", headers=_h(tok),
                              json={"payment_index": index, "refund_date": "2026-02-10"})
        assert r.status_code == 200, r.text
        expected = {party: 0.0, "": 0.0}
    after = (await closing(party), await unattributed())
    assert after[0] - before[0] == expected[party], (after, before)
    assert after[1] - before[1] == expected[""], (after, before)


@pytest.mark.asyncio
async def test_journal_filters_by_account_amount_status_and_type(client):
    tok = await _reg(client)
    seeded = {e["je_id"] for e in (await _journal(client, tok, date_from="2026-01-01"))["entries"]}
    sale, bank = await _two_entries(client, tok)
    invoice = await _invoice(client, tok, total=300.0)
    assert (await client.post(f"/docs/{invoice}/finalize", headers=_h(tok))).status_code == 200
    assert (await client.post(f"/accounting/journal-entries/{bank}/void", headers=_h(tok),
                              json={"reason": "entered twice"})).status_code == 200

    async def ids(**params):
        data = await _journal(client, tok, date_from="2026-01-01", **params)
        assert data["filtered"] is True
        return {e["je_id"] for e in data["entries"]} - seeded

    everything = {e["je_id"] for e in (await _journal(client, tok, date_from="2026-01-01"))["entries"]} - seeded
    posted_by_invoice = everything - {sale, bank}
    assert posted_by_invoice
    assert await ids(account="2110") == {bank}
    assert await ids(status="voided") == {bank}
    assert await ids(status="posted") == everything - {bank}
    assert await ids(doc_type="manual") == {sale, bank}
    assert await ids(doc_type="invoice") == posted_by_invoice
    assert await ids(doc_type="bill") == set()
    assert await ids(min_amount="100") == posted_by_invoice
    assert await ids(max_amount="30") == {bank}
    assert await ids(min_amount="25", max_amount="40") == {sale, bank}
    # Amounts measure the chosen account's postings, and every filter narrows the others.
    assert await ids(account="1120", min_amount="100") == posted_by_invoice
    assert await ids(account="1120", max_amount="100") == {sale}
    assert await ids(q="retainer", doc_type="manual", status="posted", account="4100",
                     min_amount="40", max_amount="40") == {sale}
    extended = await client.get("/accounting/extended-journal", headers=_h(tok), params={"account": "2110"})
    assert [e["je_id"] for e in extended.json()["entries"]] == [bank]


@pytest.mark.asyncio
@pytest.mark.parametrize("params,key", [
    ({"min_amount": "abc"}, "acct.err_filter_amount"),
    ({"max_amount": "-5"}, "acct.err_filter_amount"),
    ({"min_amount": "10", "max_amount": "5"}, "acct.err_filter_amount_range"),
])
async def test_journal_refuses_an_amount_it_cannot_read(client, params, key):
    tok = await _reg(client)
    r = await client.get("/accounting/journal", headers=_h(tok), params=params)
    assert r.status_code == 422
    field = t("acct.filter_max_amount" if "max_amount" in params and len(params) == 1 else "acct.filter_min_amount")
    assert r.json()["detail"]["message"] == t(key, field=field)
