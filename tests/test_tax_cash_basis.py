# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Cash-basis tax: on a code marked cash basis the tax is due when the money moves, so it waits
on a pending account at issue and moves to the tax account in proportion to each payment, credit
note, refund or advance; voiding a payment moves it back. At the cut-off the country sets, the
tax still pending on old documents is listed and moved only once the user confirms."""
from __future__ import annotations

import uuid

import pytest

from tax_money_support import (account_balances, account_funds, code, codes, company, doc, finalized, get, line, ok, pay, post,
                               role_funds, roles, unbalanced_entries)

pytestmark = pytest.mark.asyncio


async def _cash_company(client, session, side: str = "sales") -> tuple[dict, str]:
    from test_l10n_country_update import _apply_country
    auth = await company(session)
    await _apply_country(client, auth, "zzES")
    path = "/companies/me/taxes" if side == "sales" else "/companies/me/purchasing-taxes"
    listed = ok(await client.get(path, headers=auth["headers"]))
    saved = await codes(client, auth, [*listed, code("IVA caja", 21, side, cash_basis=True)], side)
    return auth, saved["IVA caja"]["id"]


async def test_cash_basis_pending_moves_with_allocations(client, session):
    """After every allocation the pending output tax is the tax share of what is still
    outstanding (21/121 of it), and pending plus recognized output tax is the tax of the
    invoices less the tax of the credit notes, whether applied or issued against the invoice.
    An advance is a payment dated before its invoice. A payment too small to move a cent of tax
    posts no tax entry. The last payments clear the pending tax to zero. A bill does the same with
    input tax."""
    auth, caja = await _cash_company(client, session)
    open_docs: list[str] = []

    async def check(issued_tax: float):
        books = await roles(session, auth)
        owed = [(await get(client, auth, d))["amount_outstanding"] for d in open_docs]
        assert books.get("tax_output_pending", 0) == pytest.approx(-sum(o * 21 / 121 for o in owed), abs=0.02)
        assert books.get("tax_output_pending", 0) + books.get("tax_output", 0) == pytest.approx(-issued_tax, abs=0.01)

    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, caja)]))
    open_docs.append(inv["id"])
    assert inv["total"] == 1210.0
    await check(210.0)
    ok(await pay(client, auth, inv["id"], 605.0))
    await check(210.0)
    note = await finalized(client, auth, await doc(client, auth, "credit_note", [line(100.0, caja)]))
    ok(await post(client, auth, f"/docs/{note['id']}/apply-to-invoice", {
        "target_doc_id": inv["id"], "amount": 121.0, "idempotency_key": uuid.uuid4().hex}))
    await check(189.0)
    ok(await post(client, auth, f"/docs/{inv['id']}/refund", {
        "payment_index": 0, "amount": 60.5, "payment_date": "2026-10-25", "idempotency_key": uuid.uuid4().hex}))
    await check(189.0)
    ok(await pay(client, auth, inv["id"], 100.0))
    index = len((await get(client, auth, inv["id"]))["payments"]) - 1
    ok(await post(client, auth, f"/docs/{inv['id']}/void-payment", {"payment_index": index}))
    await check(189.0)

    advance = await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, caja)]))
    open_docs.append(advance["id"])
    ok(await pay(client, auth, advance["id"], 242.0, date="2026-09-01"))
    await check(399.0)
    ok(await pay(client, auth, advance["id"], 0.01))
    await check(399.0)
    await finalized(client, auth, await doc(client, auth, "credit_note", [line(100.0, caja)],
                                            original_doc_id=advance["id"]))
    await check(378.0)
    for d in open_docs:
        ok(await pay(client, auth, d, (await get(client, auth, d))["amount_outstanding"]))
    await check(378.0)
    assert (await roles(session, auth)).get("tax_output_pending", 0) == 0
    assert await _moves_nothing(session, auth) == []

    buyer, input_caja = await _cash_company(client, session, "purchase")
    bill = await finalized(client, buyer, await doc(client, buyer, "bill", [line(1000.0, input_caja)]))
    assert (await roles(session, buyer)).get("tax_input_pending") == 210.0
    ok(await pay(client, buyer, bill["id"], 1210.0))
    books = await roles(session, buyer)
    assert (books.get("tax_input_pending", 0), books.get("tax_input")) == (0, 210.0)


async def _moves_nothing(session, auth) -> list[str]:
    """The cash-basis tax entries that move no money: an allocation that leaves the pending tax
    where it was posts no entry at all."""
    from sqlalchemy import select

    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.contains(":cashbasis:")))).scalars().all()
    return sorted(row.entity_id for row in rows
                  if not any(float(e.get("debit") or 0) or float(e.get("credit") or 0)
                             for e in row.state.get("entries") or []))


async def _preview(client, auth) -> dict:
    return ok(await post(client, auth, "/settings/taxes/cash-basis/preview"))


async def _confirm(client, auth, binding: str, key: str | None = None):
    return await post(client, auth, "/settings/taxes/cash-basis/confirm",
                      {"binding": binding, "idempotency_key": key or uuid.uuid4().hex})


async def test_cash_basis_cutoff_catchup_confirmed(client, session):
    """The catch-up lists the tax still pending on documents whose cut-off has passed and moves
    nothing until confirmed. A preview made stale by a later payment is refused, as is a
    cut-off inside a locked period; the confirmed move leaves documents whose cut-off is still ahead alone. With nothing past its cut-off the preview
    says so and there is nothing to confirm, an old document paid in full included. A confirm
    retried with the same key answers as the first and posts nothing more."""
    auth, caja = await _cash_company(client, session)
    old = await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, caja)],
                                                  issue_date="2024-03-01"))
    ok(await pay(client, auth, old["id"], 605.0, date="2024-06-01"))
    recent = await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, caja)]))
    before = await roles(session, auth)

    preview = await _preview(client, auth)
    assert [(d["doc_id"], d["cutoff"], d["pending"]) for d in preview["documents"]] == \
        [(old["id"], "2025-12-31", 105.0)]
    assert await roles(session, auth) == before

    ok(await pay(client, auth, old["id"], 121.0, date="2025-06-01"))
    assert (await _confirm(client, auth, preview["fingerprint"])).status_code == 409
    ok(await post(client, auth, "/accounting/period-lock", {"lock_date": "2025-12-31"}))
    r = await _confirm(client, auth, (await _preview(client, auth))["fingerprint"])
    assert r.status_code == 422, r.text
    ok(await post(client, auth, "/accounting/period-lock", {"lock_date": None}))
    assert (await roles(session, auth)).get("tax_output_pending") == pytest.approx(-294.0, abs=0.01)
    binding, key = (await _preview(client, auth))["fingerprint"], uuid.uuid4().hex
    first = ok(await _confirm(client, auth, binding, key))
    assert first == {"entry_ids": [f"je:auto:{old['id']}:cashcutoff:0"]}
    assert (await roles(session, auth)).get("tax_output_pending") == pytest.approx(-210.0, abs=0.01)
    books = await roles(session, auth)
    assert ok(await _confirm(client, auth, binding, key)) == first
    assert await roles(session, auth) == books
    assert (await get(client, auth, recent["id"]))["amount_outstanding"] == 1210.0

    fresh, caja2 = await _cash_company(client, session)
    await finalized(client, fresh, await doc(client, fresh, "invoice", [line(1000.0, caja2)]))
    settled = await finalized(client, fresh, await doc(client, fresh, "invoice", [line(1000.0, caja2)],
                                                       issue_date="2024-03-01"))
    ok(await pay(client, fresh, settled["id"], 1210.0, date="2024-06-01"))
    empty = await _preview(client, fresh)
    assert empty["documents"] == [] and "No pending cash-basis tax at" in str(empty)
    r = await _confirm(client, fresh, empty["fingerprint"])
    assert r.status_code == 422, r.text


async def test_cash_basis_moves_keep_each_fund(client, session):
    """With funds on, each fund's pending tax moves with that fund's share of what is still
    owed, so every fund clears on its own: a bill whose two lines sit in two funds, paid in part,
    the payment voided, then paid in full; and an old invoice whose remainder posts at the cut-off,
    a payment after it moving none of that back."""
    from test_fund_movements import _setup

    buyer, caja = await _cash_company(client, session, "purchase")
    f = await _setup(client, buyer)
    bill = await finalized(client, buyer, await doc(client, buyer, "bill", [
        {**line(1000.0, caja), "fund_id": f["R"]}, {**line(333.33, caja), "fund_id": f["U1"]}]))
    issued = {f["R"]: 210.0, f["U1"]: 70.0}

    async def pending_follows_owed():
        state = await get(client, buyer, bill["id"])
        share = state["amount_outstanding"] / state["total"]
        held = await role_funds(session, buyer, "tax_input_pending")
        assert held.keys() <= {("tax_input_pending", fund) for fund in issued}
        for fund, tax in issued.items():
            assert held.get(("tax_input_pending", fund), 0) == pytest.approx(tax * share, abs=0.01)

    await pending_follows_owed()
    ok(await pay(client, buyer, bill["id"], 300.0))
    await pending_follows_owed()
    ok(await post(client, buyer, f"/docs/{bill['id']}/void-payment", {"payment_index": 0}))
    await pending_follows_owed()
    ok(await pay(client, buyer, bill["id"], (await get(client, buyer, bill["id"]))["amount_outstanding"]))
    assert await role_funds(session, buyer, "tax_input_pending") == {}
    assert await role_funds(session, buyer, "tax_input") == {("tax_input", fund): tax for fund, tax in issued.items()}

    seller, sale_caja = await _cash_company(client, session)
    g = await _setup(client, seller)
    old = await finalized(client, seller, await doc(client, seller, "invoice", [
        {**line(1000.0, sale_caja), "fund_id": g["R"]}, {**line(500.0, sale_caja), "fund_id": g["U1"]}],
        issue_date="2024-03-01"))
    ok(await pay(client, seller, old["id"], 605.0, date="2024-06-01"))
    ok(await _confirm(client, seller, (await _preview(client, seller))["fingerprint"]))
    assert await role_funds(session, seller, "tax_output_pending") == {}
    assert await role_funds(session, seller, "tax_output") == {("tax_output", g["R"]): -210.0,
                                                               ("tax_output", g["U1"]): -105.0}
    ok(await pay(client, seller, old["id"], 100.0))
    assert await role_funds(session, seller, "tax_output_pending") == {}
    assert await role_funds(session, seller, "tax_output") == {("tax_output", g["R"]): -210.0,
                                                               ("tax_output", g["U1"]): -105.0}


async def test_cash_basis_keeps_each_rate_in_its_fund_on_its_own_account(client, session):
    """Cash-basis tax is held and recognized in the fund of the line that charged it, on the account
    its own code makes it due on: line 1 of 1000 in fund R at 21% (the side's output tax account),
    line 2 of 1000 in fund U1 at 10% due on 2121, and line 3 of 1000 in fund U2 taxed on issue at
    21%. Pending holds 210 in R and 100 in U1 and nothing in U2, and once paid R has 210 on 2120 and
    U1 100 on 2121, nothing crossed: fund totals and account totals alone cannot tell this apart."""
    from test_fund_movements import _setup

    auth, caja = await _cash_company(client, session)
    ok(await post(client, auth, "/accounting/accounts", {"code": "2121", "name": "Output tax reduced",
                                                          "account_type": "liability", "parent_code": "2100"}))
    listed = ok(await client.get("/companies/me/taxes", headers=auth["headers"]))
    saved = await codes(client, auth, [*listed, code("IVA reducido caja", 10, "sales", cash_basis=True,
                                                     output_account="2121"), code("IVA 21", 21, "sales")], "sales")
    f = await _setup(client, auth)
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [
        {**line(1000.0, caja), "fund_id": f["R"]}, {**line(1000.0, saved["IVA reducido caja"]["id"]), "fund_id": f["U1"]},
        {**line(1000.0, saved["IVA 21"]["id"]), "fund_id": f["U2"]}]))
    assert inv["total"] == 3520.0
    named = {f["R"]: "R", f["U1"]: "U1", f["U2"]: "U2"}

    async def cells():
        held = await account_funds(session, auth, "2120", "2121", "2125")
        assert await unbalanced_entries(session, auth) == []
        return {(account, named.get(fund, fund)): v for (account, fund), v in held.items()}

    assert await cells() == {("2125", "R"): -210.0, ("2125", "U1"): -100.0, ("2120", "U2"): -210.0}
    ok(await pay(client, auth, inv["id"], 3520.0))
    assert await cells() == {("2120", "R"): -210.0, ("2121", "U1"): -100.0, ("2120", "U2"): -210.0}


async def test_cash_basis_bill_in_another_currency_returned_in_full_classifies_the_conversion_cent(client, session):
    """A bill in another currency with a tax due on issue beside a cash-basis tax books each at its
    own converted figure (1.23 and 2.59), a cent off the two converted together (3.83). Once all
    its goods have gone back, accounts payable holds nothing for the bill and that cent is a
    stock shrinkage loss, never an exchange difference."""
    from test_receipt_accounting import _receive, _return

    auth, caja = await _cash_company(client, session, "purchase")
    listed = ok(await client.get("/companies/me/purchasing-taxes", headers=auth["headers"]))
    vat = (await codes(client, auth, [*listed, code("IVA 10", 10, "purchase")], "purchase"))["IVA 10"]["id"]
    before = await roles(session, auth)
    sku = f"CB-{uuid.uuid4().hex[:6]}"
    bill = await finalized(client, auth, await doc(
        client, auth, "bill", [{**line(1.0, vat, caja, quantity=10), "sku": sku, "name": "Beads"}],
        currency="EUR", conversion_rate=1.234))
    ok(await _receive(client, auth, bill["id"], {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10}))
    lot = (await get(client, auth, bill["id"]))["received_item_ids"][0]
    for quantity in (4, 6):
        ok(await _return(client, auth, bill["id"], lot, quantity))
    after = await roles(session, auth)
    moved = {role: round(after.get(role, 0) - before.get(role, 0), 2) for role in {*before, *after}}
    assert (moved["payable"], moved["stock_shrinkage"]) == (0.0, 0.01), moved
    assert not any(amount for role, amount in moved.items() if role.startswith("fx_")), moved
    assert await unbalanced_entries(session, auth) == []

    # Two cash-basis lines (2 and 4 EUR at 21%) book pending tax of 0.52 and 1.04, a cent off the
    # two converted together (1.55). Sent back in three returns, the last takes off what the bill
    # pended less what the earlier returns took, so nothing stays on input tax or pending.
    before = await roles(session, auth)
    skus = [f"CB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    bill = await finalized(client, auth, await doc(
        client, auth, "bill", [{**line(1.0, caja, quantity=q), "sku": s, "name": "Beads"} for s, q in zip(skus, (2, 4))],
        currency="EUR", conversion_rate=1.234))
    for i, (s, q) in enumerate(zip(skus, (2, 4))):
        ok(await _receive(client, auth, bill["id"], {"po_line_index": i, "sku": s, "name": "Beads", "quantity_received": q}))
    lots = (await get(client, auth, bill["id"]))["received_item_ids"]
    for lot, quantity in ((lots[0], 2), (lots[1], 1), (lots[1], 3)):
        ok(await _return(client, auth, bill["id"], lot, quantity))
    after = await roles(session, auth)
    moved = {role: round(after.get(role, 0) - before.get(role, 0), 2) for role in {*before, *after}}
    assert (moved.get("tax_input_pending", 0), moved.get("tax_input", 0), moved["payable"]) == (0.0, 0.0, 0.0), moved
    assert await unbalanced_entries(session, auth) == []


async def test_cash_basis_credit_moves_only_the_tax_the_note_carries(client, session):
    """A credit note settles the tax it carries itself, never a share of the invoice's: on an
    invoice of 1000 at a cash-basis 21% beside 1000 untaxed (2210, unpaid), crediting the untaxed
    line moves no tax (all 210 is still owed by the customer), and crediting the taxed line clears
    the invoice's pending tax with nothing recognized net. Both leave the same total, so only the
    split tells them apart. A note issued against the invoice does the same as one applied to it, a
    note applied in part settles that part of its tax (the rest waits on the note until it is used),
    a payment after a credit moves the tax share of what is still owed, and a supplier credit note
    on a bill does the same with input tax."""
    async def credited(side: str, note_lines, apply: float | None = None, against: bool = False):
        auth, caja = await _cash_company(client, session, side)
        kind, note_kind, path = (("invoice", "credit_note", "apply-to-invoice") if side == "sales"
                                 else ("bill", "debit_note", "apply-to-bill"))
        target = await finalized(client, auth, await doc(client, auth, kind, [line(1000.0, caja), line(1000.0)]))
        assert target["total"] == 2210.0
        lines = [line(1000.0, *([caja] if taxed else [])) for taxed in note_lines]
        note = await finalized(client, auth, await doc(client, auth, note_kind, lines,
                                                       **({"original_doc_id": target["id"]} if against else {})))
        if not against:
            ok(await post(client, auth, f"/docs/{note['id']}/{path}", {
                "target_doc_id": target["id"], "amount": apply or note["total"],
                "idempotency_key": uuid.uuid4().hex}))
        return auth, target["id"]

    async def split(auth, side: str = "sales"):
        books = await roles(session, auth)
        pending, due = ("tax_output_pending", "tax_output") if side == "sales" else ("tax_input_pending", "tax_input")
        return pytest.approx((books.get(pending, 0), books.get(due, 0)), abs=0.005)

    auth, inv = await credited("sales", [False])
    assert await split(auth) == (-210.0, 0.0)
    ok(await pay(client, auth, inv, 605.0))
    assert await split(auth) == (-105.0, -105.0)
    auth, _ = await credited("sales", [True])
    assert await split(auth) == (0.0, 0.0)
    auth, _ = await credited("sales", [False], against=True)
    assert await split(auth) == (-210.0, 0.0)
    auth, inv = await credited("sales", [True], apply=605.0)
    assert await split(auth) == (0.0, 0.0)
    ok(await pay(client, auth, inv, 1605.0))
    assert await split(auth) == (105.0, -105.0)
    auth, _ = await credited("purchase", [False])
    assert await split(auth, "purchase") == (210.0, 0.0)
    auth, _ = await credited("purchase", [True])
    assert await split(auth, "purchase") == (0.0, 0.0)


@pytest.mark.parametrize("own", [True, False], ids=["own-account", "one-account"])
async def test_cash_basis_credit_moves_the_tax_on_the_account_of_its_own_rate(client, session, own):
    """With two cash-basis rates on one invoice, the 10% one posting to its own account or to the
    output tax account with the 21% one, a credit note on the line of one rate moves that rate's
    tax only: crediting the 10% line of 1000 at 21% and 1000 at 10% (2310, unpaid) recognizes
    nothing, and paying the 1210 still owed recognizes the 210 of the 21% rate alone. What fell due
    is read rate by rate (share_due_in), so the 10% rate is wholly due and the 21% one not at all
    until the payment, also when both rates are due on one account."""
    from celerp.models.projections import Projection
    from celerp.services.account_roles import current_settings
    from celerp.services.cash_basis import share_due_in

    auth, caja = await _cash_company(client, session)
    if own:
        ok(await post(client, auth, "/accounting/accounts", {"code": "2121", "name": "Output tax reduced",
                                                              "account_type": "liability", "parent_code": "2100"}))
    listed = ok(await client.get("/companies/me/taxes", headers=auth["headers"]))
    red = (await codes(client, auth, [*listed, code("IVA reducido caja", 10, "sales", cash_basis=True,
                                                   **({"output_account": "2121"} if own else {}))],
                       "sales"))["IVA reducido caja"]["id"]
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, caja), line(1000.0, red)]))
    assert inv["total"] == 2310.0
    note = await finalized(client, auth, await doc(client, auth, "credit_note", [line(1000.0, red)]))
    ok(await post(client, auth, f"/docs/{note['id']}/apply-to-invoice", {
        "target_doc_id": inv["id"], "amount": note["total"], "idempotency_key": uuid.uuid4().hex}))
    reduced = ("2121",) if own else ()

    async def accounts():
        books = await account_balances(session, auth)
        assert await unbalanced_entries(session, auth) == []
        return pytest.approx(tuple(books.get(c, 0) for c in ("2125", "2120", *reduced)), abs=0.005)

    async def due() -> list[tuple[str, float]]:
        session.expire_all()
        state = (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": inv["id"]})).state
        settings = await current_settings(session, auth["company_id"])
        shares = await share_due_in(session, auth["company_id"], settings, inv["id"], state, ("0001-01-01", "9999-12-31"))
        return sorted((key[0], round(float(v), 4)) for key, v in shares.items())

    assert await accounts() == (-210.0, 0.0, *(0.0 for _ in reduced))
    assert await due() == sorted([(caja, 0.0), (red, 1.0)])
    ok(await pay(client, auth, inv["id"], 1210.0))
    assert await accounts() == (0.0, -210.0, *(0.0 for _ in reduced))
    assert await due() == sorted([(caja, 1.0), (red, 1.0)])


async def test_cash_basis_supplier_return_settles_the_tax_of_the_goods_sent_back(client, session):
    """Goods sent back take their own cash-basis tax off the bill's pending input tax, and what stays
    pending is the tax share of what the bill still owes of what the returns left. On a bill of 10 at
    100 under a cash-basis 21% (1210): sending 5 back unpaid leaves 105 pending and nothing recognized,
    and the other 5 leave nothing at all; paid 300 first, the 5 leave 52.93 pending and the 52.07
    recognized for the payment; paid in full, they take 105 back off the input tax recognized, and
    voiding the vendor credit memo the return raised puts it back. Untaxed goods sent back move no
    tax: on a bill with an untaxed line beside the taxed one, a payment after they go back moves the
    tax share of what is still owed (855 of 1710 recognizes 105)."""
    from test_receipt_accounting import _receive, _return

    async def returned(lines, paid: float | None = None, back=((0, 5),)):
        auth, caja = await _cash_company(client, session, "purchase")
        skus = [f"CB-{uuid.uuid4().hex[:6]}" for _ in lines]
        bill = await finalized(client, auth, await doc(client, auth, "bill", [
            {**line(100.0, *([caja] if taxed else []), quantity=10), "sku": sku, "name": sku}
            for taxed, sku in zip(lines, skus)]))
        ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": 10}
                                                      for i, sku in enumerate(skus))))
        if paid:
            ok(await pay(client, auth, bill["id"], paid))
        lots = (await get(client, auth, bill["id"]))["received_item_ids"]
        results = [ok(await _return(client, auth, bill["id"], lots[i], quantity)) for i, quantity in back]
        return auth, bill["id"], results

    async def split(auth):
        books = await roles(session, auth)
        assert await unbalanced_entries(session, auth) == []
        return pytest.approx((books.get("tax_input_pending", 0), books.get("tax_input", 0)), abs=0.005)

    auth, _, _ = await returned([True])
    assert await split(auth) == (105.0, 0.0)
    auth, _, _ = await returned([True], back=((0, 5), (0, 5)))
    assert await split(auth) == (0.0, 0.0)
    auth, _, _ = await returned([True], paid=300.0)
    assert await split(auth) == (52.93, 52.07)
    auth, _, [result] = await returned([True], paid=1210.0)
    assert await split(auth) == (0.0, 105.0)
    ok(await post(client, auth, f"/docs/{result['supplier_credit_doc_id']}/void", {}))
    assert await split(auth) == (0.0, 210.0)
    auth, bill, _ = await returned([False, True])
    assert await split(auth) == (210.0, 0.0)
    ok(await pay(client, auth, bill, 855.0))
    assert await split(auth) == (105.0, 105.0)



async def test_cash_basis_supplier_return_of_one_rate_leaves_the_other_rate_alone(client, session):
    """Goods of one cash-basis rate sent back take that rate's tax off its own account only: a bill
    of 10 at 100 under the 21% code (the side's input tax account) and 10 at 100 under a 10% code due
    on 1159 (2310), all of the 10% goods sent back, then the 1210 still owed paid: 1159 holds nothing
    and the input tax account the whole 210, with nothing left pending."""
    from test_receipt_accounting import _receive, _return

    auth, caja = await _cash_company(client, session, "purchase")
    ok(await post(client, auth, "/accounting/accounts", {"code": "1159", "name": "Input tax reduced",
                                                          "account_type": "asset"}))
    listed = ok(await client.get("/companies/me/purchasing-taxes", headers=auth["headers"]))
    red = (await codes(client, auth, [*listed, code("IVA reducido caja", 10, "purchase", cash_basis=True,
                                                   input_account="1159")], "purchase"))["IVA reducido caja"]["id"]
    skus = [f"CB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    bill = await finalized(client, auth, await doc(client, auth, "bill", [
        {**line(100.0, c, quantity=10), "sku": sku, "name": sku} for c, sku in zip((caja, red), skus)]))
    assert bill["total"] == 2310.0
    ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": 10}
                                                  for i, sku in enumerate(skus))))
    ok(await _return(client, auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"][1], 10))
    assert (await get(client, auth, bill["id"]))["amount_outstanding"] == 1210.0

    async def accounts():
        books, held = await account_balances(session, auth), await roles(session, auth)
        assert await unbalanced_entries(session, auth) == []
        return pytest.approx((held.get("tax_input_pending", 0), held.get("tax_input", 0), books.get("1159", 0)),
                             abs=0.005)

    assert await accounts() == (210.0, 0.0, 0.0)
    ok(await pay(client, auth, bill["id"], 1210.0))
    assert await accounts() == (0.0, 210.0, 0.0)


async def test_what_an_issue_put_pending_is_read_from_its_latest_life():
    """A revert to draft starts a new cycle of the issue (fin, fin:1, ...), a restore a new copy of
    one (...:unvoid:n); the share of cash-basis tax due is read against the latest life, voided or
    not, of each family: the highest cycle, then copy, never a draft and never a second life."""
    from types import SimpleNamespace

    from celerp.services.cash_basis import _latest_lives

    p = "je:auto:doc:X:"
    rows = [SimpleNamespace(entity_id=p + s, state={"status": st}) for s, st in (
        ("fin", "void"), ("fin:unvoid:1", "void"), ("fin:unvoid:2", "void"), ("fin:1", "void"),
        ("fin:1:unvoid:1", "posted"), ("fin:2", "draft"), ("bill", "void"))]
    assert _latest_lives(p, rows) == {p + "fin:1:unvoid:1", p + "bill"}
    assert _latest_lives(p, rows[:4]) == {p + "fin:1"}
