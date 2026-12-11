# CLASS bank-reconciliation ownership: one rule says which bank accounts read a posting on a
# ledger account several of them share, and an upgrade never changes what a completed
# reconciliation counted.
"""A ledger account an older release left shared by bank accounts in two currencies.

A bank kept in the books' currency reads every posting on its ledger account, as it always
has, so its completed reconciliations read the same lines and totals after the upgrade.
Banks whose labels block each other's correction are corrected together, in one undoable
action, and a correction of one alone says how."""
from __future__ import annotations

from decimal import Decimal
import uuid

import pytest
from sqlalchemy import update

from test_reconciliation_history import OPENING, admin, bank, legacy_deposit, legacy_session
from test_recon_guard import second_bank_on
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio


async def _label(session, b: dict, currency: str) -> None:
    """Keep *b* in *currency* the way an older release left it (no writer allows it today)."""
    from celerp_accounting.models import BankAccount

    await session.execute(update(BankAccount).where(BankAccount.id == uuid.UUID(b["id"])).values(currency=currency))
    await session.commit()


async def _get_bank(client, h, b: dict) -> dict:
    return (await client.get(f"/accounting/bank-accounts/{b['id']}", headers=h)).json()


async def test_a_completed_reconciliation_of_a_books_currency_bank_reads_the_same_after_the_upgrade(client, session):
    """Main read every posting on a books-currency bank's ledger account. A EUR bank an older
    release left on the same ledger account does not take the EUR posting out of the USD
    bank's completed reconciliation, its balance or its entries."""
    _, h = await admin(client)
    usd = await bank(client, h)
    eur = await second_bank_on(client, h, usd, name="Euro Bank")
    await _label(session, eur, "EUR")
    r = await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-10", "memo": "Euro deposit", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": usd["chart_account_code"], "debit": 100.0, "credit": 0, "currency": "EUR", "rate": 1.1},
            {"account": "4100", "debit": 0, "credit": 110.0}]})
    assert r.status_code == 200, r.text
    je = r.json()["je_id"]
    sid = await legacy_session(session, usd, "2026-09-30", je_ids=[je], balance=OPENING + 110.0)

    recon = (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()
    assert je in [e["je_id"] for e in recon["reconciled_entries"]], recon
    assert Decimal(recon["matched_balance"]) == OPENING + 110.0 and Decimal(recon["difference"]) == 0, recon
    assert Decimal((await _get_bank(client, h, usd))["balance"]) == OPENING + 110.0
    assert (await _get_bank(client, h, eur))["balance"] == "100.00"


async def _mislabelled_pair(client, h, session):
    """Two banks on one ledger account, both labelled EUR, every entry on it in the books' USD."""
    a = await bank(client, h, currency="EUR", opening=0.0, rate=1.1)
    b = await second_bank_on(client, h, a, name="Second Euro Bank")
    await legacy_deposit(client, h, session, a, "2026-09-10", 50.0)
    return a, b


async def test_two_mislabelled_banks_on_one_ledger_account_are_corrected_together_and_back(client, session):
    _, h = await admin(client)
    a, b = await _mislabelled_pair(client, h, session)
    assert (await _get_bank(client, h, a))["relabel_to"] == "USD"

    r = await client.patch(f"/accounting/bank-accounts/{a['id']}", headers=h, json={"currency": "USD", "together": True})
    assert r.status_code == 200, r.text
    assert [(await _get_bank(client, h, x))["currency"] for x in (a, b)] == ["USD", "USD"]
    assert (await _get_bank(client, h, a))["balance"] == "50.00"

    r = await client.patch(f"/accounting/bank-accounts/{b['id']}", headers=h, json={"currency": "EUR", "together": True})
    assert r.status_code == 200, r.text
    assert [(await _get_bank(client, h, x))["currency"] for x in (a, b)] == ["EUR", "EUR"]


async def test_correcting_one_of_two_mislabelled_banks_alone_is_refused_with_the_way_out(client, session):
    _, h = await admin(client)
    a, b = await _mislabelled_pair(client, h, session)
    r = await client.patch(f"/accounting/bank-accounts/{a['id']}", headers=h, json={"currency": "USD"})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t(
        "acct.err_bank_code_change_together", account=a["chart_account_code"],
        banks="Harbor Bank (EUR), Second Euro Bank (EUR)", currency="USD",
        together=t("settings_accounting.bank_currency_together")), r.text
    assert [(await _get_bank(client, h, x))["currency"] for x in (a, b)] == ["EUR", "EUR"]


async def test_banks_corrected_together_only_when_every_one_may_change(client, session):
    """The action is atomic: one bank on the ledger account whose own history forbids the
    change refuses the whole action, and no bank is changed."""
    _, h = await admin(client)
    a, b = await _mislabelled_pair(client, h, session)
    await legacy_session(session, b, "2026-09-30", balance=0.0)
    r = await client.patch(f"/accounting/bank-accounts/{a['id']}", headers=h, json={"currency": "USD", "together": True})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("acct.err_bank_currency_reconciled", currency="EUR"), r.text
    assert [(await _get_bank(client, h, x))["currency"] for x in (a, b)] == ["EUR", "EUR"]


async def test_the_bank_page_correction_sets_every_bank_on_the_ledger_account_and_says_so(client, session):
    from test_reconciliation_reopen import _ui_as

    tok, h = await admin(client)
    a, b = await _mislabelled_pair(client, h, session)
    async with _ui_as(tok) as ui:
        page = (await ui.get(f"/accounting/reconcile/history/{a['id']}")).text
        assert "Second Euro Bank" in page, "the notice names the other bank it corrects"
        r = await ui.post(f"/accounting/reconcile/relabel/{a['id']}",
                          data={"next": f"/accounting/reconcile/history/{a['id']}"})
        assert r.status_code == 303, r.text
    assert [(await _get_bank(client, h, x))["currency"] for x in (a, b)] == ["USD", "USD"]
