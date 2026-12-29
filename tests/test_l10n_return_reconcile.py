# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A return's boxes reconcile to the tax accounts on the posting's own basis: every posting path
(charged, self-assessed, withholding beside VAT, foreign currency, cash basis paid in part,
shipping and document taxes, credit notes, voids and re-posts) leaves a period whose boxes,
excluded lines and settlements add up to the tax accounts' movement, so a correct period files."""
from __future__ import annotations

import uuid

import pytest
from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import ISSUE, code, codes, every_path, get, ok, pay, post
from test_l10n_tax_returns import _es, _file, _issued, _path, _prepare, _return, day, line, period
from test_receipt_accounting import _receive, _return as _return_goods

OUTPUT = "2120"


async def _ph(client, session, currency: str = "USD") -> tuple[dict, dict]:
    auth = await zz_company(client, session, "zzPH", currency)
    sales = await codes(client, auth, [
        code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
        code("VAT 5", 5, "sales", report_tags=["ph_output_vat"]),
        code("WHT 2", 2, "sales", "withholding", withholding_point="document", report_tags=["ph_output_vat"]),
        code("WHT pay 1", 1, "sales", "withholding", withholding_point="payment", report_tags=["ph_output_vat"])])
    buy = await codes(client, auth, [
        code("Input VAT 12", 12, "purchase", report_tags=["ph_input_vat"]),
        code("RC 12", 12, "purchase", "reverse_charge", report_tags=["ph_input_vat"]),
        code("Import 12", 12, "purchase", "self_assessed_import", report_tags=["ph_input_vat"])], "purchase")
    return auth, {"vat": sales["VAT 12"]["id"], "vat5": sales["VAT 5"]["id"], "wht": sales["WHT 2"]["id"],
                  "wht_pay": sales["WHT pay 1"]["id"], "input": buy["Input VAT 12"]["id"], "rc": buy["RC 12"]["id"],
                  "import": buy["Import 12"]["id"]}


def _balanced(ret: dict) -> None:
    assert ret["unreconciled"] is None, ret["reconciliation"]


async def test_self_assessed_bills_reconcile_and_file(client, session, zz_modules):
    """A reverse-charge or self-assessed import bill books its tax as output and input both: the
    boxes count it on both sides, so the period files."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _issued(client, auth, "bill", [line(200.0, c["rc"]), line(50.0, c["input"])], day())
    await _issued(client, auth, "bill", [line(300.0, c["import"])], day())
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"]["boxes"] == 12.0 + 24.0 + 36.0, ret["reconciliation"]
    assert ret["reconciliation"]["tax_input"]["boxes"] == 6.0 + 24.0 + 36.0, ret["reconciliation"]
    _balanced(ret)
    assert ret["fileable"] is True
    ok(await _file(client, auth, "2550Q", period("zzPH"), ret["digest"]))


async def test_vat_settled_by_a_journal_reconciles_as_a_settlement(client, session, zz_modules):
    """Last quarter's VAT paid this quarter by a journal moves the tax account with no document:
    the return shows it as settled, beside the boxes, and the period files."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day(-2))
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "VAT paid for the previous quarter", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": OUTPUT, "debit": 12.0, "credit": 0.0},
                    {"account": "1111", "debit": 0.0, "credit": 12.0}]}))
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": -12.0,
                                                   "ledger": 0.0}, ret["reconciliation"]
    _balanced(ret)
    assert ret["fileable"] is True


async def test_foreign_documents_with_withholding_reconcile(client, session, zz_modules):
    """Foreign-currency invoices and a credit note with document withholding beside VAT, at rates
    whose conversion rounds: the boxes hold exactly the tax the entries booked."""
    auth, c = await _ph(client, session)
    for price, rate in ((0.05, 2.5), (0.3, 1.5), (1.25, 3.3), (0.07, 0.5), (10.05, 1.7), (3.33, 1.13)):
        await _issued(client, auth, "invoice", [line(price, c["vat"], c["wht"]), line(price, c["vat5"]),
                                                line(price * 3, c["vat"])], day(),
                      currency="EUR", conversion_rate=rate)
    await _issued(client, auth, "credit_note", [line(1.25, c["vat"], c["wht"]), line(0.33, c["vat5"])], day(),
                  currency="EUR", conversion_rate=1.37)
    await _issued(client, auth, "bill", [line(0.35, c["input"]), line(0.35, c["rc"])], day(),
                  currency="EUR", conversion_rate=1.37)
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    _balanced(ret)


async def test_cash_basis_paid_in_part_reconciles(client, session, zz_modules):
    """Three cash-basis lines of a tenth of a cent each way, a third paid: the boxes split the tax
    the settlement moved, never round each line's share apart."""
    auth, c = await _es(client, session)
    inv = await _issued(client, auth, "invoice", [line(0.48, c["caja"]), line(0.48, c["caja"]),
                                                   line(0.48, c["caja"])], day(0, 0))
    ok(await pay(client, auth, inv["id"], round(inv["total"] / 3, 2), date=day(0, 1)))
    ret = await _prepare(client, auth, "303", period("zzES", 0))
    _balanced(ret)
    assert ret["reconciliation"]["tax_output"]["boxes"] == ret["reconciliation"]["tax_output"]["ledger"] > 0


@pytest.mark.parametrize("issue,quarters", [(ISSUE, ("2026-Q4",)), ("2026-07-10", ("2026-Q3", "2026-Q4"))],
                         ids=["own_period", "later_period"])
async def test_every_posting_path_reconciles(client, session, zz_modules, issue, quarters):
    """Bills, supplier notes, invoices and credit notes through finalize, apply, pay with
    withholding, void payment, void and unvoid, revert and re-finalize, and the re-post of
    missing entries, with the notes and payments in the documents' own quarter or the next:
    every quarter of it reconciles."""
    auth, c = await _ph(client, session)
    await every_path(client, auth, sale=[c["vat"], c["wht"]], buy=[c["input"], c["rc"]], sale_wht=c["wht_pay"],
                     issue=issue)
    for quarter in quarters:
        _balanced(await _prepare(client, auth, "2550Q", quarter))


async def test_goods_returned_a_quarter_later_reconcile(client, session, zz_modules):
    """Goods sent back to the supplier of a bill issued two quarters ago: the input tax the return
    takes back counts this quarter as a row of that bill, its base in the same share, so the
    quarter reconciles and the bill's own quarter stays as it was."""
    auth, c = await _ph(client, session)
    sku = f"RR-{uuid.uuid4().hex[:6]}"
    bill = await _issued(client, auth, "bill", [{**line(140.0, c["input"]), "sku": sku, "name": "Beads",
                                                 "quantity": 10, "unit_price": 14.0}], day(-2))
    ok(await _receive(client, auth, bill["id"], {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                  "quantity_received": 10}))
    received = (await get(client, auth, bill["id"]))["received_item_ids"][0]
    ok(await _return_goods(client, auth, bill["id"], received, 4))
    before = await _prepare(client, auth, "2550Q", period("zzPH", -2))
    _balanced(before)
    assert before["reconciliation"]["tax_input"]["boxes"] == 16.8, before["reconciliation"]
    ret = await _prepare(client, auth, "2550Q", period("zzPH", 0))
    _balanced(ret)
    assert ret["reconciliation"]["tax_input"]["boxes"] == ret["reconciliation"]["tax_input"]["ledger"] == -6.72
    lines = [row for b in (await _return_box(client, auth, period("zzPH", 0), ret)) for row in b]
    assert [(row["doc_id"], row["base"], row["tax"]) for row in lines] == [(bill["id"], -56.0, -6.72)], lines


async def test_tax_a_journal_adds_with_no_document_is_a_line_to_mark(client, session, zz_modules):
    """Output tax a journal adds with no document is a line of its own the user classifies or
    excludes; excluded, the quarter reconciles and files."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "Output tax found late", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": OUTPUT, "debit": 0.0, "credit": 5.0},
                    {"account": "1111", "debit": 5.0, "credit": 0.0}]}))
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert [(row["ref_id"], row["tax"]) for row in ret["unclassified"]] == [("Output tax found late", 5.0)]
    assert ret["fileable"] is False
    row = ret["unclassified"][0]
    ret = ok(await post(client, auth, _path("2550Q", period("zzPH"), "lines/exclude"), {
        "doc_id": row["doc_id"], "line_index": row["line_index"], "digest": ret["digest"], "reason": "Found late"}))
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 5.0, "settled": 0.0, "ledger": 17.0}
    ready = await _prepare(client, auth, "2550Q", period("zzPH"))
    _balanced(ready)
    assert ready["fileable"] is True
    ok(await _file(client, auth, "2550Q", period("zzPH"), ready["digest"]))


async def _return_box(client, auth, quarter: str, ret: dict) -> list[list[dict]]:
    """The lines of every box of the quarter's return that holds tax."""
    return [(await _return(client, auth, "2550Q", quarter, box=b["box"]))["lines"] for b in ret["boxes"] if b["tax"]]


async def test_withholding_beside_vat_keeps_its_own_tax_in_the_box(client, session, zz_modules):
    """A withholding moves no tax account: the VAT row takes all the output tax the entry booked and
    the withholding row its own tax at the document's rate, so a foreign invoice's box holds both."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"], c["wht"])], day(), currency="EUR", conversion_rate=2)
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    lines = [row for rows in await _return_box(client, auth, period("zzPH"), ret) for row in rows]
    assert sorted(row["tax"] for row in lines) == [28.0], lines
    _balanced(ret)


async def test_a_tax_posting_to_its_own_account_takes_none_of_the_vat(client, session, zz_modules):
    """A tax whose code posts to an account outside the tax accounts books nothing there, so the VAT
    beside it keeps the whole output tax its entry booked."""
    auth, c = await _ph(client, session)
    levy = (await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                       code("Levy 3", 3, "sales", output_account="4100")]))
    await _issued(client, auth, "invoice", [line(100.0, levy["VAT 12"]["id"], levy["Levy 3"]["id"])], day())
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": 0.0,
                                                   "ledger": 12.0}, ret["reconciliation"]


async def test_a_negative_line_beside_a_positive_one_reconciles(client, session, zz_modules):
    """A document whose taxed lines go both ways (a line given back at a negative price) keeps each
    row's own tax: the movement cannot be spread by one sign, so the rows convert as charged."""
    auth, c = await _ph(client, session)
    await _issued(client, auth, "invoice", [line(100.0, c["vat"]), line(-20.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert ret["reconciliation"]["tax_output"]["boxes"] == 9.6, ret["reconciliation"]
    _balanced(ret)


async def test_a_missing_certificate_on_a_foreign_invoice_shows_in_the_companys_currency(client, session, zz_modules):
    """The withholding a customer kept on a foreign invoice's payment, listed while its certificate is
    missing, is in the company's currency at the invoice's rate."""
    auth, c = await _ph(client, session)
    inv = await _issued(client, auth, "invoice", [line(1000.0, c["vat"])], day(), currency="EUR", conversion_rate=2)
    ok(await pay(client, auth, inv["id"], 1110.0, [{"code_id": c["wht_pay"], "amount": 10.0}], date=day(days=20)))
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert [m["amount"] for m in ret["certificates_missing"]] == [20.0], ret["certificates_missing"]

