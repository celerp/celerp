"""A person's reconciled mark on a Stripe balance move is company data naming the hand journal
entry it rests on: it survives every move of the books (the same connection, a release and
reconnect, a replace from the company's own backup, a restore as a new company), its own Undo
clears it, and a void of the hand entry lists the move again, before or after the move. A mark
with no hand entry for the listed amount is refused with its way out and changes nothing."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

_M = Path(__file__).resolve().parents[1] / "default_modules"
for _d in ("celerp-accounting", "celerp-subscriptions"):
    sys.path.insert(0, str(_M / _d / "tests"))
from company_backup_support import read, released_backup, restore, work_in  # noqa: E402
from migration_support import maker, real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import balance_txn, stripe_company, stripe_relay, sync, turned_on  # noqa: E402,F401
from test_stripe_ledger_rebuild import accounting_running  # noqa: E402,F401
from test_stripe_payouts import FEE, _setup  # noqa: E402

pytestmark = pytest.mark.asyncio
TXN = "txn_mark"
URL = f"/connectors/stripe/balance-moves/{TXN}/reconciled"
MOVES = ("same", "reconnect", "replace", "new_company")
STATES = ("marked", "voided")


async def _entry(co) -> dict | None:
    r = await sync(co, "journals")
    return next((e for e in (r.attention or []) if e["id"] == TXN), None)


async def _hand_entry(co, bank, amount: float = 90.0) -> str:
    r = await co.api.post("/accounting/journal-entries", headers=co.headers, json={
        "ts": "2026-03-05", "memo": "Stripe top-up by hand", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": bank["chart_account_code"], "debit": max(amount, 0.0), "credit": max(-amount, 0.0)},
                    {"account": "4100", "debit": max(-amount, 0.0), "credit": max(amount, 0.0)}]})
    assert r.status_code == 200, r.text
    body = r.json()
    return body.get("id") or body.get("je_id") or body.get("entity_id")


async def _into(co, cid) -> None:
    await work_in(co, cid)
    co.relay.company_id = co.cid


async def _move(co, move: str) -> None:
    if move == "reconnect":
        from celerp.connectors.ownership import release_connector_ownership
        async with maker(co.engine)() as s:
            await release_connector_ownership(s, co.cid, "stripe")
            await s.commit()
    elif move == "replace":
        body = (await read(co.api, co.tok, await released_backup(co))).json()
        r = await co.api.post("/company-backups/replace", headers=co.headers, json={
            "upload_token": body["upload_token"], "mode": "settings",
            "plan_fingerprint": body.get("plan_fingerprint"), "company_name": "Stripe Studio"})
        assert r.status_code in (200, 201), r.text[:200]
        await _into(co, r.json().get("company_id") or co.cid)
    elif move == "new_company":
        r = await restore(co.api, co.tok, await released_backup(co), mode="new_company")
        assert r.status_code == 201, r.text[:200]
        await _into(co, r.json()["company_id"])
    if move != "same":
        await turned_on(co)


async def _choose_modules(co, *names: str) -> None:
    """The company chooses its own modules, so its backup names them whatever this test
    installation's load list holds."""
    from celerp.modules.registry import set_enabled
    from celerp.services.company_lock import locked_company
    async with maker(co.engine)() as s:
        company = await locked_company(s, uuid.UUID(co.cid))
        company.settings = set_enabled(company.settings or {}, set(names))
        await s.commit()


async def _listed_topup(co, monkeypatch):
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn(TXN, 9000, FEE, kind="topup")]
    e = await _entry(co)
    assert e is not None and not e.get("reconciled"), e
    return bank, e


async def test_a_listed_move_says_accounting_is_off_while_it_is_and_is_judged_again_after(
        stripe_company, accounting_running, monkeypatch):
    from test_helpers import mark_not_running
    co = stripe_company
    _bank, listed = await _listed_topup(co, monkeypatch)
    with monkeypatch.context() as mp:
        mark_not_running(mp, "celerp-accounting")
        off = await _entry(co)
    assert off is not None and off["reason"]["message_key"] == "connectors.stripe_accounting_off", off
    assert off["missing"] == listed["missing"] == 9000
    assert await _entry(co) == listed


@pytest.mark.parametrize("move", MOVES)
@pytest.mark.parametrize("state", STATES)
async def test_a_mark_moves_with_the_books_and_a_void_of_its_hand_entry_lists_the_move_again(
        stripe_company, accounting_running, monkeypatch, move, state):
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    je = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    assert (await _entry(co) or {}).get("reconciled") is True
    if state == "voided":
        r = await co.api.post(f"/accounting/journal-entries/{je}/void", headers=co.headers, json={"reason": "t"})
        assert r.status_code == 200, r.text[:200]
        e = await _entry(co)
        assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e
    await _move(co, move)
    e = await _entry(co)
    if state == "voided":
        assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e
        return
    assert e is not None and e.get("reconciled") is True and e["missing"] == 9000, e
    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    e = await _entry(co)
    assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e


async def _stored(co) -> dict:
    """The record's marks as the books hold them: every mark made and not taken back, with
    how many times the record was marked or unmarked."""
    from celerp.services import reconciled_marks
    async with maker(co.engine)() as s:
        return (await reconciled_marks._states(s, uuid.UUID(str(co.cid)), "stripe"))[TXN]


async def _void(co, je: str) -> None:
    r = await co.api.post(f"/accounting/journal-entries/{je}/void", headers=co.headers, json={"reason": "t"})
    assert r.status_code == 200, r.text[:200]


async def test_undo_takes_back_the_newest_mark_that_still_counts(stripe_company, accounting_running, monkeypatch):
    """Every mark a person made can be taken back with the mark's own Undo: with two marks and
    the newer one's hand entry voided, Undo takes back the older, the one still counting, so
    nothing a person recorded by hand stays counted against the move."""
    from celerp.services import reconciled_marks
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    older = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    newer = await _hand_entry(co, bank, 10.0)
    async with maker(co.engine)() as s:
        await reconciled_marks.mark(s, uuid.UUID(str(co.cid)), "stripe", TXN, je_id=newer, missing=1000, entry=e)
        await s.commit()
    assert [m["je_id"] for m in (await _stored(co))["marks"]] == [older, newer]
    await _void(co, newer)

    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    assert [m["je_id"] for m in (await _stored(co))["marks"]] == [newer]
    e = await _entry(co)
    assert e is not None and not e.get("reconciled") and (e["missing"], e["recorded"]) == (9000, 0), e


async def test_the_fee_stays_asked_of_the_person_until_no_mark_that_counts_is_left(
        stripe_company, accounting_running, monkeypatch):
    """A mark's hand entry may hold the move's fee, so the listing's ask about the fee stays
    while any mark on the move counts, and a later fee report does not book the fee a second
    time; the Undo of the last mark that counts withdraws it."""
    from celerp.services import reconciled_marks
    from celerp.services.auto_je import fee_asked
    co = stripe_company
    cid = uuid.UUID(str(co.cid))
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [{**balance_txn(TXN, 9000, FEE, kind="topup"), "amount": 9300, "fee": 300}]
    e = await _entry(co)
    older = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    newer = await _hand_entry(co, bank, 10.0)
    async with maker(co.engine)() as s:
        await reconciled_marks.mark(s, cid, "stripe", TXN, je_id=newer, missing=1000, entry=e)
        await s.commit()

    asked = []
    for left in ([older], []):
        r = await co.api.delete(URL, headers=co.headers)
        assert r.status_code == 200, r.text[:200]
        assert [m["je_id"] for m in (await _stored(co))["marks"]] == left
        async with maker(co.engine)() as s:
            asked.append(await fee_asked(s, cid, TXN))
    assert asked == ["listing", None]


def _offers_undo(entry: dict) -> bool:
    """Whether the attention row the page draws for *entry* offers the mark's Undo."""
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors import _attention_item
    return "hx-delete" in to_xml(_attention_item("stripe", entry, "en"))


async def test_the_page_offers_undo_wherever_a_mark_that_counts_exists(stripe_company, accounting_running, monkeypatch):
    """With the newer mark's hand entry voided, the older mark still counts and its hand entry
    holds the move in the books: the next sync shows the move reconciled under the older mark
    with its Undo (it used to drop off, leaving that mark no Undo anywhere). Undo takes the
    older back and lists the move again with no Undo, and a second Undo takes nothing back."""
    from celerp.services import reconciled_marks
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    assert not _offers_undo(e)
    older = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    newer = await _hand_entry(co, bank, 10.0)
    async with maker(co.engine)() as s:
        await reconciled_marks.mark(s, uuid.UUID(str(co.cid)), "stripe", TXN, je_id=newer, missing=1000, entry=e)
        await s.commit()
    await _void(co, newer)

    listed = await _entry(co)
    assert listed is not None and listed.get("reconciled") is True and listed.get("marked") is True, listed
    assert _offers_undo(listed)
    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    assert [m["je_id"] for m in (await _stored(co))["marks"]] == [newer]
    assert not r.json()["entry"].get("marked") and not _offers_undo(r.json()["entry"])
    again = await _entry(co)
    assert again is not None and not again.get("reconciled") and not again.get("marked"), again
    assert again["missing"] == 9000 and not _offers_undo(again)

    before = await _stored(co)
    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    assert await _stored(co) == before

async def test_undo_with_no_mark_that_counts_takes_nothing_back(stripe_company, accounting_running, monkeypatch):
    """A mark whose hand entry was voided counts for nothing already: Undo leaves it as it is."""
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    je = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    await _void(co, je)
    before = await _stored(co)

    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    assert await _stored(co) == before and [m["je_id"] for m in before["marks"]] == [je]


async def test_a_mark_with_no_hand_entry_for_the_listed_amount_is_refused_with_its_way_out(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    await _hand_entry(co, bank, 40.0)  # another amount names nothing
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 409, r.text[:200]
    detail = r.json().get("detail") or r.json()
    assert "connectors.stripe_balance_no_hand_entry" in str(detail), detail
    assert "90.00" in str(detail), detail
    e = await _entry(co)
    assert e is not None and not e.get("reconciled"), e
    await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    assert (await _entry(co) or {}).get("reconciled") is True


async def _listed_with_a_fee_notice(co, monkeypatch):
    """A 100.00 card payment booked without its 3.00 fee, which a notice asked a person to
    record: 97.00 reached Stripe, so the listing is out by the fee alone."""
    from celerp.db import SessionLocal
    from celerp.services.auto_je import ask_about_fee
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [
        {**balance_txn(TXN, 9700, FEE, kind="topup"), "amount": 10000, "fee": 300}]
    first = await _entry(co)
    assert (first["missing"], first["to_record"]) == (9700, 9700), first
    async with SessionLocal() as s:
        assert await ask_about_fee(s, co.cid, TXN, "notice") == "notice"
        await s.commit()
    told = await _entry(co)
    assert (told["missing"], told["to_record"]) == (9700, 10000), told
    return bank, first, told


async def test_a_fee_a_notice_asked_for_is_not_done_until_its_entry_is_posted(
        stripe_company, accounting_running, monkeypatch):
    """Stripe holds 97.00. With only the 100.00 recorded the books are 3.00 over, so the mark is
    refused naming the fee; with the fee recorded it is taken, and a void of either entry lists
    the move again."""
    co = stripe_company
    bank, _first, told = await _listed_with_a_fee_notice(co, monkeypatch)
    whole = await _hand_entry(co, bank, 100.0)
    r = await co.api.post(URL, headers=co.headers, json={"signature": told["signature"]})
    assert r.status_code == 409 and "stripe_balance_no_hand_entry" in r.text and "-3.00" in r.text, r.text[:300]
    assert not (await _entry(co)).get("reconciled")

    fee = await _hand_entry(co, bank, -3.0)
    for je, again in ((fee, -3.0), (whole, 100.0)):
        r = await co.api.post(URL, headers=co.headers, json={"signature": told["signature"]})
        assert r.status_code == 200, r.text
        assert (await _entry(co))["reconciled"] is True
        await _void(co, je)
        assert not (await _entry(co)).get("reconciled")
        await _hand_entry(co, bank, again)


async def test_a_mark_made_on_a_listing_that_has_changed_since_is_refused(
        stripe_company, accounting_running, monkeypatch):
    """The person saw 97.00 to record; the listing now asks for 100.00 and a 3.00 fee. What they
    decided on is not what is listed, so nothing is marked."""
    co = stripe_company
    bank, first, _told = await _listed_with_a_fee_notice(co, monkeypatch)
    await _hand_entry(co, bank, 100.0)
    await _hand_entry(co, bank, -3.0)
    r = await co.api.post(URL, headers=co.headers, json={"signature": first["signature"]})
    assert r.status_code == 409 and "stripe_balance_no_hand_entry" not in r.text, r.text[:300]
    assert not (await _entry(co)).get("reconciled")


async def test_one_hand_entry_carries_one_mark_only(stripe_company, accounting_running, monkeypatch):
    """Two moves of the same amount need two hand entries: the first mark names the only one."""
    co = stripe_company
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn(TXN, 9000, FEE, kind="topup"),
                                     balance_txn("txn_twin", 9000, FEE, kind="topup")]
    listed = {x["id"]: x for x in (await sync(co, "journals")).attention or []}
    await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": listed[TXN]["signature"]})
    assert r.status_code == 200, r.text
    r = await co.api.post("/connectors/stripe/balance-moves/txn_twin/reconciled", headers=co.headers,
                          json={"signature": listed["txn_twin"]["signature"]})
    assert r.status_code == 409 and "stripe_balance_no_hand_entry" in r.text, r.text[:200]


@pytest.mark.parametrize("move", MOVES)
async def test_a_reconciled_move_reads_the_same_and_marks_again_after_undo_wherever_the_books_go(
        stripe_company, accounting_running, monkeypatch, move):
    """A balance move shown reconciled from its mark is the same entry whether the last run
    listed it here or the books came by a reconnect or a restore: it holds what the mark's
    listing asked to be recorded, so its Undo and a new mark on the same hand entry both work."""
    co = stripe_company
    bank, listed = await _listed_topup(co, monkeypatch)
    je = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": listed["signature"]})
    assert r.status_code == 200, r.text
    await _move(co, move)
    shown = await _entry(co)
    assert shown["reconciled"] is True and set(listed) <= set(shown), sorted(set(listed) - set(shown))
    assert (shown["to_record"], shown["missing"], shown["signature"]) == (
        listed["to_record"], listed["missing"], listed["signature"])
    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text
    undone = r.json()["entry"]
    assert undone["reconciled"] is False
    r = await co.api.post(URL, headers=co.headers, json={"signature": undone["signature"]})
    assert r.status_code == 200, r.text
    assert [m["je_id"] for m in (await _stored(co))["marks"] if not m.get("undone")][-1:] == [je]


@pytest.mark.parametrize("move", MOVES)
async def test_a_payment_mark_moves_with_the_books_and_the_relay_is_not_asked_again(
        stripe_company, accounting_running, move):
    """A payment the relay refused for good that a person marked reconciled stays listed as
    marked after every move of the books, and the relay is not asked for it again until its
    Undo; after the Undo it is asked for again."""
    import httpx

    from stripe_connector_support import epoch
    co = stripe_company
    await turned_on(co)
    pid = "pi_marked"
    pay = {"id": pid, "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    co.relay.adopt_answer[pid] = httpx.Response(409, json={"detail": {"code": "adopted_elsewhere", "message": "held"}})
    [entry] = (await sync(co)).attention
    url = f"/connectors/stripe/payments/{pid}/reconciled"
    r = await co.api.post(url, headers=co.headers, json={"signature": entry["signature"]})
    assert r.status_code == 200, r.text
    asks = len(co.relay.adopted)
    await _choose_modules(co, "celerp-accounting", "celerp-contacts", "celerp-docs")
    await _move(co, move)
    marked = await sync(co)
    assert marked.ok and [(a["id"], a.get("reconciled")) for a in marked.attention] == [(pid, True)], marked.attention
    assert len(co.relay.adopted) == asks, co.relay.adopted
    r = await co.api.delete(url, headers=co.headers)
    assert r.status_code == 200 and r.json()["entry"]["reconciled"] is False, r.text
    again = await sync(co)
    assert again.ok and [(a["id"], bool(a.get("reconciled"))) for a in again.attention] == [(pid, False)]
    assert len(co.relay.adopted) == asks + 1
