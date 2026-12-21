"""A bill with two accrual input codes that report to different boxes; goods of the FIRST line only
are sent back. The input tax the return takes back belongs to that line's box alone."""
import uuid

from tax_money_support import code, codes, doc, finalized, get, line, ok, pay
from test_l10n_tax_returns import _box, _es, _issued, _prepare, _return, day, period
from l10n_compliance_support import zz_modules  # noqa: F401
import pytest


@pytest.mark.parametrize("back", [0, -1], ids=["later-quarter", "same-quarter"])
async def test_goods_sent_back_come_off_their_own_box(client, session, zz_modules, monkeypatch, back):
    import celerp_l10n_zzes.compliance as zzes
    from test_receipt_accounting import _receive, _return as _send_back

    boxes = zzes.Modelo303.boxes if hasattr(zzes, "Modelo303") else None
    cls = next(v for v in vars(zzes).values() if isinstance(v, type) and hasattr(v, "boxes"))
    orig = cls.boxes
    monkeypatch.setattr(cls, "boxes", staticmethod(lambda rt: [*orig(rt), {"box": "29", "label": "Input VAT reduced", "tags": ["es_303_29"]}]))
    auth, c = await _es(client, session)
    listed = ok(await client.get("/companies/me/purchasing-taxes", headers=auth["headers"]))
    buy = await codes(client, auth, [*listed, code("IVA soportado 10", 10, "purchase", report_tags=["es_303_29"])], "purchase")
    skus = [f"GB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    bill = await _issued(client, auth, "bill", [
        {**line(100.0, cid, quantity=10), "sku": sku, "name": sku}
        for cid, sku in zip((c["input"], buy["IVA soportado 10"]["id"]), skus)], day(-1, 5))
    ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": 10}
                                                  for i, sku in enumerate(skus))))
    if back == 0:
        ok(await pay(client, auth, bill["id"], bill["total"], date=day(-1, 20)))
    r = await _send_back(client, auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"][0], 5)
    assert r.status_code == 200, r.text
    rets = [await _prepare(client, auth, "303", period("zzES", n)) for n in (-1, 0)]
    got = [(_box(r, "28"), _box(r, "29"), r["reconciliation"]["tax_input"]["ledger"]) for r in rets]
    print("GOT", got)
    total28 = round(sum(g[0][1] for g in got), 2)
    total29 = round(sum(g[1][1] for g in got), 2)
    # line 0: 1000 at 21% = 210, half sent back = 105 left; line 1: 1000 at 10% = 100, untouched
    assert (total28, total29) == (105.0, 100.0), got
    for g in got:
        assert g[1][1] in (0.0, 100.0), got  # the 10% box never takes part of the 21% goods' tax


# Below: the line identity the goods-return entry carries (auto_je.DOC_LINE) through every way tax is taken back.

async def _two_boxes(client, session, monkeypatch, price: float, quantity: float, same_code: bool = False,
                     quarter: int = -1):
    """A zzES company whose 21% input code reports to box 28 and a 10% one to box 29, and a bill of
    ``quarter`` (the previous one by default) with one line on each (``same_code``: both on the 21%
    code), received in full."""
    import celerp_l10n_zzes.compliance as zzes
    from test_receipt_accounting import _receive

    cls = next(v for v in vars(zzes).values() if isinstance(v, type) and hasattr(v, "boxes"))
    orig = cls.boxes
    monkeypatch.setattr(cls, "boxes", staticmethod(lambda rt: [*orig(rt), {"box": "29", "label": "Input VAT reduced", "tags": ["es_303_29"]}]))
    auth, c = await _es(client, session)
    listed = ok(await client.get("/companies/me/purchasing-taxes", headers=auth["headers"]))
    buy = await codes(client, auth, [*listed, code("IVA soportado 10", 10, "purchase", report_tags=["es_303_29"])], "purchase")
    skus = [f"GB-{uuid.uuid4().hex[:6]}" for _ in range(2)]
    second = c["input"] if same_code else buy["IVA soportado 10"]["id"]
    bill = await _issued(client, auth, "bill", [
        {**line(price, cid, quantity=quantity), "sku": sku, "name": sku}
        for cid, sku in zip((c["input"], second), skus)], day(quarter, 5))
    ok(await _receive(client, auth, bill["id"], *({"po_line_index": i, "sku": sku, "name": sku, "quantity_received": quantity}
                                                  for i, sku in enumerate(skus))))
    return auth, bill["id"], (await get(client, auth, bill["id"]))["received_item_ids"]


async def _sent_back(client, auth, bill_id: str, *items: tuple[str, float]) -> None:
    ok(await client.post(f"/docs/{bill_id}/return-items", headers=auth["headers"], json={
        "items": [{"item_id": item, "quantity_returned": qty} for item, qty in items]}))


@pytest.mark.parametrize("parts, expected", [
    # a part of the first line, then the rest of it: 99.99 at 21% is 21.00, taken back as 7.00 and 14.00
    ([[(0, 1)], [(0, 2)]], ((-99.99, -21.0), (0.0, 0.0), -21.0)),
    # a different share of each line in one return: 7.00 of the first line's 21.00 (one of three) and
    # 6.67 of the second's 10.00 (two of three); spread over both lines by their tax, the 13.67 would
    # put 9.26 in box 28 and 4.41 in box 29; each base is the same share of its line's base as its tax
    # (99.99 * 6.67 / 10.00 is 66.69)
    ([[(0, 1), (1, 2)]], ((-33.33, -7.0), (-66.69, -6.67), -13.67)),
], ids=["a-part-then-the-rest", "one-part-per-line"])
async def test_tax_taken_back_in_parts_comes_off_the_box_of_each_line(client, session, zz_modules, monkeypatch,
                                                                      parts, expected):
    auth, bill_id, items = await _two_boxes(client, session, monkeypatch, 33.33, 3)
    for part in parts:
        await _sent_back(client, auth, bill_id, *((items[n], qty) for n, qty in part))
    ret = await _prepare(client, auth, "303", period("zzES", 0))
    assert (_box(ret, "28"), _box(ret, "29"), ret["reconciliation"]["tax_input"]["ledger"]) == expected
    assert ret["unclassified"] == []


async def _unnamed(session, bill_id: str) -> None:
    """The bill's goods-return entries as a version before DOC_LINE posted them: no line named."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    from celerp.models.projections import Projection
    from celerp.services.auto_je import DOC_LINE

    rows = (await session.execute(select(Projection).where(
        Projection.entity_id.startswith(f"je:auto:{bill_id}:rtn:", autoescape=True)))).scalars().all()
    assert rows and any(DOC_LINE in e for row in rows for e in row.state["entries"])
    for row in rows:
        row.state = {**row.state, "entries": [{k: v for k, v in e.items() if k != DOC_LINE} for e in row.state["entries"]]}
        flag_modified(row, "state")
    await session.commit()


@pytest.mark.parametrize("same_code, quarter, expected", [
    # lines in two boxes: which box the movement belongs to is unknown, so the user places it
    (False, -1, ((0.0, 0.0), (0.0, 0.0), [-105.0])),
    # the same in the bill's own quarter: its lines' tax fills their boxes, the movement taken back is placed by the user
    (False, 0, ((1000.0, 210.0), (1000.0, 100.0), [-105.0])),
    # every line in box 28: spreading it moves nothing between boxes
    (True, -1, ((-500.0, -105.0), (0.0, 0.0), [])),
], ids=["two-boxes", "two-boxes-same-quarter", "one-box"])
async def test_tax_taken_back_naming_no_line_never_lands_in_a_box_it_may_not_belong_to(
        client, session, zz_modules, monkeypatch, same_code, quarter, expected):
    auth, bill_id, items = await _two_boxes(client, session, monkeypatch, 100.0, 10, same_code, quarter)
    await _sent_back(client, auth, bill_id, (items[0], 5))
    await _unnamed(session, bill_id)
    ret = await _prepare(client, auth, "303", period("zzES", 0))
    assert (_box(ret, "28"), _box(ret, "29"), [row["tax"] for row in ret["unclassified"]]) == expected
    assert ret["reconciliation"]["tax_input"]["ledger"] == (205.0 if quarter == 0 else -105.0)


async def test_the_bill_going_back_to_its_order_reverses_each_line_s_tax_naming_the_line(client, session, zz_modules):
    """The entry reversing a bill's return tax when the bill goes back to its order
    (reverse_return_charges) names the line each amount was taken back from, as the returns did.
    Only a bill that sent back everything it holds goes back to its order, so its goods go back in
    two parts, and the reversal adds up both returns line by line."""
    from sqlalchemy import select
    from celerp.models.projections import Projection
    from celerp.services.auto_je import DOC_LINE
    from test_receive_selected_lines import _post, _stamp_line_ids

    auth, c = await _es(client, session)
    # line 0: 10 at 100, 210.00 tax; line 1: 2 at 100, 42.00 tax
    lines = [{**line(100.0, c["input"], quantity=qty), "sku": sku, "name": sku}
             for qty, sku in zip((10, 2), (f"GB-{uuid.uuid4().hex[:6]}" for _ in range(2)))]
    po = await doc(client, auth, "purchase_order", lines, issue_date=day(0, 1))
    for line_id, li in zip(await _stamp_line_ids(session, auth, po), lines):
        ok(await _post(client, auth, po, {"source_line_id": line_id, "quantity_received": li["quantity"],
                                          "receive_as": "stock", "sku": li["sku"], "name": li["name"]}))
    await finalized(client, auth, po)
    items = (await get(client, auth, po))["received_item_ids"]
    await _sent_back(client, auth, po, (items[0], 5), (items[1], 1))
    await _sent_back(client, auth, po, (items[0], 5), (items[1], 1))
    ok(await client.post(f"/docs/{po}/revert-to-draft", headers=auth["headers"], json={}))

    def taxed(row) -> dict:
        return {e.get(DOC_LINE): round(float(e["debit"] or 0) - float(e["credit"] or 0), 2)
                for e in row.state["entries"] if "tax_input" in (e.get("account_roles") or [])}

    rows = (await session.execute(select(Projection).where(
        Projection.entity_id.startswith(f"je:auto:{po}:rtn", autoescape=True)))).scalars().all()
    returns = [taxed(r) for r in rows if r.entity_id.startswith(f"je:auto:{po}:rtn:")]
    assert returns == [{0: -105.0, 1: -21.0}] * 2
    [bill] = [taxed(r) for r in rows if r.entity_id.startswith(f"je:auto:{po}:rtn-bill:")]
    assert bill == {0: 210.0, 1: 42.0}
