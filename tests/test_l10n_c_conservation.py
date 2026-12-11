# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The books of a company under a tax obligation conserve what its issued documents state:
settlement, withholding, foreign currency, shipping, credit notes and reversals each leave
balanced entries, a receivable equal to what the documents still ask, tax accounts equal to the
tax they state, stored records equal to a replay of the ledger and the issued invoice's legal
facts as the tax authority accepted them."""
from __future__ import annotations

import uuid

from l10n_c_support import data_dir  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import code, codes, get, line, ok, pay, post, rebuild_divergence, roles, unbalanced_entries
from test_l10n_c_issuance import _authority, _draft, _issue, _issued, _run, _setup  # noqa: F401 (fixture)


async def _company(client, session) -> tuple[dict, str, dict]:
    auth, _, loc = await _setup(client, session)
    rows = await codes(client, auth, [
        code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
        code("WHT 2", 2, "sales", "withholding", withholding_point="document", report_tags=["ph_output_vat"]),
        code("WHT pay 1", 1, "sales", "withholding", withholding_point="payment", report_tags=["ph_output_vat"])])
    return auth, loc, {"vat": rows["VAT 12"]["id"], "wht": rows["WHT 2"]["id"], "wht_pay": rows["WHT pay 1"]["id"]}


async def _books(session, auth, **expected: float) -> None:
    """The ledger by account role is exactly ``expected``, every entry balances and the stored
    records are what the ledger replays to."""
    held = {role: round(amount, 2) for role, amount in (await roles(session, auth)).items() if round(amount, 2)}
    assert held == expected, held
    assert await unbalanced_entries(session, auth) == []
    assert await rebuild_divergence(session, auth["company_id"]) == []


async def _asks(client, auth, doc_id: str, status: str, outstanding: float, facts: dict | None = None) -> dict:
    """The document's status and what it still asks; its legal facts are ``facts`` when given."""
    state = await get(client, auth, doc_id)
    assert (state["status"], state["amount_outstanding"]) == (status, outstanding), state
    assert facts is None or state["legal_facts"] == facts
    return state["legal_facts"]


async def _void(client, auth, doc_id: str, minutes: float) -> None:
    ok(await post(client, auth, f"/docs/{doc_id}/void", {"reason": "Wrong buyer", "idempotency_key": uuid.uuid4().hex}))
    await _run(minutes)
    assert (await get(client, auth, doc_id))["status"] == "void"


async def test_settlement_in_parts_moves_only_the_receivable(client, session, zz_modules, data_dir):
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(100.0, c["vat"])])
    facts = await _asks(client, auth, inv, "final", 112.0)
    await _books(session, auth, receivable=112.0, sales_revenue=-100.0, tax_output=-12.0)
    ok(await pay(client, auth, inv, 40.0))
    await _asks(client, auth, inv, "partial", 72.0, facts)
    await _books(session, auth, receivable=72.0, default_deposit=40.0, sales_revenue=-100.0, tax_output=-12.0)
    ok(await pay(client, auth, inv, 72.0))
    await _asks(client, auth, inv, "paid", 0.0, facts)
    await _books(session, auth, default_deposit=112.0, sales_revenue=-100.0, tax_output=-12.0)


async def test_withholding_on_the_document_and_at_payment_takes_none_of_the_vat(client, session, zz_modules, data_dir):
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(100.0, c["vat"], c["wht"])])
    facts = await _asks(client, auth, inv, "final", 110.0)
    await _books(session, auth, receivable=110.0, tax_withheld_credit=2.0, sales_revenue=-100.0, tax_output=-12.0)
    ok(await pay(client, auth, inv, 109.0, [{"code_id": c["wht_pay"], "amount": 1.0}]))
    await _asks(client, auth, inv, "paid", 0.0, facts)
    await _books(session, auth, default_deposit=109.0, tax_withheld_credit=3.0, sales_revenue=-100.0, tax_output=-12.0)


async def test_foreign_invoice_paid_at_another_rate_books_the_difference_as_exchange(client, session, zz_modules,
                                                                                    data_dir):
    """3.81 EUR at 1.13 is 4.31 in the books; paid at 1.31 the bank takes 4.99 and the 0.68
    between them is exchange gain, never revenue or tax."""
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(3.33, c["vat"]), line(0.07, c["vat"])], currency="EUR",
                        conversion_rate=1.13)
    facts = await _asks(client, auth, inv, "final", 3.81)
    await _books(session, auth, receivable=4.31, sales_revenue=-3.85, tax_output=-0.46)
    ok(await post(client, auth, f"/docs/{inv}/payment", {
        "amount": 3.81, "payment_date": "2026-10-20", "bank_account": "1111", "conversion_rate": 1.31,
        "idempotency_key": uuid.uuid4().hex}))
    await _asks(client, auth, inv, "paid", 0.0, facts)
    await _books(session, auth, default_deposit=4.99, fx_gain=-0.68, sales_revenue=-3.85, tax_output=-0.46)


async def test_shipping_and_its_tax_are_in_the_receivable(client, session, zz_modules, data_dir):
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(100.0, c["vat"])], shipping=10.0)
    facts = await _asks(client, auth, inv, "final", 123.2)
    await _books(session, auth, receivable=123.2, sales_revenue=-110.0, tax_output=-13.2)
    ok(await pay(client, auth, inv, 123.2))
    await _asks(client, auth, inv, "paid", 0.0, facts)
    await _books(session, auth, default_deposit=123.2, sales_revenue=-110.0, tax_output=-13.2)


async def test_credit_note_takes_its_base_and_tax_off_the_invoice(client, session, zz_modules, data_dir):
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(100.0, c["vat"])])
    facts = await _asks(client, auth, inv, "final", 112.0)
    note = await _draft(client, auth, loc, [line(40.0, c["vat"])], doc_type="credit_note", original_doc_id=inv)
    await _issue(client, auth, note)
    await _run()
    await _asks(client, auth, inv, "partial", 67.2, facts)
    await _books(session, auth, receivable=67.2, sales_revenue=-60.0, tax_output=-7.2)
    ok(await pay(client, auth, inv, 67.2))
    await _asks(client, auth, inv, "paid", 0.0, facts)
    await _books(session, auth, default_deposit=67.2, sales_revenue=-60.0, tax_output=-7.2)


async def test_reversals_give_back_exactly_what_was_booked(client, session, zz_modules, data_dir, _authority):
    """A cancelled credit note, a voided payment and the cancelled invoice itself each take back
    their own entries, withholding and shipping included, and nothing is left in the books."""
    auth, loc, c = await _company(client, session)
    inv = await _issued(client, auth, loc, [line(100.0, c["vat"], c["wht"])], shipping=10.0)
    issued = dict(receivable=121.0, tax_withheld_credit=2.2, sales_revenue=-110.0, tax_output=-13.2)
    facts = await _asks(client, auth, inv, "final", 121.0)
    await _books(session, auth, **issued)
    note = await _draft(client, auth, loc, [line(40.0, c["vat"])], doc_type="credit_note", original_doc_id=inv)
    await _issue(client, auth, note)
    await _run()
    await _books(session, auth, receivable=76.2, tax_withheld_credit=2.2, sales_revenue=-70.0, tax_output=-8.4)
    _authority.SCRIPT.update({"cancel": "cancelled", "query": "cancelled"})
    await _void(client, auth, note, 2)
    await _asks(client, auth, inv, "final", 121.0, facts)
    await _books(session, auth, **issued)
    ok(await pay(client, auth, inv, 20.0, [{"code_id": c["wht_pay"], "amount": 1.0}]))
    await _books(session, auth, receivable=100.0, default_deposit=20.0, tax_withheld_credit=3.2, sales_revenue=-110.0,
                 tax_output=-13.2)
    ok(await post(client, auth, f"/docs/{inv}/void-payment", {"payment_index": 0, "idempotency_key": uuid.uuid4().hex}))
    await _asks(client, auth, inv, "final", 121.0, facts)
    await _books(session, auth, **issued)
    await _void(client, auth, inv, 4)
    await _books(session, auth)
