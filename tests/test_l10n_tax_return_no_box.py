# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Lines in no box of a tax return: the list holds exactly the tax that still keeps the boxes short
of the tax accounts. The cause is the tax code (its report tags reach no box), so a credit takes
the tax off the list whether or not it names the invoice, a document credited in full is not
listed, a credit note is never listed against the tax it reverses, and what is left of a part
credit stays on the document that holds it."""
from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401
from tax_money_support import code, codes, line
from test_l10n_tax_returns import _issued, _prepare, day, period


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


async def test_credit_of_one_of_two_lists_only_the_open_one(client, session, zz_modules):
    auth, vat, stray, per = await _setup(client, session)
    first = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    second = await _issued(client, auth, "invoice", [line(100.0, stray)], day())
    await _issued(client, auth, "credit_note", [line(100.0, stray)], day(), original_doc_id=second["id"])
    ret = await _prepare(client, auth, "2550Q", per)
    assert not ret["fileable"] and _gap(ret) == 12.0
    assert [(r["ref_id"], r["tax"], r["step"]) for r in ret["unboxed"]] == [(first["ref_id"], 12.0, "credit")]
