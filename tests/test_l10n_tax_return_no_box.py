# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Lines in no box of a tax return: the list holds exactly the tax that still keeps the boxes short
of the tax accounts. The cause is the tax code (its report tags reach no box), so a credit takes
the tax off the list whether or not it names the invoice, a document credited in full is not
listed, a credit note is never listed against the tax it reverses, and what is left of a part
credit stays on the document that holds it."""
import uuid

import pytest
from l10n_b_support import ui, zz_company
from l10n_compliance_support import zz_modules  # noqa: F401
from tax_money_support import code, codes, line, ok, post
from test_l10n_tax_returns import TODAY, _file, _issued, _path, _ph, _prepare, _quarter, day, period


def _gap(ret, name="tax_output"):
    s = ret["reconciliation"][name]
    return round(s["ledger"] - s["boxes"] - s["excluded"] - s["settled"], 2)


async def _setup(client, session):
    auth = await zz_company(client, session, "zzPH", "USD")
    c = await codes(client, auth, [code("VAT 12", 12, "sales", report_tags=["ph_output_vat"]),
                                   code("Stray 12", 12, "sales", report_tags=["es_303_03"])])
    return auth, c["VAT 12"]["id"], c["Stray 12"]["id"], period("zzPH")


async def test_unlinked_full_credit_leaves_nothing_unboxed(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    before = await _prepare(client, auth, "2550Q", per)
    assert round(sum(r["tax"] for r in before["unboxed"]), 2) == _gap(before) == 12.0
    await _issued(client, auth, "credit_note", [line(100.0, stray)], day())
    await _issued(client, auth, "invoice", [line(100.0, vat)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["fileable"] and _gap(ret) == 0
    assert ret["unboxed"] == [], [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]]


async def test_linked_full_credit_leaves_nothing_unboxed(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    a = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(100.0, stray)], day(), original_doc_id=a["id"])
    await _issued(client, auth, "invoice", [line(100.0, vat)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["fileable"] and _gap(ret) == 0
    assert ret["unboxed"] == [], [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]]


async def test_partial_unlinked_credit_lists_the_residual(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    invoice = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(50.0, stray)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    assert not ret["fileable"] and _gap(ret) == 6.0
    assert [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]] == [(invoice["ref_id"], 6.0, "credit")]

    # A credit of part of a two-line invoice comes off its first line only: the second is listed whole.
    two = await _issued(client, auth, "invoice", [line(100.0, stray), line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(50.0, stray)], day(), original_doc_id=two["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert _gap(ret) == 24.0
    assert sorted((r["ref_id"], r["tax"]) for r in ret["unboxed"]) == sorted(
        [(invoice["ref_id"], 6.0), (two["ref_id"], 6.0), (two["ref_id"], 12.0)])


async def test_credit_of_one_of_two_lists_only_the_open_one(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    first = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    second = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(100.0, stray)], day(), original_doc_id=second["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert not ret["fileable"] and _gap(ret) == 12.0
    assert [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]] == [(first["ref_id"], 12.0, "credit")]


async def _adjust(client, auth, debit: str, credit: str, amount: float, memo: str) -> None:
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": memo, "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": debit, "debit": amount, "credit": 0.0},
                    {"account": credit, "debit": 0.0, "credit": amount}]}))


async def test_lowering_output_tax_with_nothing_carried_is_a_line_to_classify(client, session, zz_modules):
    """Tax taken off the output tax account with no document settles nothing when the account
    carried nothing into the period: it is a line the user classifies or excludes."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _adjust(client, auth, "2120", "4100", 5.0, "Tax down")
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"]["settled"] == 0.0, ret["reconciliation"]
    assert [u["ref_id"] for u in ret["unclassified"]] == ["Tax down"] and ret["fileable"] is False
    assert (await _file(client, auth, "2550Q", per, ret["digest"])).status_code == 409


async def test_writing_off_input_tax_is_not_a_settlement(client, session, zz_modules):
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "bill", [line(50.0, c["input"])], day())
    await _adjust(client, auth, "5100", "1150", 5.0, "Input written off")
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_input"]["settled"] == 0.0, ret["reconciliation"]
    assert [u["ref_id"] for u in ret["unclassified"]] == ["Input written off"] and ret["fileable"] is False


async def test_paying_the_tax_carried_into_the_period_settles_it(client, session, zz_modules):
    """The tax of the quarter before, paid from the bank in this one, clears the account: a
    settlement, whatever the amount, as the bank took it and no income or expense did."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day(-2))
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _adjust(client, auth, "2120", "1111", 12.0, "VAT paid")
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"] == {"boxes": 12.0, "excluded": 0.0, "settled": -12.0, "ledger": 0.0}
    assert ret["unclassified"] == [] and ret["fileable"] is True
    await _adjust(client, auth, "2120", "1111", 3.0, "Paid too much")
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"]["settled"] == -15.0, ret["reconciliation"]
    assert ret["unclassified"] == [] and ret["fileable"] is True


async def test_writing_off_tax_while_a_balance_is_carried_in_is_a_line_to_classify(client, session, zz_modules):
    """Last quarter's tax still stands on the account; tax moved to revenue is no settlement of it."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(1000.0, c["vat"])], day(-2))
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _adjust(client, auth, "2120", "4100", 5.0, "Tax down")
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"]["settled"] == 0.0, ret["reconciliation"]
    assert [(u["ref_id"], u["tax"]) for u in ret["unclassified"]] == [("Tax down", -5.0)]
    assert ret["fileable"] is False


async def test_offsetting_input_against_output_tax_in_the_period_settles_both(client, session, zz_modules):
    """The period's closing entry (output tax against input tax, the rest to the bank) settles
    both accounts by what the test posted and is no line of the return."""
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    await _issued(client, auth, "bill", [line(50.0, c["input"])], day())
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": day(), "memo": "VAT closed", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "2120", "debit": 12.0, "credit": 0.0}, {"account": "1150", "debit": 0.0, "credit": 6.0},
                    {"account": "1111", "debit": 0.0, "credit": 6.0}]}))
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["reconciliation"]["tax_output"]["settled"] == -12.0, ret["reconciliation"]
    assert ret["reconciliation"]["tax_input"]["settled"] == -6.0, ret["reconciliation"]
    assert ret["unclassified"] == [] and ret["fileable"] is True


async def test_unlinked_credit_of_the_newer_of_two_lists_the_older(client, session, zz_modules):
    """An unlinked credit takes its tax off the record of the same customer holding that much."""
    auth, vat, stray, per = await _setup(client, session)
    older = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "invoice", [line(200.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(200.0, stray)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    assert [(r["ref_id"], r["tax"], r["held"], r["step"]) for r in ret["unboxed"]] == [
        (older["ref_id"], 12.0, {"tax_output": 12.0}, "credit")]
    assert _gap(ret) == 12.0


async def test_credit_dated_after_the_period_leaves_the_invoice_listed_and_the_step_names_the_period(
        client, session, zz_modules):
    """Only a credit note dated inside the return's period takes the tax off it, so the way out
    names the period's days."""
    auth, vat, stray, per = await _setup(client, session)
    invoice = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(100.0, stray)], TODAY.isoformat(),
                  original_doc_id=invoice["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]] == [(invoice["ref_id"], 12.0, "credit")]
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409, r.text
    start, last = _quarter(-1)[1:3]
    step = r.json()["detail"]["also"][0]["params"]["step"]
    assert step["message_key"] == "tax_return.no_box_step_credit"
    assert (step["params"]["start"], step["params"]["end"]) == (start.isoformat(), last.isoformat()), step


async def test_unmark_on_a_line_to_credit_answers_with_its_own_step(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    invoice = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    row = ret["unboxed"][0]
    r = await post(client, auth, f"/tax-returns/2550Q/{per}/lines/unmark",
                   {"doc_id": row["doc_id"], "line_index": row["line_index"], "digest": ret["digest"]})
    detail = r.json()["detail"]
    assert r.status_code == 422 and detail["message_key"] == "tax_return.err_no_box", r.text
    assert detail["params"]["refs"] == invoice["ref_id"]
    assert detail["params"]["step"]["message_key"] == "tax_return.no_box_step_credit", r.text


async def test_unreconciled_refusal_states_its_figures_as_money(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    r = await _file(client, auth, "2550Q", per, ret["digest"])
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_unreconciled", r.text
    assert r.json()["detail"]["params"] == {"boxes": "$0.00", "ledger": "$12.00"}, r.text


async def test_credit_step_of_a_filed_return_names_the_lock_it_meets(client, session, zz_modules):
    """Filing locks the books through the period, so a credit memo dated inside it is refused
    until the lock date moves: the credit step says so and where, the page says the return
    cannot be amended (it is filed already), and the steps as named end in a recorded amendment."""
    auth, vat, stray, per = await _setup(client, session)

    async def lock(through):
        ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": through}))

    await _issued(client, auth, "invoice", [line(100.0, vat)], day())
    ret = await _prepare(client, auth, "2550Q", per)
    ok(await _file(client, auth, "2550Q", per, ret["digest"]))
    await lock(None)
    invoice = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await lock(ret["end"])

    ret = await _prepare(client, auth, "2550Q", per)
    assert [(r["ref_id"], r["step"]) for r in ret["unboxed"]] == [(invoice["ref_id"], "credit")]
    amend = _path("2550Q", per, "amend")
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Wrong code", "digest": ret["digest"]})
    assert r.status_code == 409, r.text
    [step] = [also["params"]["step"] for also in r.json()["detail"]["also"]]
    assert step["message_key"] == "tax_return.no_box_step_credit_amend", step
    assert step["params"]["place"]["message_key"] == "page.period_lock", step
    assert step["params"]["place"]["message"] in step["message"], step
    page = await ui(auth, "GET", f"/reports/tax-returns/2550Q/{per}")
    listed = page.text.split('id="tax-return-no-box-table"')[1].split("</table>")[0]
    assert f"move the lock date in {step['params']['place']['message']} first" in listed, listed
    assert "then Amend with the reason." in listed, listed
    assert "cannot be amended until" in page.text and "cannot be filed until" not in page.text, page.text

    # The credit memo the step asks for meets the lock, and is issued once the lock date moved.
    credit = {"doc_type": "credit_note", "issue_date": day(), "line_items": [line(100.0, stray)],
              "original_doc_id": invoice["id"]}
    r = await client.post("/docs", headers=auth["headers"], json=credit)
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "error.period_locked", r.text
    await lock(None)
    await _issued(client, auth, "credit_note", credit["line_items"], day(), original_doc_id=invoice["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert ret["unboxed"] == []
    r = await post(client, auth, amend, {"idempotency_key": uuid.uuid4().hex, "reason": "Wrong code", "digest": ret["digest"]})
    assert r.status_code == 200 and r.json()["status"] == "amended", r.text


@pytest.mark.parametrize("status", [None, "prepared", "rejected", "filed", "amended"])
@pytest.mark.parametrize("step", ["credit", "unmark"])
def test_no_box_step_ends_in_the_action_the_return_can_take(status, step):
    """A submitted return is amended, never filed again (err_overlap), so its step ends in Amend."""
    from celerp.compliance import returns

    ret = returns.Return("2550Q", "2026-Q3", "2026-07-01", "2026-09-30", [], {}, {"status": status}, "USD", None,
                          ("2026-07-01", "2026-09-30"))
    answer = returns._no_box(ret, ["INV-1"], step)["params"]["step"]
    submitted = status in ("filed", "amended")
    assert answer["message_key"] == f"tax_return.no_box_step_{step}" + ("_amend" if submitted else "")
    assert answer["message"].endswith("then Amend with the reason." if submitted else "then file again."), answer
