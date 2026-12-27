"""Receiving a customer return: the physical goods are entered per line, apart from the memo's
credit, and goods of a line already received in full come in again only when the user says they
are more goods (a repeat of the same request is answered once by its key)."""
from __future__ import annotations

import uuid

import pytest

from stock_books import assert_settled
from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _state
from test_credit_and_return_bounds import _cn, _no_sale, _return
from test_invoice_unshipped_books import _lot
from test_landed_cost_lineage import _location
from test_lot_value_boundary import GAIN, _role
from test_money_stock_and_contact_invariants import _account_net
from test_posting_roles_race_pg_draft import race  # noqa: F401  (race is a fixture)
from test_ui import ui_client  # noqa: F401  (ui_client is a fixture)

pytestmark = pytest.mark.asyncio


async def _sold_and_credited(client, auth, qty: float = 2, credited: float = 2) -> tuple[str, str, str]:
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, qty, 40.0 * qty)
    inv = await _invoice(client, auth, [(lot, sku, qty)])
    await _ship(client, auth, inv, lot)
    return sku, lot, await _cn(client, auth, inv, [{"sku": sku, "qty": credited}])


async def test_goods_of_a_line_received_in_full_come_in_again_only_as_extra_goods(client, session, auth):
    sku, _, cn = await _sold_and_credited(client, auth)
    first = await _return(client, auth, cn, sku, 2)
    assert first.status_code == 200 and first.json()["total_cogs_reversed"] == "80.00", first.text
    gain = await _role(session, auth, GAIN)
    again = await _return(client, auth, cn, sku, 2)
    assert again.status_code == 409, again.text
    await session.rollback()
    detail = again.json()["detail"]
    assert detail["message_key"] == "documents.err_return_already_received", detail
    assert (detail["params"]["sku"], detail["params"]["quantity"]) == (sku, "2"), detail
    session.expire_all()
    assert sum(i["quantity"] for i in (await _state(session, auth, cn))["return_received_items"]) == 2
    assert await _account_net(session, auth["company_id"], gain) == 0.0
    # Said to be more goods: they come in with no sale left to take back (no second COGS reversal).
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1}], "extra": True, "idempotency_key": f"ret-{uuid.uuid4()}"})
    await _no_sale(session, auth, r, 40.0, sku)
    assert r.json()["total_cogs_reversed"] == "0.00", r.text
    await assert_settled(client, session, auth)


async def test_a_line_received_in_part_takes_the_rest_without_asking(client, session, auth):
    sku, _, cn = await _sold_and_credited(client, auth, 3, 3)
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200 and r.json()["total_cogs_reversed"] == "80.00", r.text
    await assert_settled(client, session, auth)


async def test_the_receive_box_offers_each_line_at_what_is_left_and_asks_inline(client, auth, monkeypatch):
    from celerp.modules import loader
    from fasthtml.common import to_xml
    from ui.routes import documents
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    doc = {"entity_id": "doc:CN-1", "doc_type": "credit_note", "status": "final",
           "line_items": [{"sku": "A", "name": "Widget", "quantity": 3}, {"sku": "S", "sell_by": "service", "quantity": 1}],
           "return_received_items": [{"sku": "A", "name": "Widget", "quantity": 1, "no_sale": True}],
           "return_offer": [{"sku": "A", "item_id": "", "name": "Widget", "unit": "", "quantity": "2"}]}
    rows = doc["return_offer"]
    html = to_xml(documents._render_receive_return_section(doc))
    assert 'name="items[0][quantity]"' in html and 'value="2"' in html
    assert 'name="items[1][sku]"' in html and "/docs/return-product-options" in html  # another product
    assert "hx-confirm=\"Receive" not in html and "Receive more goods" in html
    assert "Returned goods" in html and 'aria-label="Quantity"' in html
    everything = to_xml(documents._render_receive_return_section(
        {**doc, "return_received_items": [{"sku": "A", "name": "Widget", "quantity": 3}], "return_offer": []}))
    assert "Receive more goods" not in everything and "<summary>Another product that came back" in everything
    asked = to_xml(documents._render_receive_return_section(
        doc, [{**rows[0], "quantity": "5"}], value_for=frozenset({"A"}),
        notice={"message": "x", "message_key": "documents.err_return_value_needed", "params": {"sku": "A", "quantity": "5"}}))
    assert 'name="items[0][unit_cost]"' in asked and 'value="5"' in asked and "Enter what each unit is worth" in asked
    extra = to_xml(documents._render_receive_return_section(doc, rows, confirm_extra=True))
    assert 'name="extra"' in extra and "Receive as extra goods" in extra


async def test_two_identical_receipts_at_once_take_the_goods_in_once(committed_engine, race):  # noqa: F811
    """Two identical receive requests with different keys, the second sent while the first
    holds its commit: the goods come in once, one set of lots, one entry, the sale's cost
    taken back once; the loser is told the line is received in full."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    from migration_support import auth as bearer, maker
    from test_posting_roles_race_pg_draft import _books, _company, _race

    client, hold = race
    cid, tok = await _company(committed_engine)
    auth = {"headers": bearer(tok), "company_id": str(cid)}
    sku, _, cn = await _sold_and_credited(client, auth)

    one, two = await _race(committed_engine, client, hold,
                           lambda: _return(client, auth, cn, sku, 2), lambda: _return(client, auth, cn, sku, 2))

    assert one.status_code == 200 and one.json()["total_cogs_reversed"] == "80.00", one.text
    assert two.status_code == 409, two.text
    assert two.json()["detail"]["message_key"] == "documents.err_return_already_received"
    async with maker(committed_engine)() as s:
        state = (await s.get(Projection, {"company_id": cid, "entity_id": cn})).state
        assert sum(i["quantity"] for i in state["return_received_items"]) == 2
        jes = (await s.execute(select(Projection).where(
            Projection.company_id == cid, Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(f"je:auto:{cn}:", autoescape=True)))).scalars().all()
        assert len([j for j in jes if "return" in j.entity_id and j.state.get("status") == "posted"]) == 1, \
            [j.entity_id for j in jes]
        lots = (await s.execute(select(Projection).where(
            Projection.company_id == cid, Projection.entity_type == "item",
            Projection.state["sku"].as_string() == sku))).scalars().all()
        assert sum(float(r.state.get("quantity") or 0) for r in lots if r.state.get("status") == "available") == 2
    assert sum((await _books(committed_engine, cid)).values()) == 80


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["quantity", "unit_cost"])
async def test_a_figure_too_large_to_store_typed_in_the_receive_box_is_refused_in_words(ui_client, field):
    """A quantity or unit value no stored float keeps (twenty nines) is refused in the box's own
    words, naming the line; nothing reaches the API and the click never ends in an error page."""
    import json
    from unittest.mock import AsyncMock, patch

    from test_ui import _authed

    form = {"items[0][sku]": "RING-1", "items[0][quantity]": "1", f"items[0][{field}]": "99999999999999999999"}
    call = AsyncMock()
    with patch("ui.api_client.receive_return", new=call):
        ui_client.cookies.update(_authed())
        r = await ui_client.post("/docs/doc:CN-1/receive-return", data=form)
    assert r.status_code == 200, r.text
    toast = json.loads(r.headers["HX-Trigger"])["celerpToast"]
    assert toast["type"] == "error" and "RING-1" in toast["message"]
    # money's refusal names the figure, whichever field held it (never "the returned quantity"
    # for a unit value)
    assert "can't be stored" in toast["message"] and "quantity" not in toast["message"].lower()
    call.assert_not_awaited()


def _says_extra(html: str) -> bool:
    """Whether the receive box's button sends that the goods are more goods (extra=1)."""
    import re
    return re.search(r'<button[^>]*name="extra"[^>]*value="1"', html) is not None


async def test_a_finalized_memo_with_no_stocked_line_receives_another_product(client, session, auth, monkeypatch):
    """Owner: finalized credit memos containing no stocked lines. Physical returns need not match
    the memo's lines, so the memo's page offers the add-product row and a receipt of another
    product completes."""
    from celerp.modules import loader
    from test_form_submitted_twice import _form
    from test_list_old_rule_total_ui import _browser, _token
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    await _lot(client, auth, sku, 1, 40.0)
    cn = await _cn(client, auth, None, [{"qty": 1}])
    async with _browser(_token(auth)) as ui:
        page = (await ui.get(f"/docs/{cn}")).text
        assert "/docs/return-product-options" in page and 'name="items[0][sku]"' in page, page[-3000:]
        r = await ui.post(f"/docs/{cn}/receive-return", data=dict(_form(
            page, f"/docs/{cn}/receive-return", **{"items[0][sku]": sku, "items[0][quantity]": "1"})))
    assert r.status_code == 200 and "receive-return__got" in r.text, r.text[-2000:]
    session.expire_all()
    assert [(i["sku"], i["quantity"]) for i in (await _state(session, auth, cn))["return_received_items"]] == [(sku, 1)]
    await assert_settled(client, session, auth)


async def test_confirmed_extra_goods_stay_confirmed_through_the_value_prompt(client, session, auth, monkeypatch):
    """Owner: sequential confirmation and valuation prompts without losing user input. Goods of a
    line received in full come in again only as extra goods; once the user says so and the
    server then asks a value for a product with no recorded stock, the value is all they add:
    no second confirmation, the same operation, one receipt."""
    from celerp.modules import loader
    from test_form_submitted_twice import _form
    from test_list_old_rule_total_ui import _browser, _token
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    new = f"RPM-{uuid.uuid4().hex[:4]}"
    await _lot(client, auth, sku, 3, 120.0)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}, {"sku": new, "qty": 2}])
    assert (await _return(client, auth, cn, sku, 2)).status_code == 200
    target = f"/docs/{cn}/receive-return"
    async with _browser(_token(auth)) as ui:
        sent = {"items[0][sku]": sku, "items[0][quantity]": "1", "items[1][sku]": new, "items[1][quantity]": "2",
                "idempotency_key": f"ret-{uuid.uuid4()}"}
        confirm = await ui.post(target, data=sent)
        assert _says_extra(confirm.text), confirm.text[-2000:]
        asked = await ui.post(target, data=dict(_form(confirm.text, target, extra="1")))
        kept = dict(_form(asked.text, target))
        assert "items[1][unit_cost]" in kept and _says_extra(asked.text), asked.text[-2000:]
        assert kept["idempotency_key"] == sent["idempotency_key"], kept
        assert (kept["items[0][quantity]"], kept["items[1][quantity]"]) == ("1", "2"), kept
        done = await ui.post(target, data=dict(_form(asked.text, target, extra="1", **{"items[1][unit_cost]": "12.5"})))
    assert done.status_code == 200 and "receive-return__got" in done.text, done.text[-2000:]
    session.expire_all()
    got = (await _state(session, auth, cn))["return_received_items"]
    assert sorted((i["sku"], i["quantity"]) for i in got) == sorted([(sku, 2), (sku, 1), (new, 2)]), got
    await assert_settled(client, session, auth)


async def test_a_return_booked_below_its_sales_cost_names_the_difference(monkeypatch):
    """return_excess value is signed: a receipt booked below the cost its sales relieved names
    the shortfall, as one booked above names the surplus; a note matching its sales names none."""
    from celerp.modules import loader
    from fasthtml.common import to_xml
    from ui.routes import documents
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    doc = {"entity_id": "doc:CN-1", "doc_type": "credit_note", "status": "final", "line_items": [],
           "return_received_items": [{"sku": "A", "name": "Widget", "quantity": 1}]}
    below = to_xml(documents._render_receive_return_section(
        {**doc, "return_excess": [{"sku": "A", "units": "0", "value": "-15.00"}]}))
    assert "15.00 was booked for A below the cost its sales relieved" in below and "-15.00" not in below, below
    above = to_xml(documents._render_receive_return_section(
        {**doc, "return_excess": [{"sku": "A", "units": "0", "value": "15.00"}]}))
    assert "booked for A above the cost" in above and "below the cost" not in above
    none = to_xml(documents._render_receive_return_section(
        {**doc, "return_excess": [{"sku": "A", "units": "1", "value": "0.00"}]}))
    assert "came back beyond" in none and "the cost its sales relieved" not in none


async def _box(auth, cn: str) -> dict[str, str]:
    """The fields of the memo's receive form as its page offers them, read through the browser routes."""
    from test_form_submitted_twice import _form
    from test_list_old_rule_total_ui import _browser, _token
    async with _browser(_token(auth)) as ui:
        page = (await ui.get(f"/docs/{cn}")).text
    return dict(_form(page, f"/docs/{cn}/receive-return"))


async def _submit(auth, cn: str, fields: dict[str, str]):
    from test_list_old_rule_total_ui import _browser, _token
    async with _browser(_token(auth)) as ui:
        return await ui.post(f"/docs/{cn}/receive-return", data=fields)


def _offered(fields: dict[str, str]) -> dict[str, str]:
    """{lot: quantity} of the rows that name a product."""
    return {fields[f"items[{i}][item_id]"]: fields[f"items[{i}][quantity]"]
            for i in range(9) if fields.get(f"items[{i}][item_id]")}


async def _credit_invoice(client, auth, invoice: str) -> str:
    """The finalized credit memo of every line of ``invoice``, each naming the line it credits."""
    from ui.routes.documents import _credited_lines
    doc = (await client.get(f"/docs/{invoice}", headers=auth["headers"])).json()
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": invoice, "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
        "line_items": _credited_lines(doc["line_items"]), "total": doc["total"]})
    assert r.status_code == 200, r.text
    f = await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"], json={})
    assert f.status_code == 200, f.text
    return r.json()["id"]


def _with_inventory(monkeypatch) -> None:
    from celerp.modules import loader
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])


async def test_return_of_cross_lot_invoice_line_restores_each_location(client, session, auth, monkeypatch):
    """One invoice line shipped from two lots in two warehouses: the box offers each lot, and
    the proposed return puts one unit back in each at its own cost, with no stock gain."""
    from celerp.models.projections import Projection
    _with_inventory(monkeypatch)
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    here, there = await _location(client, auth), await _location(client, auth)
    a = await _lot(client, auth, sku, 1, 10.0, location_id=here, allow_splitting=True)
    b = await _lot(client, auth, sku, 1, 30.0, location_id=there, allow_splitting=True)
    inv = await _invoice(client, auth, [(a, sku, 2)])
    await _ship(client, auth, inv, a)
    cn = await _credit_invoice(client, auth, inv)
    fields = await _box(auth, cn)
    assert _offered(fields) == {a: "1", b: "1"}, fields
    gain = await _role(session, auth, GAIN)
    r = await _submit(auth, cn, fields)
    assert r.status_code == 200 and "receive-return__got" in r.text, r.text[-2000:]
    session.expire_all()
    got = (await _state(session, auth, cn))["return_received_items"]
    assert sorted(float(i["cost_total"]) for i in got) == [10.0, 30.0], got
    places = [(await session.get(Projection, {"company_id": uuid.UUID(str(auth["company_id"])),
                                              "entity_id": i["item_id"]})).location_id for i in got]
    assert {str(p) for p in places} == {here, there}
    assert await _account_net(session, auth["company_id"], gain) == 0.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("named", [True, False])
async def test_partial_return_of_second_same_sku_line_preserves_first(client, session, auth, monkeypatch, named):
    """Two lines of one product from two lots; the second line's unit comes back first. The
    next visit offers the first line's lot only. A receipt whose lot is not recorded keeps the
    allocation by product, earlier lines first."""
    from celerp.accounting_roles import VALUED_FROM_KEY
    from celerp.models.ledger import LedgerEntry
    from sqlalchemy import select
    _with_inventory(monkeypatch)
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    a, b = await _lot(client, auth, sku, 1, 10.0), await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(a, sku, 1), (b, sku, 1)])
    await _ship(client, auth, inv, a, b)
    cn = await _credit_invoice(client, auth, inv)
    fields = await _box(auth, cn)
    assert _offered(fields) == {a: "1", b: "1"}, fields
    row = next(i for i in range(2) if fields[f"items[{i}][item_id]"] == a)
    r = await _submit(auth, cn, {**fields, f"items[{row}][quantity]": "0"})
    assert r.status_code == 200, r.text[-2000:]
    if not named:
        session.expire_all()
        [got] = (await _state(session, auth, cn))["return_received_items"]
        event = (await session.execute(select(LedgerEntry).where(
            LedgerEntry.entity_id == got["item_id"], LedgerEntry.event_type == "item.created"))).scalar_one()
        event.metadata_ = {k: v for k, v in event.metadata_.items() if k != VALUED_FROM_KEY}
        await session.commit()
        assert list(_offered(await _box(auth, cn)).values()) == ["1"]
        return
    rest = await _box(auth, cn)
    assert _offered(rest) == {a: "1"}, rest
    r = await _submit(auth, cn, rest)
    assert r.status_code == 200, r.text[-2000:]
    session.expire_all()
    got = (await _state(session, auth, cn))["return_received_items"]
    assert [float(i["cost_total"]) for i in got] == [30.0, 10.0] and not any(i.get("no_sale") for i in got), got
    await assert_settled(client, session, auth)


async def test_completed_return_only_accepts_another_product(client, session, auth, monkeypatch):
    """Once every credited unit is back the box has no row for it, only the one for another product."""
    _with_inventory(monkeypatch)
    sku, _, cn = await _sold_and_credited(client, auth)
    assert (await _return(client, auth, cn, sku, 2)).status_code == 200
    fields = await _box(auth, cn)
    assert sku not in fields.values() and fields["items[0][sku]"] == "" and "items[1][sku]" not in fields, fields
