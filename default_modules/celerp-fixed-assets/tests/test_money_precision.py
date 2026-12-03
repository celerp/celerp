# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Asset money at the books' currency precision.

Every amount the register stores is rounded once, with the canonical money rules, to the
precision of the currency the books are kept in: two places for USD, none for JPY, three
for KWD and four for CLF. What an asset records equals what its journal posts, and what
the API returns is the stored amount at that precision, never a two-place rendering of it.
Each company here is a demo company whose books are set to the currency before its demo
records are imported.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from fa_fixtures import FA, start_demo
from test_runs import _contributed, _managed_from, _movements, _run
from test_sales import _assert_clearing, _credit, _doc, _finalize, _sale, _sell

D = Decimal
MODULE_JE = "je:mod:celerp-fixed-assets:"


def _places(text: str) -> int:
    return len(text.split(".", 1)[1]) if "." in text else 0


async def _demo(client, session, currency: str) -> FA:
    return await start_demo(client, session, currency)


async def _acquisition(fa: FA, asset_id: str) -> dict:
    short = asset_id.removeprefix("fa:asset:")
    (je,) = [je for je in await fa.module_journals() if je["entity_id"].startswith(f"{MODULE_JE}asset:{short}:acq:")]
    return je


def test_money_text_keeps_currency_precision():
    from celerp.services.money import money_text

    assert money_text(D("100.125"), "KWD") == "100.125"
    assert money_text("1000003", "JPY") == "1000003"
    assert money_text(D("100.12345"), "CLF") == "100.1235"
    assert money_text(D("100.005"), "USD") == "100.01"
    assert money_text(None, "USD") == "0.00"
    # What is stored reads back as the same amount.
    for value, currency in (("100.125", "KWD"), ("1000003", "JPY"), ("100.1235", "CLF"), ("0.10", "USD")):
        assert D(json.loads(json.dumps({"v": money_text(value, currency)}))["v"]) == D(value)


@pytest.mark.parametrize("currency", ["KWD", "JPY"])
async def test_f01_sample_bills_follow_the_books_currency(client, session, currency):
    """Setting the books' currency before the company keeps books of its own brings the
    sample asset bills along, so their lines can be registered at their sample figures."""
    fa = await _demo(client, session, currency)
    bills = [d for d in await fa.entities("doc") if d.get("doc_type") == "bill"]
    assert len(bills) == 4 and {b["currency"] for b in bills} == {currency}
    van = await fa.line("Delivery van")
    assert D(van["amount"]) == D("32000")
    # Changing it again before any books of its own follows again; the bills stay four.
    await fa.ok(await fa.client.patch("/companies/me/books", headers=fa.h, json={"currency": "USD"}))
    bills = [d for d in await fa.entities("doc") if d.get("doc_type") == "bill"]
    assert len(bills) == 4 and {b["currency"] for b in bills} == {"USD"}


@pytest.mark.parametrize("currency,cost", [("USD", "100.01"), ("JPY", "1000003"), ("KWD", "100.126")])
async def test_f01_contributed_cost_equals_journal(client, session, currency, cost):
    """A cost entered at the currency's precision is kept as typed, and the asset, its
    movement and its journal all hold that one amount."""
    fa = await _demo(client, session, currency)
    await _managed_from(fa)
    class_id = (await fa.classes())["Vehicles"]["id"]
    body = {"kind": "contributed", "class_id": class_id, "name": "Car", "available_date": "2026-01-15",
            "cost": cost, "credit_account": "3100"}
    preview = await fa.ok(await fa.post("/assets", {**body, "preview": True, "op_key": "c-1"}))
    assert preview["assets"][0]["cost"] == cost
    assert preview["journals"][0]["lines"][0]["debit"] == cost
    done = await fa.operate("/assets", body, key="c-2")
    car = done["assets"][0]["id"]
    (mv,) = await _movements(fa, car)
    assert mv["amounts"]["cost"] == cost
    je = await _acquisition(fa, car)
    assert D(str(je["entries"][0]["debit"])) == D(cost)
    asset = await fa.asset(car)
    assert D(asset["cost"]) == D(cost) and D(asset["nbv"]) == D(cost)
    await fa.fold_matches(car)


def _minor_unit(r) -> bool:
    return r.status_code == 422 and r.json()["detail"].get("message_key") == "acct.err_amount_minor_unit"


@pytest.mark.parametrize("currency,finer", [("USD", "1000.005"), ("JPY", "1000.5"), ("KWD", "1000.0005")])
async def test_an_amount_finer_than_the_currency_is_refused_at_every_door_never_rounded(client, session, currency,
                                                                                         finer):
    """A cost, a fair value, a replaced part's estimate, an insured value and a sale price typed
    finer than the books' currency are refused by name, never rounded into another figure, and
    nothing is recorded."""
    fa = await _demo(client, session, currency)
    await _managed_from(fa)
    classes = await fa.classes()
    car = await _contributed(fa)
    land = await _contributed(fa, "Plot", cls="Land", cost="600")
    before = await _movements(fa, car), await _movements(fa, land)
    doors = [
        ("/assets", {"kind": "contributed", "class_id": classes["Vehicles"]["id"], "name": "Car",
                     "available_date": "2026-01-15", "cost": finer, "credit_account": "3100", "preview": True}),
        (f"/classes/{classes['Land']['id']}/revalue", {"date": "2026-03-31", "preview": True,
                                                       "rows": [{"asset_id": land, "fair_value": finer,
                                                                 "basis": "Valuer report"}]}),
        (f"/assets/{car}/add", {"kind": "replacement", "date": "2026-06-30", "amount": "4000",
                                "credit_account": "3100", "name": "Engine", "life_months": 36,
                                "replaced": {"estimate": finer}, "preview": True}),
        (f"/assets/{car}/reminders", {"kind": "insurance", "insurer": "Mutual", "policy": "P-1",
                                      "insured_value": finer, "due": "2026-12-31"}),
        (f"/assets/{car}/sell", {"date": "2026-05-20", "price": finer, "contact_id": await fa.buyer(),
                                 "preview": True}),
    ]
    for i, (path, body) in enumerate(doors):
        r = await fa.post(path, {**body, "op_key": f"m-{i}"})
        assert _minor_unit(r), (path, r.status_code, r.text[:300])
    assert (await _movements(fa, car), await _movements(fa, land)) == before
    assert not (await fa.asset(car)).get("sale")


async def test_f01_jpy_run_and_sale_have_no_fraction(client, session):
    fa = await _demo(client, session, "JPY")
    await _managed_from(fa)
    car = await _contributed(fa, cost="1000003")
    preview = await fa.ok(await fa.post("/runs", {"month": "2026-03", "preview": True, "op_key": "r-p"}))
    totals = [m["total"] for m in preview["months"]]
    assert totals and all(_places(t) == 0 for t in totals), totals
    assert _places(preview["total"]) == 0
    await _run(fa, "2026-03")
    sell = await fa.ok(await fa.post(f"/assets/{car}/sell", {"date": "2026-05-20", "price": "500000",
                                                            "contact_id": await fa.buyer(), "preview": True,
                                                            "op_key": "s-p"}))
    assert sell["price"] == "500000" and _places(sell["carrying_amount"]) == 0
    inv = await _sell(fa, car, price="500000")
    await _finalize(fa, inv)
    sale = await _sale(fa, car)
    assert sale["proceeds"] == "500000" and sale["remaining"] == "500000"
    await _assert_clearing(fa, car, "500000")
    await fa.fold_matches(car)


async def test_f01_kwd_sale_credit_return_and_refinalize_keep_three_places(client, session):
    """A KWD sale of 100.125 keeps its third place through the sale, a partial credit, the
    return of what is left, and the sale restored when the return is voided."""
    fa = await _demo(client, session, "KWD")
    await _managed_from(fa)
    car = await _contributed(fa)
    preview = await fa.ok(await fa.post("/runs", {"month": "2026-03", "preview": True, "op_key": "r-p"}))
    assert [m["total"] for m in preview["months"]] == ["200.000", "200.000", "200.000"]
    assert preview["total"] == "600.000"
    await _run(fa, "2026-03")
    inv = await _sell(fa, car, price="100.125")
    await _finalize(fa, inv)
    sale = await _sale(fa, car)
    assert (sale["proceeds"], sale["credited"], sale["remaining"]) == ("100.125", "0.000", "100.125")
    assert (await fa.state(car))["sale"]["proceeds"] == "100.125"
    assert all(_places(ln[k]) == 3 for ln in sale["journal"]["lines"] for k in ("debit", "credit"))
    await _assert_clearing(fa, car, "100.125")

    cn = await _credit(fa, inv, "0.125")
    sale = await _sale(fa, car)
    assert sale["credit_notes"][0]["amount"] == "0.125"
    assert (sale["credited"], sale["remaining"]) == ("0.125", "100.000")
    await _assert_clearing(fa, car, "100.000")

    back = await fa.ok(await fa.post(f"/assets/{car}/sale/credit", {
        "kind": "returned", "date": "2026-07-05", "preview": True, "op_key": "ret-p"}))
    assert back["amount"] == "100.000" and back["remaining"] == "100.000"
    ret = await fa.operate(f"/assets/{car}/sale/credit", {"kind": "returned", "date": "2026-07-05"}, key="ret")
    await _finalize(fa, ret["credit_note_id"])
    await _assert_clearing(fa, car, "0")
    got = await fa.asset(car)
    assert got["status"] == "active" and got["sale"]["credits"][ret["credit_note_id"]]["amount"] == "100.000"
    await fa.fold_matches(car)

    await fa.ok(await _doc(fa, ret["credit_note_id"], "void"))
    sale = await _sale(fa, car)
    assert sale["state"] == "sold" and sale["proceeds"] == "100.125" and sale["remaining"] == "100.000"
    await _assert_clearing(fa, car, "100.000")
    await fa.ok(await _doc(fa, cn, "void"))
    await _assert_clearing(fa, car, "100.125")
    await fa.fold_matches(car)
    assert D(await fa.balance("1160")) == 0


UNKEPT = "99999999999999.99"  # a float reads it back as 99999999999999.98
KEPT = "99999999999999.97"  # sixteen digits a float keeps


async def _refused_naming(fa: FA, path: str, body: dict, figure: str) -> None:
    from ui.i18n import refusal_text

    got = await fa.post(path, {**body, "preview": True, "op_key": f"r-{len(figure)}"})
    assert got.status_code == 422 and figure in refusal_text(got.json()["detail"]), got.text[:300]
    assert "worked out" not in refusal_text(got.json()["detail"])


@pytest.mark.parametrize("figure", [UNKEPT, "1000000000000000"])
async def test_a_typed_figure_the_books_cannot_store_is_refused_naming_it_at_every_door(fa, figure):
    """A sale price, a credit of part of it and a contributed cost are stored exactly as typed or
    refused naming the figure as typed, never stored a cent short."""
    await _managed_from(fa)
    class_id = (await fa.classes())["Vehicles"]["id"]
    await _refused_naming(fa, "/assets", {"kind": "contributed", "class_id": class_id, "name": "Car",
                                          "available_date": "2026-01-15", "cost": figure,
                                          "credit_account": "3100"}, figure)
    car = await _contributed(fa)
    await _refused_naming(fa, f"/assets/{car}/sell", {"date": "2026-05-20", "price": figure,
                                                      "contact_id": await fa.buyer()}, figure)
    assert not (await fa.asset(car)).get("sale")
    inv = await _sell(fa, car, price="99999999999999.9")
    await _finalize(fa, inv)
    await _refused_naming(fa, f"/assets/{car}/sale/credit", {"kind": "adjust", "amount": figure,
                                                             "date": "2026-06-10"}, figure)


async def test_a_kept_sixteen_digit_price_reaches_the_invoice_as_typed(fa):
    await _managed_from(fa)
    car = await _contributed(fa)
    shown = await fa.ok(await fa.post(f"/assets/{car}/sell", {"date": "2026-05-20", "price": KEPT,
                                                              "contact_id": await fa.buyer(), "preview": True,
                                                              "op_key": "k-p"}))
    # The gain worked out from it is the price less what the asset carries, as before.
    assert D(shown["gain_or_loss"]) == D(KEPT) - D(shown["carrying_amount"])
    inv = await _sell(fa, car, price=KEPT)
    (line,) = (await fa.state(inv))["line_items"]
    assert repr(line["unit_price"]) == KEPT and (await fa.asset(car))["sale"]["price"] == KEPT
    await _finalize(fa, inv)
    assert (await fa.asset(car))["disposal"]["gain_or_loss"] == shown["gain_or_loss"]


async def test_a_reissued_sale_price_the_books_cannot_store_is_refused_naming_it(fa):
    """A sale price read back for a new draft goes through the same storage check."""
    from celerp.models.projections import Projection
    from ui.i18n import refusal_text

    await _managed_from(fa)
    car = await _contributed(fa)
    inv = await _sell(fa, car)
    assert (await fa.client.delete(f"/docs/{inv}", headers=fa.h)).status_code == 200
    row = await fa.session.get(Projection, {"company_id": fa.auth["company_id"], "entity_id": car})
    row.state = {**row.state, "sale": {**row.state["sale"], "price": UNKEPT}}
    await fa.session.commit()
    got = await fa.post(f"/assets/{car}/sale/reissue", {"preview": True, "op_key": "re-p"})
    assert got.status_code == 422 and UNKEPT in refusal_text(got.json()["detail"]), got.text[:300]


@pytest.mark.parametrize("text", ["12_50", "1_234.56", "nan", "-Infinity", "1e3", "12 50", "12,50"])
def test_a_typed_figure_that_is_no_money_number_is_refused_naming_its_field(text):
    """setup.number reads typed text through money's one reader: it never reads another number."""
    from fastapi import HTTPException

    from celerp_fixed_assets.setup import number

    with pytest.raises(HTTPException) as refused:
        number(text, "Price")
    assert refused.value.detail["message_key"] == "fixed_assets.err_not_number"
    assert refused.value.detail["params"]["field"] == "Price"
    assert number("1,234.56", "Price") == Decimal("1234.56") and number(12.5, "Price") == Decimal("12.5")
