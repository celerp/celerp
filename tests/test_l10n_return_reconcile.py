# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A return's boxes reconcile to the tax accounts on the posting's own basis: every posting path
(charged, self-assessed, withholding beside VAT, foreign currency, cash basis paid in part,
shipping and document taxes, credit notes, voids and re-posts) leaves a period whose boxes,
excluded lines and settlements add up to the tax accounts' movement, so a correct period files."""
from __future__ import annotations

import uuid

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import code, codes, every_path, ok, pay
from test_l10n_tax_returns import _es, _file, _issued, _prepare, day, line, period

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


async def test_every_posting_path_reconciles(client, session, zz_modules):
    """Bills, supplier notes, invoices and credit notes through finalize, apply, pay with
    withholding, void payment, void and unvoid, revert and re-finalize, and the re-post of
    missing entries: the period of all of it reconciles."""
    auth, c = await _ph(client, session)
    await every_path(client, auth, sale=[c["vat"], c["wht"]], buy=[c["input"], c["rc"]], sale_wht=c["wht_pay"])
    ret = await _prepare(client, auth, "2550Q", "2026-Q4")
    _balanced(ret)
