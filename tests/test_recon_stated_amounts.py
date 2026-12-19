# CLASS bank-reconciliation upgrade: a reconciliation completed before the upgrade reads the
# same matched balance after it, and a line whose stated amount contradicts its books' amount
# is named on every reader of the session, never silently recounted.
"""A books-currency bank holding lines an older release stored with a foreign amount in the
bank's own currency that contradicts the books' amount (fx_currency USD, fx_debit 100, debit
110). Main counted the stated 100; the books hold 110. A completed reconciliation keeps the
balance it was completed with, whichever release completed it, and every reader of it (the
session, the history, the bank page's statements strip) flags it and names those entries with
both amounts; reopening it (an existing, undoable action) is the way to match again. A line
whose stated amount agrees with its books' amount is never flagged. Seeded over deposits,
contradicting and agreeing lines, sessions completed by either release, and a second bank an
older release left on the same ledger account (the shared-account cases)."""
from __future__ import annotations

from decimal import Decimal
import random
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from test_reconciliation_history import OPENING, admin, bank, deposit, legacy_session
from test_recon_guard import second_bank_on

pytestmark = pytest.mark.asyncio


async def _state(session, je: str, code: str, fx: float) -> None:
    """Store *je*'s line on ledger account *code* as an older release did: USD stated at *fx*."""
    from celerp.models.projections import Projection

    row = (await session.execute(select(Projection).where(Projection.entity_id == je))).scalar_one()
    entries = [dict(e) for e in row.state["entries"]]
    for e in entries:
        if e["account"] == code:
            e.update(fx_currency="USD", fx_debit=fx, fx_credit=None)
    row.state = {**row.state, "entries": entries}
    flag_modified(row, "state")
    await session.commit()


async def _readers(client, h, b: dict, sid: str) -> list[dict]:
    """The session as each of its readers shows it."""
    one = (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()
    hist = (await client.get(f"/accounting/bank-accounts/{b['id']}/reconciliations", headers=h)).json()["items"]
    strip = (await client.get(f"/accounting/reconciliation/bank/{b['id']}/groups", headers=h)).json()["statements"]
    return [one, next(i for i in hist if i["id"] == sid), next(s for s in strip if s["id"] == sid)]


@pytest.mark.parametrize("seed", range(6))
async def test_a_completed_reconciliation_keeps_its_balance_and_names_contradicting_entries(client, session, seed):
    rng = random.Random(seed)
    _, h = await admin(client)
    usd = await bank(client, h)
    if seed % 2:                                   # O6: a second bank an older release left on the same account
        await second_bank_on(client, h, usd, name="Shared Bank")
    code = usd["chart_account_code"]
    books, stated, contradicting = 0.0, 0.0, set()
    jes = []
    for n in range(rng.randint(1, 4)):
        amount = float(rng.choice([10, 110, 250]))
        je = await deposit(client, h, usd, f"2026-09-{10 + n:02d}", amount, memo=f"Deposit {n}")
        shape = rng.random()
        fx = amount
        if shape < 0.5:                            # contradicting stated amount
            fx = amount - float(rng.choice([d for d in (10, 1, 100) if d < amount]))  # a zero states nothing
            await _state(session, je, code, fx)
            contradicting.add(je)
        elif shape < 0.75:                         # stated amount agrees with the books
            await _state(session, je, code, fx)
        books, stated = books + amount, stated + fx
        jes.append(je)
    old = await legacy_session(session, usd, "2026-09-30", je_ids=jes, balance=OPENING + stated)
    new = await legacy_session(session, usd, "2026-10-31", je_ids=jes, balance=OPENING + books)

    for sid, balance in ((old, OPENING + stated), (new, OPENING + books)):
        for shown in await _readers(client, h, usd, sid):
            assert shown["needs_review"] is bool(contradicting), (seed, shown)
            assert {e["je_id"] for e in shown["stated_entries"]} == contradicting, (seed, shown)
            for e in shown["stated_entries"]:
                assert e["stated_amount"] != e["amount"], e
        one = (await _readers(client, h, usd, sid))[0]
        assert (Decimal(one["matched_balance"]), Decimal(one["difference"])) == (balance, 0), (seed, sid == old, one)


async def test_the_review_note_names_each_contradicting_entry_with_both_amounts(client, session):
    """The warning on the history and the bank page names the entry, its stated amount and its
    books' amount; reopening the session is the undoable way to match again."""
    from ui.components.bank_groups import review_note
    from ui.i18n import t

    _, h = await admin(client)
    usd = await bank(client, h)
    je = await deposit(client, h, usd, "2026-09-10", 110.0, memo="Older deposit")
    await _state(session, je, usd["chart_account_code"], 100.0)
    sid = await legacy_session(session, usd, "2026-09-30", je_ids=[je], balance=OPENING + 100.0)
    shown = (await _readers(client, h, usd, sid))[1]
    note = str(review_note(shown, "USD"))
    assert "Older deposit" in note and "100.00" in note and "110.00" in note, note
    assert t("recon.needs_review_stated", entries="").split(":")[0] in note

    r = await client.post(f"/accounting/reconciliation/{sid}/reopen", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "open", r.text
    reopened = (await _readers(client, h, usd, sid))[0]
    # Open, it reads the books' amount, as every new match does, and still names the entry.
    assert Decimal(reopened["matched_balance"]) == OPENING + 110.0 and reopened["stated_entries"], reopened


async def test_review_names_only_the_contradicting_row_of_a_journal_with_two_bank_rows(client, session):
    """A historical journal moving money both ways on the bank (debit 110 stated 100, credit 40
    stated 40) reads as two rows; the review names the debit row alone, by its own identity,
    and every reader of the session opens."""
    from celerp.models.projections import Projection
    from test_reconciliation_history import post_je

    _, h = await admin(client)
    usd = await bank(client, h)
    code = usd["chart_account_code"]
    je = await post_je(client, h, "2026-09-10", [(code, 110.0, 0.0), (code, 0.0, 40.0), ("4100", 0.0, 70.0)],
                       memo="Both ways")
    row = (await session.execute(select(Projection).where(Projection.entity_id == je))).scalar_one()
    entries = [dict(e) for e in row.state["entries"]]
    for e in entries:
        if e["account"] == code:
            e.update(fx_currency="USD", fx_debit=100.0 if e.get("debit") else None,
                     fx_credit=40.0 if e.get("credit") else None)
    row.state = {**row.state, "entries": entries}
    flag_modified(row, "state")
    await session.commit()
    sid = await legacy_session(session, usd, "2026-09-30", je_ids=[je], balance=OPENING + 60.0)

    for shown in await _readers(client, h, usd, sid):
        assert shown["needs_review"] is True, shown
        assert [(e["je_id"], e["amount"], e["stated_amount"]) for e in shown["stated_entries"]] == \
            [(je, "110.00", "100.00")], shown
