# CLASS money-in-the-wrong-currency (refusal side): every refusal about a bank account's
# currency offers a way out the user can take, and taking it gets the work done.
"""Each currency refusal on the bank and reconciliation path is listed in WAYS_OUT with a
check that provokes it, follows the remedy its text names, and finishes the job. A new
refusal of this kind that is not listed turns the registry test red."""
from __future__ import annotations

import json
import pathlib
import re
import uuid

import pytest

import bank_statement_helpers as B
from test_reconciliation_history import (
    admin, bank, bank_complete, complete, deposit, fx_deposit, legacy_deposit, legacy_session, match, post_je, start,
    stopped_reason)
from test_reconciliation_reopen import _ui_as
from test_recon_writers_bank_currency import _eur_invoice
from ui.i18n import list_text, t, refusal_text

pytestmark = pytest.mark.asyncio

ROOT = pathlib.Path(__file__).resolve().parent.parent
_SOURCES = (
    "default_modules/celerp-accounting/celerp_accounting/routes.py",
    "default_modules/celerp-accounting/celerp_accounting/recon_guard.py",
    "default_modules/celerp-accounting/celerp_accounting/bank_statements.py",
    "default_modules/celerp-accounting/celerp_accounting/statement_lines.py",
    "default_modules/celerp-docs/celerp_docs/routes.py",
    "celerp/services/auto_je.py",
    "ui/routes/bank.py",
    "ui/routes/reconciliation.py",
    "ui/routes/settings_accounting.py",
)


async def _complete(client, h, sid):
    """The bank's complete finishes the statement: the job is done."""
    await complete(client, h, sid)


async def _currency_in_use(client, h, session, tok):
    """Way out: a new account in the new currency, and the balance moved to it with a
    journal entry whose lines are written in each account's own currency."""
    b = await bank(client, h, currency="EUR", opening=0.0)
    await fx_deposit(client, h, b, 100, 1.08, 108)
    r = await client.patch(f"/accounting/bank-accounts/{b['id']}", json={"currency": "USD"}, headers=h)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("acct.err_bank_currency_has_history", currency="EUR"), r.text
    usd = await bank(client, h, currency="USD", opening=0.0, name="Home Bank", number="0002")
    async with _ui_as(tok) as ui:
        form = (await ui.get("/accounting/journal/new")).text
        assert 'name="currency_0"' in form, "the journal form writes a line in another currency"
    r = await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-20", "memo": "Move balance", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": b["chart_account_code"], "debit": 0, "credit": 100, "currency": "EUR", "rate": 1.08},
            {"account": usd["chart_account_code"], "debit": 108, "credit": 0}]})
    assert r.status_code == 200, r.text
    sid = (await start(client, h, b["id"], "2026-09-30", 0.0)).json()["id"]
    ids = [e["je_id"] for e in (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()["unreconciled_entries"]]
    assert (await match(client, h, sid, ids)).status_code == 200
    await _complete(client, h, sid)


async def _currency_reconciled(client, h, session, tok):
    """Way out: reopen the completed reconciliation, then the correction goes through."""
    b = await bank(client, h, currency="THB", opening=0.0)
    je = await legacy_deposit(client, h, session, b, "2026-09-10", 50.0)
    sid = await legacy_session(session, b, "2026-09-30", balance=50.0, je_ids=[je])
    r = await client.patch(f"/accounting/bank-accounts/{b['id']}", json={"currency": "USD"}, headers=h)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("acct.err_bank_currency_reconciled", currency="THB"), r.text
    assert (await client.post(f"/accounting/reconciliation/{sid}/reopen", headers=h)).status_code == 200
    assert (await client.patch(f"/accounting/bank-accounts/{b['id']}", json={"currency": "USD"},
                               headers=h)).status_code == 200
    await _complete(client, h, sid)


async def _rate_required(client, h, session, tok):
    """Way out: the screen that books the line asks for the rate; with it the line books."""
    b = await bank(client, h, currency="EUR", opening=0.0)
    sid = (await start(client, h, b["id"], "2026-09-30", 25.0)).json()["id"]
    got = await B.import_into(client, h, sid, b"Date,Description,Amount\n2026-09-20,Interest,25\n")
    sid, line = got["session_id"], got["lines"][0]
    result = (await B.decide_on(client, h, b["id"], line["id"], "post", account_code="4100")).json()["results"][0]
    assert not result["ok"] and refusal_text(result["reason"]) == t("acct.err_bank_rate_required", currency="EUR", base="USD"), result
    async with _ui_as(tok) as ui:
        page = (await ui.get(f"/accounting/reconcile/bank/{b['id']}")).text
        assert 'name="rate"' in page.split('id="bank-tpl-answer"', 1)[1].split("</template>", 1)[0]
    result = (await B.decide_on(client, h, b["id"], line["id"], "post", account_code="4100",
                                rate=1.08)).json()["results"][0]
    assert result["ok"], result
    await _complete(client, h, sid)


async def _je_bank_currency(client, h, session, tok):
    """Way out: the journal form takes the line's currency and rate."""
    b = await bank(client, h, currency="JPY", opening=0.0)
    code = b["chart_account_code"]
    r = await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-10", "memo": "Sale", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": code, "debit": 15, "credit": 0}, {"account": "4100", "debit": 0, "credit": 15}]})
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t(
        "acct.err_je_bank_currency", account=code, currency="JPY"), r.text
    async with _ui_as(tok) as ui:
        form = (await ui.get("/accounting/journal/new")).text
        assert 'name="currency_0"' in form and 'name="rate_0"' in form
    je = await fx_deposit(client, h, b, 1850, 0.0067, 12.40)
    sid = (await start(client, h, b["id"], "2026-09-30", 1850)).json()["id"]
    assert (await match(client, h, sid, [je])).status_code == 200
    await _complete(client, h, sid)


async def _amount_unknown(client, h, session, tok):
    """Way out: Undo on the entry with no amount, offered on the bank page."""
    b = await bank(client, h, currency="EUR", opening=0.0)
    eur = await fx_deposit(client, h, b, 100, 1.08, 108)
    base_only = await legacy_deposit(client, h, session, b, "2026-09-12", 50.0)
    sid = await legacy_session(session, b, "2026-09-30", status="open", je_ids=[eur, base_only], balance=100.0)
    assert stopped_reason(await bank_complete(client, h, sid)) == t("acct.err_recon_amount_unknown", currency="EUR")
    bank_page = f"/accounting/reconcile/bank/{b['id']}"
    undo = f"{bank_page}/statement/{sid}/undo-entry"
    async with _ui_as(tok) as ui:
        page = (await ui.get(bank_page)).text
        assert undo in page and f'value="{base_only}"' in page
        r = await ui.post(undo, data={"je_id": base_only, "idempotency_key": B.key()})
        assert r.status_code == 200 and t("bank.entry_undone") in r.text, r.text[:400]
    await _complete(client, h, sid)


async def _amount_unknown_relabel(client, h, session, tok):
    """Way out: the button at the top of the bank page sets the account to the books' currency."""
    b = await bank(client, h, currency="THB", opening=0.0)
    je = await legacy_deposit(client, h, session, b, "2026-09-10", 200.0)
    sid = await legacy_session(session, b, "2026-09-30", status="open", je_ids=[je], balance=200.0)
    assert stopped_reason(await bank_complete(client, h, sid)) == t(
        "acct.err_recon_amount_unknown_relabel", currency="THB", base="USD")
    relabel, bank_page = f"/accounting/reconcile/relabel/{b['id']}", f"/accounting/reconcile/bank/{b['id']}"
    async with _ui_as(tok) as ui:
        assert f'action="{relabel}"' in (await ui.get(bank_page)).text
        assert (await ui.post(relabel, data={"next": bank_page})).status_code == 303
    await _complete(client, h, sid)


async def _bank_mislabelled(client, h, session, tok):
    """Way out: the button at the top of the bank page sets the account to the books'
    currency, then the statement imports."""
    b = await bank(client, h, currency="THB", opening=0.0)
    await legacy_deposit(client, h, session, b, "2026-09-10", 200.0)
    co = await B.co_of(client, h)
    header = {"opening_balance": "200.00", "closing_balance": "150.00", "period_start": "2026-10-01", "period_end": "2026-10-31"}
    async def preview():
        rows = B.csv_bytes([("2026-10-02", "RENT", "-50.00")])
        return await B.read(client, co, [(rows, "oct.csv", "text/csv")], bank_id=b["id"])
    r = await B.import_statement(client, co, await preview(), bank_id=b["id"], header=header, expect=422)
    assert refusal_text(r["detail"]) == t("acct.err_bank_mislabelled", currency="THB", base="USD"), r
    relabel, bank_page = f"/accounting/reconcile/relabel/{b['id']}", f"/accounting/reconcile/bank/{b['id']}"
    async with _ui_as(tok) as ui:
        assert f'action="{relabel}"' in (await ui.get(bank_page)).text
        assert (await ui.post(relabel, data={"next": bank_page})).status_code == 303
    assert (await B.import_statement(client, co, await preview(), bank_id=b["id"], header=header))["sessions"]


async def _book_entry_no_amount(client, h, session, tok):
    """Way out where the account cannot be relabelled (it holds EUR amounts): void the
    entry and post it again with its EUR amount, then match it."""
    b = await bank(client, h, currency="EUR", opening=0.0)
    eur = await fx_deposit(client, h, b, 100, 1.08, 108)
    base_only = await legacy_deposit(client, h, session, b, "2026-09-12", 54.0)
    sid = (await start(client, h, b["id"], "2026-09-30", 150.0)).json()["id"]
    r = await match(client, h, sid, [base_only])
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("acct.err_recon_book_entry_no_amount"), r.text
    assert (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()["bank_account"]["relabel_to"] is None
    r = await client.post(f"/accounting/journal-entries/{base_only}/void", headers=h, json={})
    assert r.status_code == 200, r.text
    again = await fx_deposit(client, h, b, 50, 1.08, 54, day="2026-09-12")
    assert (await match(client, h, sid, [eur, again])).status_code == 200
    await _complete(client, h, sid)


async def _transfer_to_amount(client, h, session, tok):
    """Way out: the transfer states what the destination receives in its own currency."""
    usd = await bank(client, h, currency="USD", opening=500.0, name="Home Bank", number="0002")
    b = await bank(client, h, currency="EUR", opening=0.0)
    body = {"idempotency_key": uuid.uuid4().hex, "from_bank_id": usd["id"], "to_bank_id": b["id"], "amount": 54.0, "date": "2026-09-10"}
    r = await client.post("/accounting/transfers", headers=h, json=body)
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t("acct.err_transfer_to_amount", currency="EUR"), r.text
    # A received amount finer than its currency is refused by name, never rounded.
    r = await client.post("/accounting/transfers", headers=h, json=body | {"to_amount": 10.004})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text
    # So is an opening balance typed when the bank is added.
    r = await client.post("/accounting/bank-accounts", headers=h, json={
        "bank_name": "Fine Bank", "account_number": "0009", "bank_type": "checking", "currency": "EUR",
        "opening_balance": 100.005})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text
    # A received amount no usable rate turns into what moved is refused the same way.
    r = await client.post("/accounting/transfers", headers=h, json=body | {"to_amount": 9.99e14})
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t("acct.err_transfer_to_amount", currency="EUR"), r.text
    assert (await client.post("/accounting/transfers", headers=h, json=body | {"to_amount": 50})).status_code == 200
    sid = (await start(client, h, b["id"], "2026-09-30", 50.0)).json()["id"]
    ids = [e["je_id"] for e in (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()["unreconciled_entries"]]
    assert (await match(client, h, sid, ids)).status_code == 200
    await _complete(client, h, sid)


async def _payment_bank_currency(client, h, session, tok):
    """Way out: the payment form lists the other accounts; one in the invoice's currency
    takes the payment and reconciles."""
    jpy = await bank(client, h, currency="JPY", opening=0.0)
    eur = await bank(client, h, currency="EUR", opening=0.0, name="Euro Bank", number="0003")
    inv = await _eur_invoice(client, h)
    pay = {"amount": 100.0, "payment_date": "2026-09-10", "conversion_rate": 1.1}
    r = await client.post(f"/docs/{inv}/payment", headers=h, json=pay | {"bank_account": jpy["chart_account_code"]})
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t(
        "documents.err_payment_bank_currency", bank_currency="JPY", doc_currency="EUR",
        currencies=list_text(["EUR", "USD"], conjunction="or")), r.text
    async with _ui_as(tok) as ui:
        page = (await ui.get(f"/docs/{inv}")).text
        assert f'value="{eur["chart_account_code"]}"' in page, "the payment form offers the EUR account"
    r = await client.post(f"/docs/{inv}/payment", headers=h, json=pay | {"bank_account": eur["chart_account_code"]})
    assert r.status_code == 200, r.text
    sid = (await start(client, h, eur["id"], "2026-09-30", 100.0)).json()["id"]
    ids = [e["je_id"] for e in (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()["unreconciled_entries"]]
    assert (await match(client, h, sid, ids)).status_code == 200
    await _complete(client, h, sid)


async def _change_together(client, h, session, tok):
    """Two mislabelled banks on one ledger account: one alone is refused, both together go."""
    from test_recon_legacy_shared_banks import _mislabelled_pair

    a, _ = await _mislabelled_pair(client, h, session)
    url = f"/accounting/bank-accounts/{a['id']}"
    assert (await client.patch(url, headers=h, json={"currency": "USD"})).status_code == 409
    r = await client.patch(url, headers=h, json={"currency": "USD", "together": True})
    assert r.status_code == 200, r.text


WAYS_OUT = {
    "acct.err_bank_code_change_together": _change_together,
    "acct.err_bank_mislabelled": _bank_mislabelled,
    "acct.err_bank_currency_has_history": _currency_in_use,
    "acct.err_bank_currency_reconciled": _currency_reconciled,
    "acct.err_bank_rate_required": _rate_required,
    "acct.err_je_bank_currency": _je_bank_currency,
    "acct.err_recon_amount_unknown": _amount_unknown,
    "acct.err_recon_amount_unknown_relabel": _amount_unknown_relabel,
    "acct.err_recon_book_entry_no_amount": _book_entry_no_amount,
    "acct.err_transfer_to_amount": _transfer_to_amount,
    "documents.err_payment_bank_currency": _payment_bank_currency,
}


def _currency_refusals() -> set[str]:
    """Refusals on the bank and reconciliation path whose text is about a currency."""
    en = json.loads((ROOT / "ui/locales/en.json").read_text())
    keys: set[str] = set()
    for src in _SOURCES:
        keys |= set(re.findall(r'"((?:acct|documents|error|recon)\.err_[a-z_]+)"', (ROOT / src).read_text()))
    return {k for k in keys if re.search(r"bank|recon|transfer|split", k) and "currenc" in en.get(k, "").lower()}


async def test_every_currency_refusal_has_a_way_out_listed():
    assert _currency_refusals() == set(WAYS_OUT)


@pytest.mark.parametrize("key", sorted(WAYS_OUT))
async def test_the_way_out_of_each_currency_refusal_works(client, session, key):
    tok, h = await admin(client)
    await WAYS_OUT[key](client, h, session, tok)


async def _legacy_shared(client, h, session):
    """A ledger account an older release left shared by a EUR bank (with its opening balance) and
    a GBP bank: the second bank is added in EUR, as today's writers allow, then labelled GBP the
    way the older release kept it."""
    from sqlalchemy import update

    from celerp_accounting.models import BankAccount

    eur = await bank(client, h, currency="EUR", opening=100.0, rate=1.1, name="Euro Bank")
    code = eur["chart_account_code"]
    r = await client.post("/accounting/bank-accounts", headers=h, json={
        "bank_name": "Pound Bank", "account_number": "0002", "bank_type": "checking", "currency": "EUR",
        "account_code": code, "opening_balance": 0})
    assert r.status_code == 200, r.text
    gbp = r.json()
    await session.execute(update(BankAccount).where(BankAccount.id == uuid.UUID(gbp["id"])).values(currency="GBP"))
    await session.commit()
    return eur, gbp, code


async def _fx_line_je(client, h, lines):
    return await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-10", "memo": "Shared account", "idempotency_token": uuid.uuid4().hex, "entries": lines})


def _fx(code, currency, amount, base_amount, *, debit=True):
    return {"account": code, "debit": amount if debit else 0, "credit": 0 if debit else amount,
            "currency": currency, "rate": base_amount / amount}


async def _balances(client, h):
    return {b["bank_name"]: b["balance"] for b in (await client.get("/accounting/bank-accounts", headers=h)).json()["items"]}


async def test_a_legacy_shared_account_whose_second_bank_has_no_lines_gets_one_currency(client, session):
    """Shape (a): the EUR bank posts in EUR, the GBP bank has no history of its own (the EUR
    opening is the EUR bank's), so it is set to EUR, and every balance reads."""
    _, h = await admin(client)
    eur, gbp, code = await _legacy_shared(client, h, session)
    r = await _fx_line_je(client, h, [_fx(code, "EUR", 10.0, 11.0), {"account": "4100", "debit": 0, "credit": 11.0}])
    assert r.status_code == 200, r.text
    r = await client.patch(f"/accounting/bank-accounts/{gbp['id']}", headers=h, json={"currency": "EUR"})
    assert r.status_code == 200, r.text
    balances = await _balances(client, h)
    assert (balances["Euro Bank"], balances["Pound Bank"]) == ("110.00", "110.00"), balances


async def test_a_legacy_shared_account_whose_banks_both_have_lines_is_left_by_moving_one(client, session):
    """Shape (b): each bank has lines of its own. Each line is the bank's kept in the currency it
    states, so each balance reads; the GBP balance moves to a GBP bank on a ledger account of its
    own, the emptied bank archives, the EUR bank keeps posting, and a line in a currency neither
    bank is kept in is refused naming both."""
    _, h = await admin(client)
    eur, gbp, code = await _legacy_shared(client, h, session)
    r = await _fx_line_je(client, h, [_fx(code, "GBP", 50.0, 65.0), {"account": "4100", "debit": 0, "credit": 65.0}])
    assert r.status_code == 200, r.text
    balances = await _balances(client, h)
    assert (balances["Euro Bank"], balances["Pound Bank"]) == ("100.00", "50.00"), balances
    new = await bank(client, h, currency="GBP", opening=0.0, name="New Pound Bank", number="0003")
    r = await _fx_line_je(client, h, [_fx(code, "GBP", 50.0, 65.0, debit=False),
                                      _fx(new["chart_account_code"], "GBP", 50.0, 65.0)])
    assert r.status_code == 200, r.text
    r = await client.patch(f"/accounting/bank-accounts/{gbp['id']}", headers=h, json={"is_active": False})
    assert r.status_code == 200, r.text
    r = await _fx_line_je(client, h, [_fx(code, "EUR", 10.0, 11.0), {"account": "4100", "debit": 0, "credit": 11.0}])
    assert r.status_code == 200, r.text
    balances = await _balances(client, h)
    assert balances["Euro Bank"] == "110.00" and balances["New Pound Bank"] == "50.00", balances
    r = await _fx_line_je(client, h, [_fx(code, "JPY", 1000.0, 7.0), {"account": "4100", "debit": 0, "credit": 7.0}])
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t(
        "acct.err_je_bank_currency", account=code, currency="EUR or GBP"), r.text
