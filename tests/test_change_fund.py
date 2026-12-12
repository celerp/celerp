# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Change fund on a posted record that came from outside: the record's own void, then the
same entries posted again with the new fund, all in one transaction and judged once over
everything the action voids or posts.

Initial conditions per test: a fresh company with the seeded chart. ``_setup`` turns funds on
with a restricted fund R (purpose Scholarships), two unrestricted funds and the restricted net
assets account. Outside records come in through the document and journal imports (origin
``file_import``) with their fund chosen on the import; restricted money is put on R by a gift
journal emitted directly.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
import bank_statement_helpers as B
from income_books import _issued, _issued_import, _item, _line, _standing
from test_copied_lines_precision import _stored_before
from test_fund_movement_posting import _held, _set_role
from test_fund_movements import _emit, _setup
from test_outside_lines import _doc

pytestmark = pytest.mark.asyncio

REASON = "Charged to the wrong grant"


def _key(r) -> str:
    return r.json()["detail"]["message_key"]


async def _state(session, auth, entity_id) -> dict | None:
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": entity_id})
    return row.state if row is not None else None


async def _version(session, auth, entity_id) -> int:
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": entity_id})
    return row.version


async def _outside_invoice(client, auth, fund: str, amounts=(40, 60)) -> str:
    """An open invoice brought in by the document import, every line on ``fund``; it posts on import."""
    items = [await _item(client, auth, f"Outside {n}") for n in range(len(amounts))]
    doc = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [_issued_import(doc, [_line(i, f"Outside {n}", a) for n, (i, a) in enumerate(zip(items, amounts))])],
        "fund_choices": {"records": {doc: fund}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    return doc


async def _outside_journal(client, auth, lines: list[tuple[str, float, float] | dict], fund: str, ts="2026-03-01") -> str:
    """A posted journal brought in by the journal import, every line (account, debit, credit,
    or the line itself) on ``fund``."""
    je = f"je:{uuid.uuid4()}"
    r = await client.post("/accounting/import/batch", headers=auth["headers"], json={
        "records": [{"entity_id": je, "event_type": "acc.journal_entry.created", "source": "csv",
                     "idempotency_key": uuid.uuid4().hex,
                     "data": {"status": "posted", "ts": ts, "memo": "Filed",
                              "entries": [ln if isinstance(ln, dict) else dict(zip(("account", "debit", "credit"), ln))
                                          for ln in lines]}}],
        "fund_choices": {"all": fund}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    return je


async def _change_doc(client, session, auth, doc, *, version=None, request_key=None, reason=REASON, **choices):
    if version is None:
        version = (await _doc(client, auth, doc))["version"]
    return await client.post(f"/docs/{doc}/change-fund", headers=auth["headers"], json={
        "expected_version": version, "request_key": uuid.uuid4().hex if request_key is None else request_key, "reason": reason, **choices})


async def _change_journal(client, session, auth, je, *, version=None, request_key=None, reason=REASON, **choices):
    if version is None:
        version = await _version(session, auth, je)
    return await client.post(f"/accounting/journal/{je}/change-fund", headers=auth["headers"], json={
        "expected_version": version, "request_key": uuid.uuid4().hex if request_key is None else request_key, "reason": reason, **choices})


def _shape(entries: list[dict]) -> list[tuple]:
    """Accounts and amounts, order free, fund ignored."""
    return sorted((e["account"], float(e.get("debit") or 0), float(e.get("credit") or 0)) for e in entries)


def _funds_of(entries: list[dict]) -> set:
    return {e.get("fund_id") for e in entries}


async def _ledger(session, auth, entity_prefix: str) -> list[LedgerEntry]:
    session.expire_all()
    return list((await session.scalars(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"],
        LedgerEntry.entity_id.startswith(entity_prefix, autoescape=True)).order_by(LedgerEntry.id))).all())


# ── the action ─────────────────────────────────────────────────────────────────────────

async def test_change_fund_voids_and_reposts_in_one_transaction(client, session, auth, monkeypatch):
    """An outside invoice on R changed to Unrestricted: its entry is voided in one numbered
    batch and posted again at the restore id on the same date, accounts and amounts the same,
    only the fund changed; the change is recorded with its reason; changing back restores R;
    a failure after the void rolls the whole change back."""
    f = await _setup(client, auth)
    doc = await _outside_invoice(client, auth, f["R"])
    original = await _state(session, auth, f"je:auto:{doc}:fin")
    assert _funds_of(original["entries"]) == {f["R"]}

    r = await _change_doc(client, session, auth, doc, document="unrestricted")
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, f"je:auto:{doc}:fin"))["status"] == "void"
    copy = await _state(session, auth, f"je:auto:{doc}:fin:unvoid:1")
    assert copy["status"] == "posted" and copy["ts"] == original["ts"]
    assert _shape(copy["entries"]) == _shape(original["entries"]) and _funds_of(copy["entries"]) == {None}
    voids = [e for e in await _ledger(session, auth, f"je:auto:{doc}:fin")
             if e.event_type == "acc.journal_entry.voided"]
    assert [(e.metadata_["trigger"], e.metadata_["void_batch"], e.data["replaced_by"]) for e in voids] == [
        ("fund_change", 1, f"je:auto:{doc}:fin:unvoid:1")]
    changed = [e for e in await _ledger(session, auth, doc) if e.event_type == "doc.fund_changed"]
    assert len(changed) == 1 and changed[0].data["reason"] == REASON
    assert (await _doc(client, auth, doc))["fund_choice"] == "unrestricted"

    r = await _change_doc(client, session, auth, doc, document=f["R"], reason="Back to the grant")
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, f"je:auto:{doc}:fin:unvoid:1"))["status"] == "void"
    back = await _state(session, auth, f"je:auto:{doc}:fin:unvoid:2")
    assert _funds_of(back["entries"]) == {f["R"]} and _shape(back["entries"]) == _shape(original["entries"])

    # A failure after the void keeps the live entry posted and writes nothing.
    import celerp.services.auto_je as auto_je

    async def _boom(*_a, **_k):
        raise RuntimeError("injected after the void")

    monkeypatch.setattr(auto_je, "repost_record_postings", _boom)
    before = len(await _ledger(session, auth, f"je:auto:{doc}:"))
    with pytest.raises(RuntimeError):
        await _change_doc(client, session, auth, doc, document="unrestricted")
    await session.rollback()
    assert (await _state(session, auth, f"je:auto:{doc}:fin:unvoid:2"))["status"] == "posted"
    assert len(await _ledger(session, auth, f"je:auto:{doc}:")) == before


async def test_change_fund_refusals_isolated(client, session, auth):
    """Each refusal in check order writes nothing; its twin changes the fund."""
    f = await _setup(client, auth)
    doc = await _outside_invoice(client, auth, f["R"])
    fin = f"je:auto:{doc}:fin"

    async def untouched():
        assert (await _state(session, auth, fin))["status"] == "posted"
        assert await _state(session, auth, f"{fin}:unvoid:1") is None

    r = await _change_doc(client, session, auth, doc, request_key="", document="unrestricted")
    assert r.status_code == 422, r.text
    await untouched()
    r = await _change_doc(client, session, auth, doc, reason=" ", document="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_reason_missing", r.text
    await untouched()
    r = await _change_doc(client, session, auth, doc, version=0, document="unrestricted")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale_version", r.text
    await untouched()
    r = await _change_doc(client, session, auth, doc, document="fund:none")
    assert r.status_code == 422 and _key(r) == "posting.fund.document_choice_missing", r.text
    await untouched()

    # Not outside: a local invoice; not posted: an outside draft.
    item = await _item(client, auth, "Local")
    local = (await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "line_items": [_line(item, "Local", 10)],
        "total": 10})).json()["id"]
    r = await _change_doc(client, session, auth, local, document="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_not_outside", r.text

    # Settled: a payment stands against it.
    paid = await _outside_invoice(client, auth, f["R"])
    pay = await client.post(f"/docs/{paid}/payment", headers=auth["headers"], json={
        "amount": 30, "payment_date": "2026-03-02", "bank_account": "1111", "idempotency_key": uuid.uuid4().hex})
    assert pay.status_code == 200, pay.text
    r = await _change_doc(client, session, auth, paid, document="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_settled", r.text
    assert (await _state(session, auth, f"je:auto:{paid}:fin"))["status"] == "posted"
    # Settled: a credit note credits it (its revenue taken back on the invoice's cells), not applied.
    credited = await _outside_invoice(client, auth, f["R"])
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 30)], original_doc_id=credited)
    r = await _change_doc(client, session, auth, credited, document="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_settled", r.text
    assert (await _state(session, auth, f"je:auto:{credited}:fin"))["status"] == "posted"

    # Closed period of the entry.
    lock = await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": "2026-01-31"})
    assert lock.status_code == 200, lock.text
    r = await _change_doc(client, session, auth, doc, document="unrestricted")
    assert r.status_code == 422, r.text
    await untouched()
    await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": None})

    # Permission: an operator has no manage_accounting.
    await _set_role(session, auth, "operator")
    r = await _change_doc(client, session, auth, doc, document="unrestricted")
    assert r.status_code == 403, r.text
    await untouched()
    await _set_role(session, auth, "admin")

    r = await _change_doc(client, session, auth, doc, document="unrestricted")
    assert r.status_code == 200, r.text

    # Funds off: the route refuses before anything else.
    off = await client.put("/accounting/funds/setting", headers=auth["headers"], json={"enabled": False})
    if off.status_code == 200:
        r = await _change_doc(client, session, auth, doc, document=f["R"])
        assert r.status_code == 422 and _key(r) == "fund.not_enabled", r.text


@pytest.mark.parametrize("kind", ["document", "journal"])
async def test_change_fund_that_moves_nothing_refused(client, session, auth, kind):
    """A Change fund whose repost would put every entry back on the funds it had is refused,
    naming why, with nothing written: an invoice whose lines each carry their own fund (as Set
    all and a connection's standing default leave them) changed only in its document fund, and
    a journal changed to the fund it is on. Changing the lines moves it."""
    f = await _setup(client, auth)
    if kind == "document":
        items = [await _item(client, auth, f"Outside {n}") for n in range(2)]
        record = f"doc:IMP-{uuid.uuid4().hex[:8]}"
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={
            "records": [_issued_import(record, [_line(i, f"Outside {n}", 50) for n, i in enumerate(items)])],
            "fund_choices": {"lines": {f"{record}:1": f["R"], f"{record}:2": f["R"]}}})
        assert r.status_code == 200 and r.json()["created"] == 1, r.text
        entry = f"je:auto:{record}:fin"
        change = lambda **kw: _change_doc(client, session, auth, record, **kw)  # noqa: E731
        lines = {li["line_id"]: "unrestricted" for li in (await _doc(client, auth, record))["line_items"]}
        moves = {"lines": lines}
    else:
        record = entry = await _outside_journal(client, auth, [("1111", 50.0, 0.0), ("4100", 0.0, 50.0)], f["R"])
        change = lambda **kw: _change_journal(client, session, auth, record, **kw)  # noqa: E731
        moves = {"all": "unrestricted"}
    before = await _state(session, auth, record)
    r = await change(**({"document": "unrestricted"} if kind == "document" else {"all": f["R"]}))
    assert r.status_code == 422 and _key(r) == "posting.fund.change_moves_nothing", r.text
    assert (await _state(session, auth, entry))["status"] == "posted"
    assert await _state(session, auth, record) == before
    r = await change(**moves)
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, entry))["status"] == "void"


async def test_change_fund_concurrent_and_repeat_safe(client, session, auth):
    """A second change from the same copy is refused stale; a repeat of the first request key,
    carrying the now old version, answers with the first result and writes nothing more."""
    f = await _setup(client, auth)
    doc = await _outside_invoice(client, auth, f["R"])
    version = (await _doc(client, auth, doc))["version"]
    key = uuid.uuid4().hex
    first = await _change_doc(client, session, auth, doc, version=version, request_key=key, document="unrestricted")
    assert first.status_code == 200, first.text
    other = await _change_doc(client, session, auth, doc, version=version, document=f["U1"])
    assert other.status_code == 409 and other.json()["detail"]["code"] == "stale_version", other.text
    count = len(await _ledger(session, auth, f"je:auto:{doc}:"))
    again = await _change_doc(client, session, auth, doc, version=version, request_key=key, document="unrestricted")
    assert again.status_code == 200 and again.json() == first.json(), again.text
    assert len(await _ledger(session, auth, f"je:auto:{doc}:")) == count
    assert await _state(session, auth, f"je:auto:{doc}:fin:unvoid:2") is None


# ── the fund rule over the whole action ───────────────────────────────────────────────

async def test_change_fund_cost_onto_restricted_posts(client, session, auth):
    """A manager moves an outside cost onto R while R holds enough: posts, R's bank down 300
    and the unrestricted group's up 300 (from -300 to 0). Onto R holding 100: refused by the balance rule.
    Back to Unrestricted (R only gains): posts with manage_accounting alone."""
    f = await _setup(client, auth)
    await _emit(session, auth, [("1111", 1000, 0, f["R"]), ("4100", 0, 1000, f["R"])])
    await session.commit()
    je = await _outside_journal(client, auth, [("6200", 300, 0), ("1111", 0, 300)], "unrestricted")
    await _set_role(session, auth, "manager")
    r = await _change_journal(client, session, auth, je, all=f["R"])
    assert r.status_code == 200, r.text
    assert await _held(session, auth, f["R"]) == Decimal(700) and await _held(session, auth, None) == Decimal(0)
    assert _funds_of((await _state(session, auth, f"{je}:fund:1"))["entries"]) == {f["R"]}

    poor = await _outside_journal(client, auth, [("6200", 800, 0), ("1111", 0, 800)], "unrestricted")
    r = await _change_journal(client, session, auth, poor, all=f["R"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_exceeds_balance", r.text
    assert (await _state(session, auth, poor))["status"] == "posted"

    r = await _change_journal(client, session, auth, f"{je}:fund:1", all="unrestricted")
    assert r.status_code == 200, r.text
    assert await _held(session, auth, f["R"]) == Decimal(1000)


async def test_change_fund_judged_once_over_the_action(client, session, auth):
    """(d) An outside gift on R moved to Unrestricted while R holds 40 on the bank is refused by
    the balance rule; with the balance it posts. Moving it to another restricted fund needs
    Reallocate restricted funds and the same purpose."""
    f = await _setup(client, auth)
    other = (await client.post("/accounting/funds", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "name": "Library roof", "restricted": True, "purpose": "Roof"})).json()["id"]
    same = (await client.post("/accounting/funds", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "name": "Scholarships two", "restricted": True,
        "purpose": "Scholarships"})).json()["id"]
    gift = await _outside_journal(client, auth, [("1111", 100, 0), ("4100", 0, 100)], f["R"])
    await _emit(session, auth, [("6200", 60, 0, f["R"]), ("1111", 0, 60, f["R"])])
    await session.commit()
    assert await _held(session, auth, f["R"]) == Decimal(40)

    r = await _change_journal(client, session, auth, gift, all="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_exceeds_balance", r.text
    assert (await _state(session, auth, gift))["status"] == "posted"

    await _emit(session, auth, [("1111", 500, 0, f["R"]), ("4100", 0, 500, f["R"])])
    await session.commit()
    await _set_role(session, auth, "manager")
    r = await _change_journal(client, session, auth, gift, all=other)
    assert r.status_code == 422 and _key(r) == "posting.fund.change_needs_reallocation", r.text
    r = await _change_journal(client, session, auth, gift, all=same)
    assert r.status_code == 422 and _key(r) == "posting.fund.change_needs_reallocation", r.text
    await _set_role(session, auth, "admin")
    r = await _change_journal(client, session, auth, gift, all=other)
    assert r.status_code == 422 and _key(r) == "posting.fund.change_needs_reallocation", r.text
    r = await _change_journal(client, session, auth, gift, all=same)
    assert r.status_code == 200, r.text
    changed = [e for e in await _ledger(session, auth, gift) if e.event_type == "acc.journal_entry.fund_changed"]
    assert changed[-1].data["authorized_by"] == str(auth["user_id"])

    r = await _change_journal(client, session, auth, f"{gift}:fund:1", all="unrestricted")
    assert r.status_code == 200, r.text
    assert await _held(session, auth, None) == Decimal(100)


async def test_change_fund_balance_rule_counts_every_account_the_fund_holds(client, session, auth):
    """A sender's holdings are measured over every account it holds, not only the accounts the
    change touches: R's gift of 100 in the bank, with 70 of purpose spending still owed on a
    liability account, holds 30, so moving the gift to Unrestricted is refused; once a second
    gift covers it, the move posts."""
    f = await _setup(client, auth)
    gift = await _outside_journal(client, auth, [("1111", 100, 0), ("4100", 0, 100)], f["R"])
    await _emit(session, auth, [("6200", 70, 0, f["R"]), ("2210", 0, 70, f["R"])])
    await session.commit()
    r = await _change_journal(client, session, auth, gift, all="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_exceeds_balance", r.text
    assert r.json()["detail"]["params"]["available"] == "30.00"
    assert (await _state(session, auth, gift))["status"] == "posted"
    await _emit(session, auth, [("1111", 70, 0, f["R"]), ("4100", 0, 70, f["R"])])
    await session.commit()
    r = await _change_journal(client, session, auth, gift, all="unrestricted")
    assert r.status_code == 200, r.text


async def test_fund_change_action_counts_every_journal_event(client, session, auth):
    """A journal event emitted directly inside the action is counted: moving R's gift to a
    restricted fund of another purpose is refused on leaving the action. A relabel or a
    dependents call with no open action raises; another session's event is not in the list."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from celerp.events.engine import emit_event
    from celerp.services import doc_posting_dependents
    from celerp.services.auto_je import repost_record_postings
    from celerp.services.journal_accounts import RestrictedFundMovement, fund_change_action

    f = await _setup(client, auth)
    roof = (await client.post("/accounting/funds", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "name": "Library roof", "restricted": True, "purpose": "Roof"})).json()["id"]
    gift = await _emit(session, auth, [("1111", 100, 0, f["R"]), ("4100", 0, 100, f["R"])])
    await session.commit()
    cid, uid = auth["company_id"], auth["user_id"]

    with pytest.raises(RestrictedFundMovement) as refused:
        async with fund_change_action(session, cid, uid) as action:
            await emit_event(session, company_id=cid, entity_id=gift, entity_type="journal_entry",
                             event_type="acc.journal_entry.voided", data={"reason": "moved", "ts": "2026-03-01"},
                             actor_id=uid, location_id=None, source="test", idempotency_key=f"t:{gift}:v")
            await emit_event(session, company_id=cid, entity_id=f"{gift}:moved", entity_type="journal_entry",
                             event_type="acc.journal_entry.created",
                             data={"memo": "moved", "ts": "2026-03-01", "je_type": "manual", "status": "posted",
                                   "entries": [{"account": "1111", "debit": 100, "credit": 0, "fund_id": roof},
                                               {"account": "4100", "debit": 0, "credit": 100, "fund_id": roof}]},
                             actor_id=uid, location_id=None, source="test", idempotency_key=f"t:{gift}:c")
            other = async_sessionmaker(bind=session.bind, class_=AsyncSession,
                                       join_transaction_mode="create_savepoint")()
            assert other.info.get(type(action).__name__) is None
            await other.close()
            assert [eid for eid, _ in action.events] == [gift, f"{gift}:moved"]
    assert refused.value.detail["message_key"] == "posting.fund.change_needs_reallocation"
    await session.rollback()
    assert (await _state(session, auth, gift))["status"] == "posted"
    assert await _state(session, auth, f"{gift}:moved") is None

    with pytest.raises(RuntimeError):
        await repost_record_postings(session, company_id=cid, user_id=uid, doc_id="doc:none", batch=1,
                                     relabel=lambda entries: entries, trigger="fund_change")
    with pytest.raises(RuntimeError):
        await doc_posting_dependents.move(session, company_id=cid, user_id=uid, doc_id="doc:none",
                                          relabel=lambda entries: entries)


async def test_commit_inside_fund_change_action_refused(client, session, auth):
    """A commit inside the open action raises and nothing it wrote is kept; a savepoint still
    releases; after the action closes the caller's commit succeeds."""
    from celerp.events.engine import emit_event
    from celerp.services.journal_accounts import fund_change_action

    f = await _setup(client, auth)
    cid, uid = auth["company_id"], auth["user_id"]
    gift = await _emit(session, auth, [("1111", 100, 0, None), ("4100", 0, 100, None)])
    await session.commit()
    with pytest.raises(RuntimeError):
        async with fund_change_action(session, cid, uid):
            await emit_event(session, company_id=cid, entity_id=gift, entity_type="journal_entry",
                             event_type="acc.journal_entry.voided", data={"reason": "x", "ts": "2026-03-01"},
                             actor_id=uid, location_id=None, source="test", idempotency_key=f"t:{gift}:v")
            async with session.begin_nested():
                pass
            await _outer_commit(session)
    await session.rollback()
    assert (await _state(session, auth, gift))["status"] == "posted"

    async with fund_change_action(session, cid, uid):
        async with session.begin_nested():
            pass
    await session.commit()
    assert f["R"]


async def _outer_commit(session):
    """The commit a misbehaving step would run: the outer transaction's own."""
    await session.commit()


async def test_change_fund_outside_journal(client, session, auth):
    """An imported journal: Change fund voids it, writing replaced_by, and posts {je_id}:fund:1
    keeping origin; a manual journal is refused with the void-or-reverse message."""
    f = await _setup(client, auth)
    je = await _outside_journal(client, auth, [("1111", 50, 0), ("4100", 0, 50)], "unrestricted")
    journal = (await client.get("/accounting/journal", headers=auth["headers"])).json()["entries"]
    assert next(e for e in journal if e["je_id"] == je)["origin"] == "file_import"
    lines = await client.get(f"/accounting/journal/{je}/funds", headers=auth["headers"])
    assert lines.status_code == 200, lines.text
    assert lines.json()["version"] == await _version(session, auth, je)
    assert [(n["n"], n["account"], n["debit"], n["credit"], n["fund"]) for n in lines.json()["lines"]] == [
        (1, "1111", 50.0, 0.0, "unrestricted"), (2, "4100", 0.0, 50.0, "unrestricted")]
    r = await _change_journal(client, session, auth, je, all=f["U1"])
    assert r.status_code == 200, r.text
    moved = (await client.get(f"/accounting/journal/{je}:fund:1/funds", headers=auth["headers"])).json()
    assert {n["fund"] for n in moved["lines"]} == {f["U1"]}
    voided = await _state(session, auth, je)
    copy = await _state(session, auth, f"{je}:fund:1")
    assert voided["status"] == "void" and copy["status"] == "posted"
    assert copy.get("origin") == "file_import" and _funds_of(copy["entries"]) == {f["U1"]}
    voids = [e for e in await _ledger(session, auth, je) if e.event_type == "acc.journal_entry.voided"
             and e.entity_id == je]
    assert voids[-1].data["replaced_by"] == f"{je}:fund:1"

    manual = await _emit(session, auth, [("1111", 20, 0, None), ("4100", 0, 20, None)])
    await session.commit()
    r = await _change_journal(client, session, auth, manual, all=f["U1"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_not_outside", r.text


async def test_change_fund_backing_line_refused(client, session, auth):
    """An outside unrestricted cost backing a standing release cannot move onto R until the
    release is reversed."""
    f = await _setup(client, auth)
    await _emit(session, auth, [("1111", 500, 0, f["R"]), ("4100", 0, 500, f["R"])])
    await _emit(session, auth, [("1111", 500, 0, None), ("4100", 0, 500, None)])
    await session.commit()
    cost = await _outside_journal(client, auth, [("6200", 60, 0), ("1111", 0, 60)], "unrestricted")
    release = await client.post("/accounting/funds/release", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "date": "2026-03-02", "reason": "Board minute 12", "fund": f["R"],
        "to_fund": None, "backing": [{"je_id": cost, "line_index": 0, "amount": "60"}]})
    assert release.status_code == 200, release.text
    r = await _change_journal(client, session, auth, cost, all=f["R"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_backing", r.text
    back = await client.post(f"/accounting/funds/movements/{release.json()['je_id']}/reverse", headers=auth["headers"],
                             json={"date": "2026-03-02", "reason": "Wrong bill"})
    assert back.status_code == 200, back.text
    r = await _change_journal(client, session, auth, cost, all=f["R"])
    assert r.status_code == 200, r.text


async def test_change_fund_backing_entry_refused_on_every_hop(client, session, auth):
    """Change fund reposts an entry with its lines regrouped, so a release could not follow its
    backing line to the copy: a change of an entry backing a standing release is refused
    whatever fund it names, so a first move to a board-designated fund cannot open the way to
    a second one onto R that the release would never see."""
    f = await _setup(client, auth)
    await _emit(session, auth, [("1111", 500, 0, f["R"]), ("4100", 0, 500, f["R"])])
    await _emit(session, auth, [("1111", 500, 0, None), ("4100", 0, 500, None)])
    await session.commit()
    cost = await _outside_journal(client, auth, [("6200", 60, 0), ("1111", 0, 60)], "unrestricted")
    release = await client.post("/accounting/funds/release", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "date": "2026-03-02", "reason": "Board minute 12", "fund": f["R"],
        "to_fund": None, "backing": [{"je_id": cost, "line_index": 0, "amount": "60"}]})
    assert release.status_code == 200, release.text
    first = await _change_journal(client, session, auth, cost, all=f["U1"])
    second = await _change_journal(client, session, auth, (await _state(session, auth, cost)).get("replaced_by") or cost,
                                   all=f["R"])
    assert first.status_code == 422 and _key(first) == "posting.fund.change_backing", first.text
    assert second.status_code == 422 and _key(second) == "posting.fund.change_backing", second.text
    assert (await _state(session, auth, cost))["status"] == "posted"


# ── the source void stays as it is ─────────────────────────────────────────────────────

@pytest.mark.parametrize("funds", [True, False])
async def test_source_void_unchanged_in_every_company(client, session, auth, funds):
    """Voiding then unvoiding an invoice writes the events the void and unvoid always wrote:
    one batch-numbered void per live recognition entry with its key and metadata, then the
    restore at {root}:unvoid:1 copying the voided lines; a second cycle numbers batch 2."""
    if funds:
        await _setup(client, auth)
    item = await _item(client, auth, "Golden")
    doc = (await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "line_items": [_line(item, "Golden", 25)],
        "total": 25})).json()["id"]
    from test_credit_note_settlement_owned import _post

    assert (await _post(client, auth, f"/docs/{doc}/finalize")).status_code == 200
    original = await _state(session, auth, f"je:auto:{doc}:fin")
    for cycle in (1, 2):
        assert (await _post(client, auth, f"/docs/{doc}/void", {"reason": "golden"})).status_code == 200
        assert (await _post(client, auth, f"/docs/{doc}/unvoid")).status_code == 200
        events = [(e.entity_id.removeprefix(f"je:auto:{doc}:"), e.event_type, e.idempotency_key,
                   {k: v for k, v in (e.metadata_ or {}).items() if k in ("trigger", "doc_id", "void_batch")})
                  for e in await _ledger(session, auth, f"je:auto:{doc}:")
                  if e.event_type == "acc.journal_entry.voided"]
        live = "fin" if cycle == 1 else "fin:unvoid:1"
        assert events[-1] == (live, "acc.journal_entry.voided", f"je:{doc}:voided:{cycle}:{live}:void",
                              {"trigger": "doc.voided", "doc_id": doc, "void_batch": cycle}), events
        assert "replaced_by" not in (await _ledger(session, auth, f"je:auto:{doc}:{live}"))[-1].data
        restored = await _state(session, auth, f"je:auto:{doc}:fin:unvoid:{cycle}")
        assert restored["status"] == "posted" and _shape(restored["entries"]) == _shape(original["entries"])


# ── what undoes a changed record ───────────────────────────────────────────────────────


async def _outside_bill(client, auth, fund: str, amount=30) -> str:
    """An open bill for supplies brought in by the document import on ``fund``; it posts on import."""
    doc = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    record = _issued_import(doc, [{**_line(None, "Supplies", amount), "receive_as": "expense"}])
    record["data"].update(doc_type="bill", contact_id="supplier:1")
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: fund}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    return doc


@pytest.mark.parametrize("kind", ["invoice", "bill"])
async def test_change_fund_then_undo_leaves_every_fund_zero(client, session, auth, kind):
    """Post, Change fund, then the source void: the record's own entries leave every fund at
    zero on every account they touch, the copy voided with them; unvoid restores the changed
    fund, not the one the record was posted on."""
    from test_credit_note_settlement_owned import _post

    f = await _setup(client, auth)
    if kind == "invoice":
        doc, before, after = await _outside_invoice(client, auth, f["R"]), f["R"], None
        r = await _change_doc(client, session, auth, doc, document="unrestricted")
    else:
        doc, before, after = await _outside_bill(client, auth, "unrestricted"), None, f["U1"]
        r = await _change_doc(client, session, auth, doc, document=f["U1"])
    assert r.status_code == 200, r.text
    prefix = f"je:auto:{doc}:"
    changed = await _standing(session, auth, prefix)
    assert changed and {fund for fund, _ in changed} == {after}, changed
    assert before not in {fund for fund, _ in changed}

    assert (await _post(client, auth, f"/docs/{doc}/void", {"reason": "Raised in error"})).status_code == 200
    assert await _standing(session, auth, prefix) == {}
    assert (await _post(client, auth, f"/docs/{doc}/unvoid")).status_code == 200
    assert await _standing(session, auth, prefix) == changed

    # The import run again over the posted record is refused as an edit, so the copy stands;
    # reverting to draft voids the live copy, and finalizing again posts the changed fund.
    record = _issued_import(doc, [_line(None, "Supplies", 45)])
    record["data"]["doc_type"] = kind
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={"records": [record], "upsert": True})
    assert r.status_code == 200 and r.json()["updated"] == 0 and r.json()["errors"], r.text
    assert await _standing(session, auth, prefix) == changed
    assert (await _post(client, auth, f"/docs/{doc}/revert-to-draft")).status_code == 200
    assert await _standing(session, auth, prefix) == {}
    assert (await _post(client, auth, f"/docs/{doc}/finalize")).status_code == 200
    assert await _standing(session, auth, prefix) == changed


async def test_change_fund_opening_held_document_refused(client, session, auth):
    """A purchase order imported into books whose opening balances hold it, billed since:
    Change fund is refused with the opening-balance message, nothing written; a document the
    opening balances do not hold changes."""
    from test_cost_restatement import _item as _lot_item
    from test_credit_note_settlement_owned import _post
    from test_imported_document_cutover import _import
    from test_outside_lines import _choose
    from test_receipt_accounting import _OPENING

    f = await _setup(client, auth)
    lot = await _lot_item(client, auth, _OPENING, qty=10)
    po = await _import(client, auth, lot, qty=10, received=4)
    r = await _post(client, auth, f"/docs/{po}/finalize")
    if r.status_code == 409 and _key(r) == "posting.fund.choice_needed":
        assert (await _choose(client, auth, po, document="unrestricted")).status_code == 200
        r = await _post(client, auth, f"/docs/{po}/finalize")
    assert r.status_code == 200, r.text
    held = await _standing(session, auth, f"je:auto:{po}:")
    assert held, "the bill posted what the opening balances do not hold"
    r = await _change_doc(client, session, auth, po, document=f["U1"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_opening_held", r.text
    assert await _standing(session, auth, f"je:auto:{po}:") == held

    doc = await _outside_invoice(client, auth, f["R"])
    assert (await _change_doc(client, session, auth, doc, document="unrestricted")).status_code == 200


async def test_change_fund_gates_in_check_order(client, session, auth):
    """Funds off refuses first; then a record that is not there, a change that chooses nothing,
    and an outside record that never posted are each refused naming why, and nothing moves."""
    body = {"expected_version": 1, "request_key": uuid.uuid4().hex, "reason": REASON, "document": "unrestricted"}
    r = await client.post("/docs/doc:none/change-fund", headers=auth["headers"], json=body)
    assert r.status_code == 422 and _key(r) == "fund.not_enabled", r.text

    f = await _setup(client, auth)
    r = await client.post("/docs/doc:none/change-fund", headers=auth["headers"], json=body)
    assert r.status_code == 404 and _key(r) == "documents.document_not_found", r.text
    r = await client.post("/accounting/journal/je:none/change-fund", headers=auth["headers"],
                          json={**body, "document": None, "all": "unrestricted"})
    assert r.status_code == 404 and _key(r) == "acct.err_je_not_found", r.text

    doc = await _outside_invoice(client, auth, f["R"])
    r = await _change_doc(client, session, auth, doc)
    assert r.status_code == 422 and _key(r) == "posting.fund.choice_empty", r.text
    assert (await _state(session, auth, f"je:auto:{doc}:fin"))["status"] == "posted"

    item = await _item(client, auth, "Outside draft")
    draft = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    record = _issued_import(draft, [_line(item, "Outside draft", 25)])
    record["data"].update(status="draft", import_treatment=None)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {draft: f["R"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    r = await _change_doc(client, session, auth, draft, document="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_not_posted", r.text

    je = f"je:{uuid.uuid4()}"
    r = await client.post("/accounting/import/batch", headers=auth["headers"], json={
        "records": [{"entity_id": je, "event_type": "acc.journal_entry.created", "source": "csv",
                     "idempotency_key": uuid.uuid4().hex,
                     "data": {"status": "draft", "ts": "2026-03-01", "memo": "Filed, not posted",
                              "entries": [{"account": "1111", "debit": 10, "credit": 0},
                                          {"account": "4100", "debit": 0, "credit": 10}]}}],
        "fund_choices": {"all": f["R"]}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    r = await _change_journal(client, session, auth, je, all="unrestricted")
    assert r.status_code == 422 and _key(r) == "posting.fund.change_not_posted", r.text


def _moved(entries: list[dict]) -> list[tuple]:
    """What each line moves, both representations."""
    return sorted((e["account"], e.get("fx_currency") or "", *(float(e.get(k) or 0) for k in ("debit", "credit", "fx_debit", "fx_credit")))
                  for e in entries)


async def _eur_balance(client, auth, code: str) -> float:
    return next(b for b in (await client.get("/accounting/bank-accounts", headers=auth["headers"])).json()["items"]
                if b["chart_account_code"] == code)["balance"]


@pytest.mark.parametrize("history", ["finer than a cent", "a line that moves nothing"])
async def test_change_fund_copies_an_older_outside_journal_exactly(client, session, auth, history):
    """An outside journal an older release stored (euros finer than a cent on a euro bank, or a
    line of no amount) is posted again by Change fund with every amount it holds, both
    representations, so the bank's euros do not move."""
    f = await _setup(client, auth)
    code = (await B.bank(client, auth["headers"], currency="EUR", name="Euro Bank", rate=1.1))["chart_account_code"]
    euros = {"fx_currency": "EUR", "fx_rate": 1.1, "fx_debit": 100.0}
    je = await _outside_journal(client, auth, [{"account": code, "debit": 110, "credit": 0, **euros}, ("4100", 0, 110)],
                                "unrestricted")
    fine = history == "finer than a cent"
    zero = [] if fine else [{"account": code, "debit": 0.0, "credit": 0.0, "origin": "file_import"}]
    older = await _stored_before(
        session, {"company_id": str(auth["company_id"])}, je,
        lambda e: {**e, "fx_debit": 100.004} if fine and e["account"] == code else e,
        zero)
    before = await _eur_balance(client, auth, code)
    r = await _change_journal(client, session, auth, je, all=f["U1"])
    assert r.status_code == 200, r.text
    copy = await _state(session, auth, r.json()["copies"][je])
    assert _moved(copy["entries"]) == _moved(older) and _funds_of(copy["entries"]) == {f["U1"]}
    assert await _eur_balance(client, auth, code) == before


async def test_change_fund_copies_an_older_journal_line_kept_as_two_signed_legs(client, session, auth):
    """An outside journal an older release stored with each line as two signed amounts whose net
    no stored figure keeps: Change fund posts every leg of every line again, each as stored, with
    the new fund on each."""
    from celerp.services.money import line_sides

    f = await _setup(client, auth)
    je = await _outside_journal(client, auth, [("1111", 110, 0), ("4100", 0, 110)], "unrestricted")

    def legs(e: dict) -> dict:
        side, other = ("debit", "credit") if e.get("debit") else ("credit", "debit")
        return {**e, side: 123456789012345.0, other: -0.01}

    older = await _stored_before(session, {"company_id": str(auth["company_id"])}, je, legs)
    r = await _change_journal(client, session, auth, je, all=f["U1"])
    assert r.status_code == 200, r.text
    copy = await _state(session, auth, r.json()["copies"][je])
    assert _moved(copy["entries"]) == _moved([leg for line in older for leg in line_sides(line)])
    assert len(copy["entries"]) == 4 and _funds_of(copy["entries"]) == {f["U1"]}


async def test_change_fund_copies_an_older_outside_document_leg_exactly(client, session, auth):
    """An outside invoice whose receivable leg an older release stored in euros finer than a
    cent: Change fund to one fund posts that leg again with both its amounts unchanged."""
    f = await _setup(client, auth)
    doc = await _outside_invoice(client, auth, f["U1"], amounts=(110,))
    fin = f"je:auto:{doc}:fin"
    older = await _stored_before(
        session, {"company_id": str(auth["company_id"])}, fin,
        lambda e: {**e, "fx_currency": "EUR", "fx_rate": 1.1, "fx_debit": 100.004, "fx_credit": 0.0} if e.get("debit") else e)
    r = await _change_doc(client, session, auth, doc, document=f["U2"])
    assert r.status_code == 200, r.text
    copy = await _state(session, auth, r.json()["copies"][fin])
    assert _moved(copy["entries"]) == _moved(older) and _funds_of(copy["entries"]) == {f["U2"]}
