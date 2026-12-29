# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Money input doors this PR opened: a received e-invoice term, a tax figure in a request and a tax
with no code. Each figure past the money limit is refused naming its field, and only a tax code
carries where a tax posts and how it is reported."""
from __future__ import annotations

from decimal import Decimal

import pytest

from l10n_b_support import zz_company
from tax_money_support import ISSUE, code, codes, doc, get, ok, patch_doc, pay
from test_l10n_exchange import _import, _refused_with_keyed_reason, ubl


def _refused(r, key: str) -> None:
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == key, r.text


async def _sale(client, auth, **fields):
    return await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "issue_date": ISSUE, "contact_name": "Buyer", **fields})


def test_einvoice_amount_past_money_limit_is_unreadable_naming_its_term():
    from celerp.exchange.en16931 import Unreadable, amount
    from celerp.schemas.numbers import MONEY_LIMIT

    assert amount(str(MONEY_LIMIT), "BT-146") == MONEY_LIMIT
    assert amount(f"-{MONEY_LIMIT}", "BT-146") == -MONEY_LIMIT
    for text in (f"{MONEY_LIMIT}.01", "1E30", "-1E30", "1E300"):
        with pytest.raises(Unreadable) as refused:
            amount(text, "BT-146")
        assert refused.value.refusal["message_key"] == "exchange.unreadable.past_money_limit"
        assert refused.value.refusal["params"]["term"] == "BT-146"


@pytest.mark.parametrize("price", ["1E30", "1E300"])
async def test_einvoice_priced_past_money_limit_is_refused_naming_the_term(client, session, price):
    import decimal

    auth = await zz_company(client, session, "zzPH", "EUR")
    with decimal.localcontext() as wide:
        wide.prec = 2000
        data = ubl(lines=((1, price, "x", 21),))
    r = await _import(client, auth, data)
    assert _refused_with_keyed_reason(r) == "exchange.unreadable.past_money_limit"


@pytest.mark.parametrize("field", ["rate", "amount", "base"])
async def test_line_tax_figure_past_money_limit_is_refused(client, session, field):
    auth = await zz_company(client, session, "zzPH", "USD")
    tax = {"code": "VAT", "rate": 12, field: 1e30}
    r = await _sale(client, auth, line_items=[{"description": "x", "quantity": 1, "unit_price": 100, "taxes": [tax]}])
    assert r.status_code == 422, r.text
    assert any(err["loc"][-1] == field for err in r.json()["detail"]), r.text


async def test_withheld_amount_past_money_limit_is_refused(client, session):
    auth = await zz_company(client, session, "zzPH", "USD")
    stored = await codes(client, auth, [code("VAT 12", 12, "sales"),
                                        code("WHT 2", 2, "sales", category="withholding", withholding_point="payment")])
    did = await doc(client, auth, "invoice", [{"description": "x", "quantity": 1, "unit_price": 100.0,
                                               "taxes": [{"code_id": stored["VAT 12"]["id"]}]}])
    ok(await client.post(f"/docs/{did}/finalize", headers=auth["headers"], json={}))
    r = await pay(client, auth, did, 10, withheld=[{"code_id": stored["WHT 2"]["id"], "amount": 1e30}])
    assert r.status_code == 422, r.text
    assert any(err["loc"][-1] == "amount" for err in r.json()["detail"]), r.text


@pytest.mark.parametrize("stray", [{"account": "1111"},
                                   {"category": "withholding", "withholding_point": "document"},
                                   {"cash_basis": True}, {"report_tags": ["box1"]}])
@pytest.mark.parametrize("where", ["line", "doc_taxes", "shipping_taxes"])
async def test_tax_with_no_code_cannot_carry_what_only_a_code_decides(client, session, stray, where):
    auth = await zz_company(client, session, "zzPH", "USD")
    tax = {"code": "VAT", "rate": 12, **stray}
    fields = {"line": {"line_items": [{"description": "x", "quantity": 1, "unit_price": 100, "taxes": [tax]}]},
              "doc_taxes": {"line_items": [{"description": "x", "quantity": 1, "unit_price": 100}], "doc_taxes": [tax]},
              "shipping_taxes": {"line_items": [{"description": "x", "quantity": 1, "unit_price": 100}],
                                 "shipping": 10, "shipping_taxes": [tax]}}[where]
    _refused(await _sale(client, auth, **fields), "documents.err_tax_needs_code")
    plain = {"code": "VAT", "rate": 12}
    fields = {**fields, **({"line_items": [{**fields["line_items"][0], "taxes": [plain]}]} if where == "line"
                           else {where: [plain]})}
    created = ok(await _sale(client, auth, **fields))
    document = await get(client, auth, created["id"])
    assert Decimal(str(document["tax"])) == (Decimal("1.20") if where == "shipping_taxes" else Decimal("12.00"))


@pytest.mark.parametrize("where", ["line", "doc_taxes", "shipping_taxes"])
async def test_company_tax_with_no_code_id_picked_on_a_page_is_accepted(client, session, where):
    """A company whose taxes are the starting list (no country, so no code ids) picks one on a
    document page: the page sends it as a line carries it (line_tax), with no report tags and no
    cash basis, which name nothing only a code decides, so the write is accepted."""
    import datetime as dt

    from celerp.tax_regimes import DEFAULT_REGIME, line_tax

    auth = await zz_company(client, session, "zzPH", "USD")
    picked = line_tax({**DEFAULT_REGIME["taxes"][0], "versions": [{"rate": 12.0}]}, dt.date.today(), "sales")
    assert picked["code_id"] is None and picked["report_tags"] == [] and picked["cash_basis"] is False
    item = {"description": "x", "quantity": 1, "unit_price": 100}
    fields = {"line": {"line_items": [{**item, "taxes": [picked]}]},
              "doc_taxes": {"line_items": [item], "doc_taxes": [picked]},
              "shipping_taxes": {"line_items": [item], "shipping": 10, "shipping_taxes": [picked]}}[where]
    created = ok(await _sale(client, auth, **fields))
    document = await get(client, auth, created["id"])
    assert Decimal(str(document["tax"])) == (Decimal("1.20") if where == "shipping_taxes" else Decimal("12.00"))


@pytest.mark.parametrize(("source", "note", "side"), [("invoice", "credit_note", "sales"),
                                                       ("bill", "debit_note", "purchase")])
async def test_note_carrying_its_documents_own_taxes_as_read_is_accepted(client, session, source, note, side):
    """A credit note made from an issued document taxed as a whole carries that document's own
    taxes as they were read back (the page's Create credit note): the write is accepted and the
    note charges the same tax."""
    auth = await zz_company(client, session, "zzPH", "USD")
    stored = await codes(client, auth, [code("VAT 12", 12, side)], side)
    did = await doc(client, auth, source, [{"description": "x", "quantity": 2, "unit_price": 100,
                                            "receive_as": "expense"}],
                    doc_taxes=[{"code": "VAT 12", "rate": 12, "code_id": stored["VAT 12"]["id"]}])
    ok(await client.post(f"/docs/{did}/finalize", headers=auth["headers"], json={}))
    read = await get(client, auth, did)
    lines = [{"description": "x", "quantity": 2, "unit_price": 100, "receive_as": "expense"}]
    created = ok(await client.post("/docs", headers=auth["headers"], json={
        "doc_type": note, "issue_date": ISSUE, "original_doc_id": did, "contact_id": read.get("contact_id"),
        "line_items": lines, "doc_taxes": read["doc_taxes"]}))
    assert Decimal(str((await get(client, auth, created["id"]))["tax"])) == Decimal("24.00")


async def test_document_tax_naming_a_code_takes_the_codes_account(client, session):
    auth = await zz_company(client, session, "zzPH", "USD")
    stored = await codes(client, auth, [code("VAT 12", 12, "sales")])
    forged = {"code": "VAT 12", "rate": 12, "code_id": stored["VAT 12"]["id"], "account": "1111"}
    _refused(await _sale(client, auth, line_items=[{"description": "x", "quantity": 1, "unit_price": 100}],
                         doc_taxes=[forged]), "documents.err_tax_from_code")
    created = ok(await _sale(client, auth, line_items=[{"description": "x", "quantity": 1, "unit_price": 100}],
                             doc_taxes=[{"code": "VAT 12", "rate": 12, "code_id": stored["VAT 12"]["id"]}]))
    document = await get(client, auth, created["id"])
    assert document["doc_taxes"][0]["code_id"] == stored["VAT 12"]["id"]
    assert document["doc_taxes"][0].get("account") != "1111"
    assert Decimal(str(document["tax"])) == Decimal("12.00")


async def test_tax_with_no_code_keeps_what_its_line_already_stored(client, session):
    """A write sending back a line as it read it (Use the rate in force) keeps an uncoded tax the
    line already stored with a field only a code decides; any other value is refused."""
    from celerp.models.projections import Projection

    auth = await zz_company(client, session, "zzPH", "USD")
    did = ok(await _sale(client, auth, line_items=[{"description": "x", "quantity": 1, "unit_price": 100,
                                                    "taxes": [{"code": "VAT", "rate": 12}]}]))["id"]
    row = await session.get(Projection, (auth["company_id"], did), populate_existing=True)
    lines = [dict(li) for li in row.state["line_items"]]
    lines[0]["taxes"] = [{**lines[0]["taxes"][0], "category": "standard"}]
    row.state = {**row.state, "line_items": lines}
    await session.commit()
    read = (await get(client, auth, did))["line_items"]
    ok(await patch_doc(client, auth, did, "line_items", read))
    moved = [{**read[0], "taxes": [{**read[0]["taxes"][0], "category": "reduced"}]}]
    _refused(await patch_doc(client, auth, did, "line_items", moved), "documents.err_tax_needs_code")
