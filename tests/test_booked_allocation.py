# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One allocation identity, read back the same way everywhere (money.booked_shares).

What the books hold for each part of an amount (a lot of a sale line, an inventory account, a
line of a bill's charge, a revenue account of an invoice) is what every later event takes from
that part: the order and the grouping of later events never change it, a part never gives up
more than it holds, and money never leaves its account, consignor or fund. Only a part the
books never valued apart is spread, by its size, inside its own scope.

The owner's counterexamples run through the canonical routes and the persisted journal
entries; the primitive itself is checked over every order and subset of a random history."""
from __future__ import annotations

import itertools
import random
import uuid
from decimal import Decimal

import pytest

from celerp.services.money import Booked, booked_shares
from migration_support import maker, real_client, real_engine  # noqa: F401
from stock_books import assert_settled
from test_cost_follows_goods import COGS, _invoice, _ship

D = Decimal


# ── The primitive ───────────────────────────────────────────────────────────

def _pieces(rng: random.Random, total: int) -> list[int]:
    """``total`` cut into a random sequence of positive pieces."""
    cuts = sorted(rng.sample(range(1, total), rng.randint(0, total - 1))) if total > 1 else []
    return [b - a for a, b in zip([0, *cuts], [*cuts, total])]


def test_units_taken_in_any_order_and_grouping_give_each_part_exactly_its_booked_value():
    """Each part's units taken in any sequence of pieces add up to exactly what it booked, and
    every prefix gives the running share of that booked value (never more than it holds)."""
    rng = random.Random(432)
    for _ in range(300):
        whole = rng.randint(1, 9)
        booked = D(rng.randint(0, 999)) / 100
        given, had = D(0), D(0)
        for units in _pieces(rng, whole):
            [share] = booked_shares([Booked(booked, whole, given, had)], [D(units)], "USD")
            assert D(0) <= share <= booked - given
            given, had = given + share, had + units
            assert given == (booked * had / whole).quantize(D("0.01"), "ROUND_HALF_UP") or had == whole
        assert given == booked


def test_an_amount_taken_in_pieces_lands_where_one_take_would_and_never_crosses_a_scope():
    """An amount taken off parts booked apart, in two scopes, in any pieces: each part ends at
    what one take of the same total gives it, each scope at exactly what it was asked for, and
    the parts booked apart hand back exactly their booked values once the scope's total is
    taken. A part never booked takes only what lies beyond the booked total."""
    rng = random.Random(4320)
    for _ in range(200):
        parts = [Booked(D(rng.randint(1, 500)) / 100 if rng.random() < .8 else None, D(rng.randint(1, 5)),
                        scope=rng.choice("AB")) for _ in range(rng.randint(2, 5))]
        scopes = {p.scope for p in parts}
        totals = {s: sum((p.booked or D(0) for p in parts if p.scope == s), D(0)) + D(rng.randint(0, 3)) / 100
                  for s in scopes}
        once = booked_shares(parts, totals, "USD")
        held = [D(0)] * len(parts)
        for s in scopes:
            for piece in _pieces(rng, int(totals[s] * 100)) if totals[s] else []:
                running = [Booked(p.booked, p.whole, held[i]) for i, p in enumerate(parts)]
                mine = [i for i, p in enumerate(parts) if p.scope == s]
                got = booked_shares([running[i]._replace(scope=s) for i in mine], D(piece) / 100, "USD")
                for i, share in zip(mine, got):
                    held[i] += share
        assert held == once, (parts, totals)
        for s in scopes:
            assert sum((h for h, p in zip(held, parts) if p.scope == s), D(0)) == totals[s]
        for h, p in zip(held, parts):
            if p.booked is not None and all(q.booked is not None for q in parts if q.scope == p.scope):
                assert h >= p.booked


def _taken(parts: list[Booked], pieces: list[Decimal]) -> list[list[Decimal]]:
    """What each part has given after every piece of a sequence of takes."""
    given, out = [D(0)] * len(parts), []
    for piece in pieces:
        shares = booked_shares([p._replace(given=g) for p, g in zip(parts, given)], piece, "USD")
        given = [g + s for g, s in zip(given, shares)]
        out.append(given)
    return out


def test_f1_the_owners_counterexample_lands_the_same_in_one_take_or_two():
    """Booked 0.05 / 0.03 / 0.01: 0.04 then 0.01 ends where 0.05 at once does."""
    parts = [Booked(D("0.05"), 1), Booked(D("0.03"), 1), Booked(D("0.01"), 1)]
    [once] = _taken(parts, [D("0.05")])
    assert _taken(parts, [D("0.04"), D("0.01")])[-1] == once
    assert sum(once) == D("0.05")


def test_f1_every_running_total_lands_the_same_whatever_pieces_reach_it():
    """For a random split and random partitions of a random cumulative take (past the booked
    total too), what each part has given at EVERY running total is what one take of that total
    gives: never dependent on the pieces before it. It never falls as the total grows, never
    passes a part's booked value while the scope's total is not reached, stays within a cent of
    the exact share for up to three parts, and ends at exactly the booked values."""
    rng = random.Random(43263)
    for _ in range(120):
        n = rng.randint(1, 5)
        parts = [Booked(D(rng.randint(0, 300)) / 100, 1) for _ in range(n)]
        total = sum(p.booked for p in parts)
        if not total:
            continue
        cents = int(total * 100) + rng.randint(0, 20)
        once = [_taken(parts, [D(c) / 100])[-1] for c in range(cents + 1)]
        for c in range(1, cents + 1):
            running = D(c) / 100
            assert sum(once[c]) == running
            assert all(a >= b for a, b in zip(once[c], once[c - 1])), (parts, running)
            if running <= total:
                assert all(g <= p.booked for g, p in zip(once[c], parts))
                if n <= 3:
                    assert all(abs(g - p.booked * running / total) < D("0.015") for g, p in zip(once[c], parts))
        assert once[int(total * 100)] == [p.booked for p in parts]
        for _ in range(3):
            cuts = sorted(rng.sample(range(1, cents), min(cents - 1, rng.randint(1, 12)))) if cents > 1 else []
            pieces = [D(y - x) / 100 for x, y in zip([0, *cuts], [*cuts, cents])]
            for end, given in zip([*cuts, cents], _taken(parts, pieces)):
                assert given == once[end], (parts, pieces, end)


def test_a_part_booked_the_other_way_settles_with_the_rest_in_any_pieces():
    """A part booked the other way (a fund or account the original posting moved against the
    rest) gives its share the other way: every running total is shared in full, the parts land
    where one take of that total puts them whatever the pieces, and the scope's net total leaves
    every part exactly at its booked value, the one booked the other way included."""
    rng = random.Random(51207)
    for _ in range(60):
        forward = [D(rng.randint(1, 300)) / 100 for _ in range(rng.randint(1, 3))]
        back = -D(rng.randint(1, int(sum(forward) * 100) - 1 or 1)) / 100 if sum(forward) > D("0.01") else D(0)
        if not back:
            continue
        parts = [Booked(b, 1) for b in [*forward, back]]
        net = sum(forward) + back
        cents = int(net * 100)
        once = [_taken(parts, [D(c) / 100])[-1] for c in range(cents + 1)]
        assert all(sum(once[c]) == D(c) / 100 for c in range(cents + 1))
        assert once[cents] == [p.booked for p in parts], (parts, once[cents])
        cuts = sorted(rng.sample(range(1, cents), min(cents - 1, 6))) if cents > 1 else []
        pieces = [D(y - x) / 100 for x, y in zip([0, *cuts], [*cuts, cents])]
        for end, given in zip([*cuts, cents], _taken(parts, pieces)):
            assert given == once[end], (parts, pieces, end)


def test_a_take_of_one_scope_is_refused_an_amount_naming_two():
    with pytest.raises(ValueError):
        booked_shares([Booked(D(1), 1, scope="A"), Booked(D(1), 1, scope="B")], D(1), "USD")


def test_units_and_amount_takes_mixed_on_one_split_never_give_more_than_a_part_holds():
    """Takes in units and takes as an amount interleaved on one booked split. Each amount take
    sums to exactly what was taken, no part ever gives back money or more than it has left, and
    a part an earlier units take emptied gives nothing more."""
    rng = random.Random(4321)
    for _ in range(400):
        parts = [Booked(D(rng.randint(1, 500)) / 100, D(rng.randint(1, 5))) for _ in range(rng.randint(2, 5))]
        for _step in range(rng.randint(1, 4)):
            left = sum((p.booked - p.given for p in parts), D(0))
            if rng.random() < 0.5:
                units = [D(rng.randint(0, int(p.whole - p.had))) for p in parts]
                shares = booked_shares(parts, units, "USD")
                parts = [p._replace(given=p.given + g, had=p.had + u) for p, g, u in zip(parts, shares, units)]
            else:
                amount = D(rng.randint(0, int(left * 100))) / 100
                shares = booked_shares(parts, amount, "USD")
                assert sum(shares, D(0)) == amount, (parts, amount, shares)
                parts = [p._replace(given=p.given + g) for p, g in zip(parts, shares)]
            for p, share in zip(parts, shares):
                assert share >= 0 and p.given <= p.booked, (parts, shares)
    drained = [Booked(D("1.00"), D(1), D("1.00"), D(1)), Booked(D("1.00"), D(1))]
    assert booked_shares(drained, D("0.50"), "USD") == [D(0), D("0.50")]


def test_s2_freight_received_in_any_order_lands_on_each_lines_own_share():
    """Owner S2: a bill's freight of 20.00 booked 10.00 on line A (3 units) and 10.00 on line B
    (1 unit). Receipts A, A, B, A and B, A, A, A both end at 10.00 / 10.00 on the lots, and the
    last receipt empties the freight."""
    from celerp.services.landed_cost import landed_received

    allocation, lines = {0: {"freight": D("10.00")}, 1: {"freight": D("10.00")}}, [{"quantity": 3}, {"quantity": 1}]
    for order in ((0, 0, 1, 0), (1, 0, 0, 0)):
        left, before, on = D("20.00"), {0: D(0), 1: D(0)}, {0: D(0), 1: D(0)}
        for line in order:
            [took] = landed_received(allocation, lines, dict(before), [(line, D(1), True)], {"freight": left}, "USD")
            on[line] += took["freight"]
            left -= took["freight"]
            before[line] += 1
        assert (on, left) == ({0: D("10.00"), 1: D("10.00")}, D(0)), order


# ── Through the routes ──────────────────────────────────────────────────────


async def _lot(client, auth, sku: str, qty: float, cost_total: float) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": qty, "sell_by": "piece", "status": "available",
        "cost_total": cost_total})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _on_account(client, session, auth, code: str) -> None:
    """New opening stock goes to inventory account ``code`` from now on."""
    from celerp.services.account_roles import set_role
    from test_posting_roles_lots import _new_inventory_account
    await set_role(session, auth["company_id"], "inventory_opening", await _new_inventory_account(client, auth, code))
    await session.commit()


async def _cogs(session, auth) -> Decimal:
    from test_money_stock_and_contact_invariants import _account_net
    return D(str(round(await _account_net(session, auth["company_id"], COGS), 2)))


async def _snapshot_lots(session, auth, inv: str) -> dict[str, Decimal]:
    """Lot -> what the invoice's standing finalize entry booked for it."""
    from celerp.services.auto_je import recognized_cogs
    session.expire_all()
    rec = await recognized_cogs(session, auth["company_id"], inv)
    return {lot["lot_entity_id"]: lot["booked"] for alloc in rec.allocations.values() for lot in alloc["lots"]}


async def _claims(session, auth, inv: str) -> dict[str | None, Decimal]:
    """What invoice ``inv`` still sets aside, per inventory account (unshipped_claims)."""
    from celerp.services.auto_je import unshipped_claims
    session.expire_all()
    out: dict[str | None, Decimal] = {}
    for c in await unshipped_claims(session, auth["company_id"]):
        if c.doc_id == inv:
            code = c.key.split("|")[0] if c.key else None
            out[code] = out.get(code, D(0)) + D(str(c.amount))
    return {k: v for k, v in out.items() if v}


async def _receive_back(client, auth, cn: str, sku: str, lots: list[str]) -> dict:
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "item_id": lot} for lot in lots],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    return r.json()


async def _sold_on_one_line(client, auth, sku: str, costs: tuple[float, ...]) -> tuple[list[str], str]:
    lots = [await _lot(client, auth, sku, 1, c) for c in costs]
    inv = await _invoice(client, auth, [(lots[0], sku, len(lots))])
    return lots, inv


_GROUPINGS = [*[[[i] for i in order] for order in itertools.permutations(range(3))],
              [[0, 2], [1]], [[1], [0, 2]], [[0, 1, 2]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("groups", _GROUPINGS, ids=lambda g: "+".join("".join("ABC"[i] for i in x) for x in g))
async def test_f1_each_receipt_takes_back_its_lots_booked_cost(client, session, auth, groups):
    """Owner F1: three one-unit lots costing 0.005 / 0.005 / 0.014 sold on one line of 3, each
    booked at 0.01. Returned in every order and in the groupings AC+B, B+AC and ABC, every
    receipt takes back exactly what the sale booked for its lots, and the sale nets to 0.00."""
    from test_credit_and_return_bounds import _cn
    sku = f"BA1-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (0.005, 0.005, 0.014))
    await _ship(client, auth, inv, lots[0])
    booked = await _snapshot_lots(session, auth, inv)
    assert [booked[lot] for lot in lots] == [D("0.01")] * 3
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 3}])
    for group in groups:
        body = await _receive_back(client, auth, cn, sku, [lots[i] for i in group])
        assert D(body["total_cogs_reversed"]) == sum((booked[lots[i]] for i in group), D(0)), (group, body)
    assert await _cogs(session, auth) == D(0)
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
@pytest.mark.parametrize("shipped_first", [False, True])
async def test_f1_a_correction_before_or_after_shipping_comes_back_with_its_lot(client, session, auth, shipped_first):
    """Owner F1: the 0.014 lot corrected to 0.024, before the line ships or after. The
    correction is booked against that lot alone, so its receipt takes back 0.02 and the other
    two 0.01 each, and the sale nets to 0.00."""
    from test_cost_restatement import _set_cost
    from test_credit_and_return_bounds import _cn
    sku = f"BA1C-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (0.005, 0.005, 0.014))
    if shipped_first:
        await _ship(client, auth, inv, lots[0])
    assert (await _set_cost(client, auth, lots[2], 0.024)).status_code == 200
    if not shipped_first:
        await _ship(client, auth, inv, lots[0])
    assert await _cogs(session, auth) == D("0.04")
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 3}])
    got = [D((await _receive_back(client, auth, cn, sku, [lot]))["total_cogs_reversed"]) for lot in reversed(lots)]
    assert got == [D("0.02"), D("0.01"), D("0.01")]
    assert await _cogs(session, auth) == D(0)
    await assert_settled(client, session, auth)


async def _three_accounts_partly_held(client, session, auth, sku: str) -> list[str]:
    """Owner S1: L0 (4 units, 5.42), L1 (4 units, 2.94) and L2 (7 units, 8.49), each on its own
    inventory account, with other invoices holding all but 1, 1 and 2 of them."""
    lots = []
    for code, (qty, cost) in zip(("1131", "1132", "1133"), ((4, 5.42), (4, 2.94), (7, 8.49))):
        await _on_account(client, session, auth, code)
        lots.append(await _lot(client, auth, sku, qty, cost))
    for lot, held in zip(lots, (3, 3, 5)):
        await _invoice(client, auth, [(lot, sku, held)])
    return lots


@pytest.mark.asyncio
async def test_s1_f5_what_a_line_sets_aside_per_account_is_what_it_booked_per_lot(client, session, auth):
    """Owner S1 / F5: a line drawing 1 of L0, 1 of L1 and 2 of L2 books each lot apart (L1 0.73,
    L2 2.43), and what it sets aside on each account is exactly what it booked for the lot
    there, never the line's amount spread again by account."""
    sku = f"BAS1-{uuid.uuid4().hex[:6]}"
    lots = await _three_accounts_partly_held(client, session, auth, sku)
    inv = await _invoice(client, auth, [(lots[0], sku, 4)])
    booked = await _snapshot_lots(session, auth, inv)
    assert (booked[lots[1]], booked[lots[2]]) == (D("0.73"), D("2.43")), booked
    assert await _claims(session, auth, inv) == {"1131": booked[lots[0]], "1132": booked[lots[1]], "1133": booked[lots[2]]}
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_f6_cancelling_unshipped_units_releases_what_they_were_booked_at(client, session, auth):
    """Owner F6: four one-unit lots each booked at 0.01 (0.04 set aside, from raw costs of
    0.006). A credit note cancels 2 unshipped units: exactly 0.02 stays set aside, never a
    share of the raw costs (0.012, rounded 0.01)."""
    from test_credit_and_return_bounds import _cn
    sku = f"BAF6-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (0.006,) * 4)
    assert sum((await _claims(session, auth, inv)).values()) == D("0.04")
    await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 2}])
    assert sum((await _claims(session, auth, inv)).values()) == D("0.02")
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_f8_a_partial_shipment_leaves_the_cost_of_the_units_still_held(client, session, auth):
    """Owner F8: a line of a 10.00 unit and a 90.00 unit (100.00 set aside); the 90.00 unit
    ships first, on another invoice that takes its cost over. 10.00 stays set aside, never the
    line's average (50.00), and cost of goods sold is 100.00, never 140.00."""
    sku = f"BAF8-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (10.0, 90.0))
    await _ship(client, auth, await _invoice(client, auth, [(lots[1], sku, 1)]), lots[1])
    assert sum((await _claims(session, auth, inv)).values()) == D("10.00")
    assert await _cogs(session, auth) == D("100.00")
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_s3_credit_notes_in_pieces_take_back_each_revenue_account_exactly(client, session, auth):
    """Owner S3: an invoice sold 10.00 on one revenue account and 5.00 on another. Three credit
    notes of 5.00 each, linked to no line, take the revenue back by the running share of what
    they credited together: both accounts end at exactly 0.00 (each note on its own came to
    3.33 / 1.67, leaving 0.01 / -0.01)."""
    from income_books import _issued, _item, _line
    from test_income_accounts import _revenue
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    doc = await _issued(client, auth, "invoice", [_line(a, "Workshop", 10.0), _line(b, "Room hire", 5.0)])
    for _ in range(3):
        await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 5.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


@pytest.mark.asyncio
async def test_f7_a_historical_return_keeps_its_money_on_the_account_it_was_booked_on(client, session, auth):
    """Owner F7: A (10.00, one inventory account) and B (10.00, another) sold; a release took
    both back valued from A, reversing 20.00 on A's account and nothing on B's. A's sale reads
    what the receipt booked on A's account (20.00) and B reads its unit back with none of it;
    the 10.00 above A's sale is named as booked above the cost relieved, and the journal is
    never rewritten."""
    from celerp.services.fulfill import returned_from
    from test_credit_and_return_bounds import _as_the_release_wrote, _cn, _return
    from test_return_attribution import _journal
    sku = f"BAF7-{uuid.uuid4().hex[:6]}"
    a = await _lot(client, auth, sku, 1, 10.0)
    await _on_account(client, session, auth, "1131")
    b = await _lot(client, auth, sku, 1, 10.0)
    for lot in (a, b):
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], a, 10.0)
    books = await _journal(session, auth["company_id"])
    session.expire_all()
    back = await returned_from(session, uuid.UUID(str(auth["company_id"])), [a, b])
    assert back == {a: (D(1), D("20.00")), b: (D(1), D(0))}, back
    excess = (await client.get(f"/docs/{cn}", headers=auth["headers"])).json().get("return_excess")
    assert [x["value"] for x in excess or []] == ["10.00"], excess
    assert await _journal(session, auth["company_id"]) == books


# ── 4.3: a sale booked before rounding ──────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1, 2), (2, 0, 1)])
async def test_43_a_sale_entry_summed_before_rounding_is_what_comes_back(client, session, auth, order):
    """A sale of three sub-cent lots a release booked as one sum, rounded once (0.005 + 0.005
    + 0.005 = 0.02), its books trued up since by whatever adjustment stands on the invoice:
    returned one lot at a time in any order, the receipts take back exactly what the invoice's
    standing entries relieved, never each lot's cost rounded on its own on top of it."""
    from test_credit_and_return_bounds import _cn
    from test_return_attribution import _cogs_back, _sale_as_the_release_wrote
    sku = f"BA43-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (0.005,) * 3)
    await _ship(client, auth, inv, lots[0])
    await _sale_as_the_release_wrote(session, auth, inv, lots, 0.005)
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 3}])
    relieved = -await _cogs_back(session, auth, inv)
    back = [D((await _receive_back(client, auth, cn, sku, [lots[i]]))["total_cogs_reversed"]) for i in order]
    assert sum(back, D(0)) == relieved
    await assert_settled(client, session, auth)


# ── 4.4 / F3: one reading of the standing receipts ──────────────────────────

async def _receipt_into(client, auth, lot: str, qty: float, price: float) -> str:
    from test_landed_cost_pools import _po_into
    return await _po_into(client, auth, lot, qty, price)


async def _qty_cost(session, auth, lot: str) -> tuple[Decimal, Decimal]:
    from celerp.models.projections import Projection
    session.expire_all()
    s = (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": lot})).state
    return D(str(s.get("quantity"))), D(str(s.get("cost_total")))


async def _corrupt(session, auth, doc: str, field: str, value) -> None:
    """Overwrite ``field`` of every stored receipt line of ``doc`` (state only, the ledger untouched)."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": doc})
    state = {**row.state, "received_items": [{**x, field: value} for x in row.state.get("received_items") or []]}
    await session.execute(update(Projection).where(
        Projection.company_id == row.company_id, Projection.entity_id == doc).values(state=state))
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [("lot_quantity_added", 7), ("lot_cost_added", 99.0)])
async def test_f3_an_undo_takes_back_what_the_receipts_recorded_not_a_corrupted_projection(client, session, auth, field, value):
    """A receipt of 2 at 10.00 into a lot already holding 3 (30.00), its stored receipt line then
    corrupted. The undo takes back the 2 units and 20.00 the receipt's own event recorded, so
    the lot holds what it held before; a second receipt then a rebuild read the same."""
    from test_list_carried_totals import _rebuild
    sku = f"BAF3-{uuid.uuid4().hex[:6]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    doc = await _receipt_into(client, auth, lot, 2, 10.0)
    assert await _qty_cost(session, auth, lot) == (D(5), D("50.00"))
    await _corrupt(session, auth, doc, field, value)
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _qty_cost(session, auth, lot) == (D(3), D("30.00"))
    again = await _receipt_into(client, auth, lot, 2, 10.0)
    assert await _qty_cost(session, auth, lot) == (D(5), D("50.00"))
    await _rebuild(session, auth["company_id"])
    assert await _qty_cost(session, auth, lot) == (D(5), D("50.00"))
    r = await client.delete(f"/docs/{again}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _qty_cost(session, auth, lot) == (D(3), D("30.00"))
    await assert_settled(client, session, auth, in_transit={"1130-P": D("40.00")})  # two bills, nothing received


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [("lot_cost_added", 99.0), ("po_line_index", 5), ("po_line_index", None)])
async def test_f3_the_journal_reversal_reads_the_receipts_events_across_accounts(client, session, auth, field, value):
    """A lot on its own inventory account takes in 2 at 10.00 from a purchase order; its stored
    receipt line's cost or line reference is then corrupted. The undo moves exactly the 20.00
    the receipt's event booked off the lot's account, so every account still matches its
    goods."""
    sku = f"BAF3X-{uuid.uuid4().hex[:6]}"
    await _on_account(client, session, auth, "1134")
    lot = await _lot(client, auth, sku, 3, 30.0)
    doc = await _receipt_into(client, auth, lot, 2, 10.0)
    await _corrupt(session, auth, doc, field, value)
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _qty_cost(session, auth, lot) == (D(3), D("30.00"))
    await assert_settled(client, session, auth, in_transit={"1130-P": D("20.00")})


@pytest.mark.asyncio
async def test_f3_a_parcel_the_projection_lost_is_archived_with_the_rest(client, session, auth):
    """A bill receives two new parcels; the stored document then forgets one of them (its id and
    its receipt line). The undo archives both, as the receipt's events made them, never only the
    one the projection still lists."""
    from celerp.models.projections import Projection
    from sqlalchemy import update
    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive
    sku = f"BAF3P-{uuid.uuid4().hex[:6]}"
    bill = await _doc(client, auth, "bill", [{"sku": f"{sku}-A", "name": "A", "quantity": 2, "unit_price": 5.0},
                                             {"sku": f"{sku}-B", "name": "B", "quantity": 3, "unit_price": 4.0}])
    await _finalize(client, auth, bill)
    for index, name in ((0, "A"), (1, "B")):
        r = await _receive(client, auth, bill, {"po_line_index": index, "sku": f"{sku}-{name}", "name": name,
                                                "quantity_received": 2 if name == "A" else 3})
        assert r.status_code == 200, r.text
    state = await _state(session, auth, bill)
    first, lost = state["received_item_ids"]
    await session.execute(update(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == bill).values(state={
            **state, "received_item_ids": [first],
            "received_items": [x for x in state["received_items"] if x.get("item_id") != lost]}))
    await session.commit()
    r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    session.expire_all()
    assert (await _state(session, auth, first))["status"] == "archived"
    assert (await _state(session, auth, lost))["status"] == "archived"
    await assert_settled(client, session, auth, in_transit={"1130-P": D("22.00")})


@pytest.mark.asyncio
async def test_44_a_returns_attribution_reads_the_receipts_the_undo_acts_on(client, session, auth):
    """A note's receipt of returned goods undone and received again, with the note's stored
    goods received corrupted in between and the books rebuilt: what each sold lot reads back
    (returned_from) is what the standing receipts took, the same receipts the undo reverses."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    from celerp.services.fulfill import returned_from
    from test_credit_and_return_bounds import _cn
    from test_list_carried_totals import _rebuild
    sku = f"BA44-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (3.0, 4.0))
    await _ship(client, auth, inv, lots[0])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 2}])
    cid = uuid.UUID(str(auth["company_id"]))
    await _receive_back(client, auth, cn, sku, [lots[0]])
    session.expire_all()
    first = await returned_from(session, cid, lots)
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": cn})
    await session.execute(update(Projection).where(Projection.company_id == row.company_id, Projection.entity_id == cn)
                          .values(state={**row.state, "return_received_items": []}))
    await session.commit()
    session.expire_all()
    assert await returned_from(session, cid, lots) == first
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    session.expire_all()
    assert await returned_from(session, cid, lots) == {}
    await _receive_back(client, auth, cn, sku, [lots[0]])
    await _rebuild(session, auth["company_id"])
    session.expire_all()
    assert await returned_from(session, cid, lots) == first
    assert await _cogs(session, auth) == D("4.00")
    await assert_settled(client, session, auth)


# ── Combinations ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_a_random_history_over_two_accounts_keeps_every_scope_settled(client, session, auth, seed):
    """Heterogeneous sub-cent and whole costs on two inventory accounts, one line spanning
    them, and a random sequence of shipments, cancellations of unshipped units, returns,
    return undos and a transfer of a split part to another invoice: after every step the
    stock and the books agree on every account (stock_books.assert_settled), and what the line
    still sets aside per account is never below zero."""
    from test_credit_and_return_bounds import _cn
    from test_set_aside_goods_follow_the_lot import _split
    rng = random.Random(seed)
    sku = f"BAR-{uuid.uuid4().hex[:6]}"
    costs = [rng.choice((0.005, 0.014, 3.334, 10.0, 2.94)) for _ in range(4)]
    lots = [await _lot(client, auth, sku, 2, costs[0]), await _lot(client, auth, sku, 1, costs[1])]
    await _on_account(client, session, auth, "1131")
    lots += [await _lot(client, auth, sku, 2, costs[2]), await _lot(client, auth, sku, 1, costs[3])]
    inv = await _invoice(client, auth, [(lots[0], sku, 6)])
    await _lot(client, auth, sku, 1, 0.014)  # free stock, so the line still ships once a part went elsewhere
    shipped, cn = False, None
    ops = ["transfer", "cancel", "ship", "return", "undo", "return"]
    rng.shuffle(ops)
    for op in ops:
        if op == "transfer" and not shipped:
            part = await _split(client, auth, lots[2], 1)
            other = await _invoice(client, auth, [(part, sku, 1)])
            await _ship(client, auth, other, part)
        elif op == "cancel" and not shipped:
            await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 1}])
        elif op == "ship" and not shipped:
            await _ship(client, auth, inv, lots[0])
            shipped = True
        elif op == "return" and shipped:
            cn = cn or await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 4}])
            await _receive_back(client, auth, cn, sku, [rng.choice((lots[0], lots[3]))])
        elif op == "undo" and cn is not None:
            r = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
            assert r.status_code in (200, 409), r.text
        assert all(v >= 0 for v in (await _claims(session, auth, inv)).values())
        await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_f3_a_receipt_the_projection_forgot_entirely_still_undoes(client, session, auth):
    """A bill receives a new parcel; the stored document then loses every receipt field. Its
    receipt still stands in its events, so the undo archives the parcel, never reporting that
    nothing was received."""
    from celerp.models.projections import Projection
    from sqlalchemy import update
    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive
    sku = f"BAF3E-{uuid.uuid4().hex[:6]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "A", "quantity": 2, "unit_price": 5.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "A", "quantity_received": 2})
    assert r.status_code == 200, r.text
    state = await _state(session, auth, bill)
    (parcel,) = state["received_item_ids"]
    await session.execute(update(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == bill).values(state={
            k: v for k, v in state.items() if k not in ("received_items", "received_item_ids")}))
    await session.commit()
    r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    session.expire_all()
    assert (await _state(session, auth, parcel))["status"] == "archived"
    r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
    assert r.status_code == 200 and r.json().get("already_undone"), r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["void", "revert-to-draft"])
async def test_f3_a_bill_whose_stored_receipt_was_lost_is_not_cancelled_under_its_goods(client, session, auth, action):
    """A bill receives a new parcel; the stored document then loses every receipt field. Its
    receipt still stands in its events and the parcel is still in stock, so voiding the bill or
    taking it back to draft is refused, as for any bill holding received goods."""
    from celerp.models.projections import Projection
    from sqlalchemy import update
    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive
    sku = f"BAF3V-{uuid.uuid4().hex[:6]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "A", "quantity": 2, "unit_price": 5.0}])
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "A", "quantity_received": 2})
    assert r.status_code == 200, r.text
    state = await _state(session, auth, bill)
    (parcel,) = state["received_item_ids"]
    await session.execute(update(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == bill).values(state={
            k: v for k, v in state.items() if k not in ("received_items", "received_item_ids")}))
    await session.commit()
    r = await client.post(f"/docs/{bill}/{action}", headers=auth["headers"], json={})
    assert r.status_code == 409, r.text
    session.expire_all()
    assert (await _state(session, auth, parcel))["status"] != "archived"
    assert (await _state(session, auth, bill))["status"] not in ("void", "draft")


# ── U4 seam probes ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_seam_a_later_return_never_changes_what_an_earlier_one_took_back(client, session, auth):
    """A (10.00), B (20.00) and C (30.00), one unit each, sold. A release took 2 units back
    valued from A: one from A, the unit A never sold from the newest sold lot, C. A later
    release return valued from C finds C already back and takes B. What the first note took
    back, and what it names apart from its sales, is the same after the later return as
    before it: history is read in the order it happened."""
    from celerp.services.fulfill import returned_from
    from test_credit_and_return_bounds import _as_the_release_wrote, _cn, _return
    sku = f"BASC-{uuid.uuid4().hex[:6]}"
    a, b, c = [await _lot(client, auth, sku, 1, cost) for cost in (10.0, 20.0, 30.0)]
    for lot in (a, b, c):
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    first = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, first, sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], a, 10.0)
    before = (await client.get(f"/docs/{first}", headers=auth["headers"])).json().get("return_excess")
    cid = uuid.UUID(str(auth["company_id"]))
    session.expire_all()
    assert (await returned_from(session, cid, [a, c])) == {a: (D(1), D("10.00")), c: (D(1), D("10.00"))}
    later = await _cn(client, auth, None, [{"sku": sku, "qty": 1}])
    r = await _return(client, auth, later, sku, 1)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], c, 30.0)
    after = (await client.get(f"/docs/{first}", headers=auth["headers"])).json().get("return_excess")
    assert after == before, (before, after)
    session.expire_all()
    back = await returned_from(session, cid, [a, b, c])
    assert back[a] == (D(1), D("10.00")) and back[b] == (D(1), D("20.00")), back


@pytest.mark.asyncio
async def test_seam_a_return_entry_laid_out_another_way_keeps_its_money_on_its_account(client, session, auth):
    """A (10.00) and B (10.00) on two inventory accounts, sold and taken back on one receipt
    whose entry booked 15.00 on A's account and 5.00 on B's (a historical discrepancy the books
    keep), stored with the cost of goods sold line last. The reading takes each account's
    amount from the entry's own lines whatever their order, so the lot back on each account
    reads that account's amount, never a share of the total spread across accounts."""
    from sqlalchemy import select, update

    from celerp.models.projections import Projection
    from celerp.services import auto_je
    from celerp.services.fulfill import receipts_booked
    from test_credit_and_return_bounds import _cn, _return
    sku = f"BASJ-{uuid.uuid4().hex[:6]}"
    a = await _lot(client, auth, sku, 1, 10.0)
    await _on_account(client, session, auth, "1131")
    b = await _lot(client, auth, sku, 1, 10.0)
    for lot in (a, b):
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    back = [x["item_id"] for x in r.json()["received_items"]]
    (je,) = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.like(f"je:auto:{cn}:return:%")))).scalars().all()
    je_id, je_state = je.entity_id, dict(je.state)
    cogs, *stock = je_state["entries"]
    assert len(stock) == 2 and {x["account"] for x in stock} >= {"1131"}, je_state["entries"]
    other = next(x for x in stock if x["account"] != "1131")
    on_1131 = next(x for x in stock if x["account"] == "1131")
    lines = [{**other, "debit": 15.0}, {**on_1131, "debit": 5.0}, {**cogs, "credit": 20.0}]
    await session.execute(update(Projection).where(Projection.company_id == auth["company_id"], Projection.entity_id == je_id)
                          .values(state={**je_state, "entries": lines}))
    await session.commit()
    session.expire_all()
    cid = uuid.UUID(str(auth["company_id"]))
    key = je_id.split(":return:", 1)[1]
    assert await auto_je.return_receipt_booked(session, cid, cn, key) == {other["account"]: D("15.00"), "1131": D("5.00")}
    assert sorted((await receipts_booked(session, cid, back, "USD")).values()) == [D("5.00"), D("15.00")]


def test_seam_a_legacy_cost_move_takes_value_only_with_the_units_it_takes():
    """An older release's cost move names no allocated lot (no ``from_lot``) and its lot is no
    descendant of the line's lots. Its units leave from the last allocated lot (B), and only the
    lots that give units give value, each its share of the move's amount for those units, never
    more than it holds: A, which gave no unit, keeps exactly what it was booked at, so no money
    crosses from one lot (and its account) to another."""
    from celerp.services.auto_je import _identified, _less_moved
    snapshot = {"0": {"amount": 60.0, "provisional_qty": 0, "lots": [
        {"lot_entity_id": "A", "qty": 1, "booked": 50.0}, {"lot_entity_id": "B", "qty": 1, "booked": 10.0}]}}
    move = {"line": 0, "lot_id": "gone", "qty": 1, "amount": 30.0}
    held = _less_moved(_identified(snapshot, "USD"), [move], {("0", "gone"): None}, "USD")["0"]
    assert {lot["lot_entity_id"]: lot["booked"] for lot in held["lots"]} == {"A": D("50.00")}, held
    assert held["moved_qty"] == 1.0
    two = _less_moved(_identified(snapshot, "USD"), [{**move, "qty": 2, "amount": 40.0}], {("0", "gone"): None}, "USD")["0"]
    assert two["lots"] == [] and two["moved_qty"] == 2.0, two


@pytest.mark.asyncio
async def test_seam_goods_split_off_a_split_give_up_the_cost_their_ancestor_was_booked_at(client, session, auth):
    """An invoice sets aside a 4-unit lot booked at 41.00. Two units are split off it and one of
    those split off again; other invoices ship the grandchild and then the child. Each takes
    the running share of the lot's booked cost for its unit, the first invoice keeps the rest,
    and the books settle: the allocation follows the goods down every generation."""
    from test_set_aside_goods_follow_the_lot import _per_doc, _split
    sku = f"BASG-{uuid.uuid4().hex[:6]}"
    lot = await _lot(client, auth, sku, 4, 41.0)
    a = await _invoice(client, auth, [(lot, sku, 4)])
    child = await _split(client, auth, lot, 2)
    grandchild = await _split(client, auth, child, 1)
    b = await _invoice(client, auth, [(grandchild, sku, 1)])
    await _ship(client, auth, b, grandchild)
    c = await _invoice(client, auth, [(child, sku, 1)])
    await _ship(client, auth, c, child)
    await assert_settled(client, session, auth)
    per = await _per_doc(session, auth)
    assert {k: round(v, 2) for k, v in per.items()} == {a: 20.5, b: 10.25, c: 10.25}, per
    assert (await _cogs(session, auth)) == D("41.00")


@pytest.mark.asyncio
async def test_seam_a_sold_lot_whose_projection_lost_its_sale_still_reads_what_the_sale_relieved(client, session, auth):
    """A lot booked at 10.00 is shipped on an invoice. Its stored state later lost the link to
    that invoice and shows another cost (an item stamped before the link existed, a rebuilt
    projection). What its sale relieved is still read from the invoice its own shipment event
    names, 10.00, never its stored cost rounded."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    from celerp.services.fulfill import sale_relieved
    sku = f"BASM-{uuid.uuid4().hex[:6]}"
    lot = await _lot(client, auth, sku, 1, 10.0)
    await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    cid = uuid.UUID(str(auth["company_id"]))
    session.expire_all()
    row = await session.get(Projection, {"company_id": cid, "entity_id": lot})
    state = {k: v for k, v in row.state.items() if k != "status_doc_id"}
    state["cost_total"] = 15.0
    await session.execute(update(Projection).where(Projection.company_id == cid, Projection.entity_id == lot)
                          .values(state=state))
    await session.commit()
    session.expire_all()
    assert await sale_relieved(session, cid, {lot: state}, "USD") == {lot: D("10.00")}


@pytest.mark.asyncio
async def test_seam_the_last_receipt_of_a_bill_takes_only_its_own_lines_landed_cost(client, session, auth):
    """A bill of two stock lines at 30.00, an expense line at 30.00 and 10.00 of freight: the
    freight goes 5.00 to each stock line and none to the expense. Received stock, expense, then
    the last stock line: each parcel carries its own line's 5.00, the expense takes none, and the
    freight clearing account is empty once the last goods are in."""
    from test_money_stock_and_contact_invariants import _account_net
    from test_receipt_accounting import _doc, _finalize, _receive, _state
    frt = f"FRT-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "status": "available", "sku": frt, "name": "Freight", "quantity": 0,
        "sell_by": "piece", "inventory_type": "freight", "landed_cost_kind": "freight"})
    assert r.status_code == 200, r.text
    a, b, c = (f"BASL{x}-{uuid.uuid4().hex[:6]}" for x in "ABC")
    bill = await _doc(client, auth, "bill", [
        {"sku": a, "name": "Goods A", "quantity": 1, "unit_price": 30.0},
        {"sku": c, "name": "Supplies C", "quantity": 1, "unit_price": 30.0, "receive_as": "expense"},
        {"sku": b, "name": "Goods B", "quantity": 1, "unit_price": 30.0},
        {"entity_id": r.json()["id"], "sku": frt, "name": "Freight", "quantity": 1, "unit_price": 10.0}])
    await _finalize(client, auth, bill)
    for item in ({"po_line_index": 0, "sku": a, "name": "Goods A", "quantity_received": 1},
                 {"po_line_index": 1, "sku": c, "name": "Supplies C", "quantity_received": 1, "receive_as": "expense"},
                 {"po_line_index": 2, "sku": b, "name": "Goods B", "quantity_received": 1}):
        r = await _receive(client, auth, bill, item)
        assert r.status_code == 200, r.text
    parcels = (await _state(session, auth, bill))["received_item_ids"]
    assert [(await _state(session, auth, p))["cost_total"] for p in parcels] == [35.0, 35.0]
    assert await _account_net(session, auth["company_id"], "1130-FRT") == 0.0
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_seam_goods_of_merged_consignors_come_back_into_the_survivors_scope(client, session, auth):
    """Consignor A consigns one unit recorded at 4.00 and consignor B one of the same goods at
    6.00; both sell. A is merged into B. A release then took 2 units back valued from A's lot
    at 4.00 each: one is A's, the other the newest earlier sale, B's. Merged contacts are one
    party, so the second unit is read back from B's lot within what the receipt booked (4.00
    of B's 6.00), never left on A's lot as if B were another consignor."""
    from celerp.services.fulfill import returned_from
    from test_consignor_payable_per_consignor import _consignor
    from test_credit_and_return_bounds import _as_the_release_wrote, _cn, _return
    sku = f"BASK-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": 0, "sell_by": "piece", "status": "available"})
    assert r.status_code == 200, r.text
    template = r.json()["id"]
    a, b = await _consignor(client, auth, "Consignor A"), await _consignor(client, auth, "Consignor B")
    lots = []
    for contact, cost in ((a, 4.0), (b, 6.0)):
        r = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "consignment_in", "contact_id": contact,
            "line_items": [{"item_id": template, "sku": sku, "name": "Lot", "quantity": 1,
                            "unit_price": cost, "line_total": cost}], "total": cost})
        assert r.status_code == 200, r.text
        con = r.json()["id"]
        assert (await client.post(f"/docs/{con}/finalize", headers=auth["headers"])).status_code == 200
        r = await client.post(f"/docs/{con}/receive", headers=auth["headers"], json={"location_id": "", "received_items": [
            {"item_id": template, "sku": sku, "name": "Lot", "quantity_received": 1, "po_line_index": 0,
             "receive_as": "stock", "cost_price": cost}]})
        assert r.status_code == 200, r.text
        lots.append((await client.get(f"/docs/{con}", headers=auth["headers"])).json()["received_item_ids"][0])
        await _ship(client, auth, await _invoice(client, auth, [(lots[-1], sku, 1)]), lots[-1])
    r = await client.post("/crm/contacts/merge", headers=auth["headers"],
                          json={"target_contact_id": b, "source_contact_ids": [a]})
    assert r.status_code == 200, r.text
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], lots[0], 4.0)
    cid = uuid.UUID(str(auth["company_id"]))
    session.expire_all()
    assert await returned_from(session, cid, lots) == {lots[0]: (D(1), D("4.00")), lots[1]: (D(1), D("4.00"))}


# ── U5 regression: failed operations and retries ────────────────────────────

async def _entries(session, auth) -> int:
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry
    session.expire_all()
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar_one()


@pytest.mark.asyncio
async def test_u5_a_receipt_undo_that_fails_at_its_journal_changes_nothing_and_its_retry_undoes_once(
        client, session, auth, monkeypatch):
    """A lot on its own inventory account takes in 2 at 10.00. Its undo fails at the last step
    (the journal reversal): the lot still holds 5 at 50.00, nothing is recorded and the books
    still match the goods. The retry undoes it (3 at 30.00, the receipt's 20.00 off the lot's
    account) and a second retry reports it already undone and records nothing."""
    from celerp.services import auto_je
    sku = f"BAU5U-{uuid.uuid4().hex[:6]}"
    await _on_account(client, session, auth, "1134")
    lot = await _lot(client, auth, sku, 3, 30.0)
    doc = await _receipt_into(client, auth, lot, 2, 10.0)
    before = await _entries(session, auth)
    real = auto_je.create_for_receipt_undone

    async def _boom(*_a, **_k):
        raise RuntimeError("injected at the journal reversal")

    monkeypatch.setattr(auto_je, "create_for_receipt_undone", _boom)
    with pytest.raises(RuntimeError):
        await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    await session.rollback()
    assert await _qty_cost(session, auth, lot) == (D(5), D("50.00"))
    assert await _entries(session, auth) == before
    await assert_settled(client, session, auth)
    monkeypatch.setattr(auto_je, "create_for_receipt_undone", real)
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _qty_cost(session, auth, lot) == (D(3), D("30.00"))
    undone = await _entries(session, auth)
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200 and r.json().get("already_undone"), r.text
    assert await _entries(session, auth) == undone
    await assert_settled(client, session, auth, in_transit={"1130-P": D("20.00")})


@pytest.mark.asyncio
async def test_u5_a_return_that_fails_at_its_journal_creates_nothing_and_its_retry_takes_back_once(
        client, session, auth, monkeypatch):
    """Lots at 3.00 and 4.00 sold on one line and shipped; a note takes both back. Its receipt
    fails at the journal entry: no lot is made, nothing is recorded, the sold lots read nothing
    taken back. The retry with the same key takes back each lot's own cost, and a second retry
    with that key returns the same goods and records nothing."""
    from celerp.services import auto_je
    from celerp.services.fulfill import returned_from
    from test_credit_and_return_bounds import _cn
    sku = f"BAU5R-{uuid.uuid4().hex[:6]}"
    lots, inv = await _sold_on_one_line(client, auth, sku, (3.0, 4.0))
    await _ship(client, auth, inv, lots[0])
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 2}])
    cid = uuid.UUID(str(auth["company_id"]))
    body = {"items": [{"sku": sku, "quantity": 1, "item_id": lot} for lot in lots], "idempotency_key": f"ret-{uuid.uuid4()}"}
    before = await _entries(session, auth)
    real = auto_je.create_for_return_received

    async def _boom(*_a, **_k):
        raise RuntimeError("injected at the return's journal entry")

    monkeypatch.setattr(auto_je, "create_for_return_received", _boom)
    with pytest.raises(RuntimeError):
        await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json=body)
    await session.rollback()
    assert await _entries(session, auth) == before
    assert await returned_from(session, cid, lots) == {}
    await assert_settled(client, session, auth)
    monkeypatch.setattr(auto_je, "create_for_return_received", real)
    first = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json=body)
    assert first.status_code == 200, first.text
    taken = await _entries(session, auth)
    again = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json=body)
    assert again.status_code == 200, again.text
    assert [x["item_id"] for x in again.json()["received_items"]] == [x["item_id"] for x in first.json()["received_items"]]
    assert await _entries(session, auth) == taken
    session.expire_all()
    assert await returned_from(session, cid, lots) == {lots[0]: (D(1), D("3.00")), lots[1]: (D(1), D("4.00"))}
    await assert_settled(client, session, auth)


# ── U5 regression: a combined history, rebuilt ──────────────────────────────

@pytest.mark.asyncio
async def test_u5_a_merged_split_moved_and_corrected_history_takes_back_what_each_lot_was_booked_at(client, session, auth):
    """Lots of 2 at 10.00 and 2 at 30.00 are merged (4 at 40.00), one unit is split off and moved
    to another warehouse, and a third lot booked at 5.00 is corrected to 7.00. One invoice sells
    3 of the merged lot, the split unit and the corrected lot; the first two ship, a note takes
    back 2 of the merged lot and the split unit, then the corrected lot ships. Each lot reads
    back what its sale relieved for those units, a rebuild reads the same, undoing the return
    takes all of it back, and the books match the goods at every step."""
    from celerp.services.fulfill import returned_from
    from test_cost_restatement import _merge, _set_cost
    from test_credit_and_return_bounds import _cn
    from test_landed_cost_lineage import _location
    from test_list_carried_totals import _rebuild
    sku = f"BAU5C-{uuid.uuid4().hex[:6]}"
    merged = await _merge(client, auth, [await _lot(client, auth, sku, 2, 10.0), await _lot(client, auth, sku, 2, 30.0)])
    r = await client.post(f"/items/{merged}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    split = next(i for i in r.json()["child_ids"]) if "child_ids" in r.json() else r.json()["children"][0]["id"]
    r = await client.post(f"/items/{split}/transfer", headers=auth["headers"], json={"to_location_id": await _location(client, auth)})
    assert r.status_code == 200, r.text
    corrected = await _lot(client, auth, sku, 1, 5.0)
    r = await _set_cost(client, auth, corrected, 7.0)
    assert r.status_code == 200, r.text
    assert await _qty_cost(session, auth, merged) == (D(3), D("30.00"))
    assert await _qty_cost(session, auth, split) == (D(1), D("10.00"))
    inv = await _invoice(client, auth, [(merged, sku, 3), (split, sku, 1), (corrected, sku, 1)])
    await _ship(client, auth, inv, merged, split)
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": merged, "qty": 2}, {"sku": sku, "lot": split, "qty": 1}])
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 2, "item_id": merged}, {"sku": sku, "quantity": 1, "item_id": split}],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    await _ship(client, auth, inv, corrected)
    cid = uuid.UUID(str(auth["company_id"]))
    want = {merged: (D(2), D("20.00")), split: (D(1), D("10.00"))}
    session.expire_all()
    assert await returned_from(session, cid, [merged, split, corrected]) == want
    await assert_settled(client, session, auth)
    await _rebuild(session, auth["company_id"])
    session.expire_all()
    assert await returned_from(session, cid, [merged, split, corrected]) == want
    await assert_settled(client, session, auth)
    r = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert r.status_code == 200, r.text
    session.expire_all()
    assert await returned_from(session, cid, [merged, split, corrected]) == {}
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_u5_a_restored_copy_takes_back_what_each_lot_was_booked_at_and_can_still_undo_it(
        real_engine, real_client, tmp_path, monkeypatch):
    """The merged, split and moved history of the combined test, its return received, saved as a
    company backup and restored as a new company: the copy reads back what each lot's sale
    relieved for the units that came back, exactly as the original does, its books match its
    goods, and undoing the return in the copy takes all of it back."""
    from celerp.services.fulfill import returned_from
    from company_backup_support import download, token
    from test_company_backup import _bk_local, _bk_restore_new, _bk_setup
    from test_cost_restatement import _merge
    from test_credit_and_return_bounds import _cn
    from test_helpers import provision_company_books
    from test_landed_cost_lineage import _location
    _bk_local(monkeypatch, tmp_path)
    user, cid, tok = await _bk_setup(real_engine)
    async with maker(real_engine)() as s:
        await provision_company_books(s, cid)
        await s.commit()
    c, auth = real_client, {"headers": {"Authorization": f"Bearer {tok}"}, "company_id": cid}
    sku = f"BAU5R-{uuid.uuid4().hex[:6]}"
    merged = await _merge(c, auth, [await _lot(c, auth, sku, 2, 10.0), await _lot(c, auth, sku, 2, 30.0)])
    r = await c.post(f"/items/{merged}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    split = r.json()["child_ids"][0] if "child_ids" in r.json() else r.json()["children"][0]["id"]
    r = await c.post(f"/items/{split}/transfer", headers=auth["headers"], json={"to_location_id": await _location(c, auth)})
    assert r.status_code == 200, r.text
    inv = await _invoice(c, auth, [(merged, sku, 3), (split, sku, 1)])
    await _ship(c, auth, inv, merged, split)
    cn = await _cn(c, auth, inv, [{"sku": sku, "lot": merged, "qty": 2}, {"sku": sku, "lot": split, "qty": 1}])
    r = await c.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 2, "item_id": merged}, {"sku": sku, "quantity": 1, "item_id": split}],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    want = {merged: (D(2), D("20.00")), split: (D(1), D("10.00"))}
    async with maker(real_engine)() as s:
        assert await returned_from(s, cid, [merged, split]) == want
        await assert_settled(c, s, auth)
    copy = await _bk_restore_new(c, tok, await download(c, tok))
    mine = {"headers": {"Authorization": f"Bearer {await token(real_engine, user, copy)}"}, "company_id": copy}
    async with maker(real_engine)() as s:
        assert await returned_from(s, copy, [merged, split]) == want
        await assert_settled(c, s, mine)
    r = await c.delete(f"/docs/{cn}/receive-return", headers=mine["headers"])
    assert r.status_code == 200, r.text
    async with maker(real_engine)() as s:
        assert await returned_from(s, copy, [merged, split]) == {}
        await assert_settled(c, s, mine)
        assert await returned_from(s, cid, [merged, split]) == want


# ── A payment given back in pieces ──────────────────────────────────────────

async def _receivable_by_fund(session, auth, inv: str) -> dict:
    from sqlalchemy import select

    from celerp.models.projections import Projection
    from test_fund_legs import _by_fund
    session.expire_all()
    rows = (await session.execute(select(Projection.state).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(f"je:auto:{inv}:")))).scalars().all()
    return _by_fund([e for s in rows if s.get("status") == "posted" for e in s.get("entries") or []], "receivable")


@pytest.mark.asyncio
async def test_a_payment_given_back_in_pieces_gives_each_fund_what_one_refund_would(client, session, auth):
    """An invoice of 0.05 / 0.03 / 0.01 on three funds, paid whole: 0.04 then 0.01 given back
    leaves each fund's receivable where 0.05 given back at once does (the owner's F1 shape),
    and no piece gives a fund back less than it had already been given (a refund never pays
    a fund in)."""
    from test_fund_movements import _setup
    from test_income_accounts import _issued, _item, _line
    from test_payment_refund_accounting import _pay, _refund
    f = await _setup(client, auth)
    item = await _item(client, auth, "Gift")
    lines = [_line(item, "A", 0.05, fund_id=f["R"]), _line(item, "B", 0.03, fund_id=f["U1"]),
             _line(item, "C", 0.01, fund_id=f["U2"])]
    held = []
    for pieces in ([0.05], [0.04, 0.01]):
        inv = await _issued(client, auth, "invoice", lines, subtotal=0.09, total=0.09)
        index = await _pay(client, session, auth, inv, 0.09)
        before = await _receivable_by_fund(session, auth, inv)
        for amount in pieces:
            r = await _refund(client, inv, auth, payment_index=index, amount=amount)
            assert r.status_code == 200, r.text
            after = await _receivable_by_fund(session, auth, inv)
            assert all(after.get(k, 0) >= before.get(k, 0) for k in {*before, *after}), (pieces, before, after)
            before = after
        held.append(await _receivable_by_fund(session, auth, inv))
    assert held[0] == held[1], held


@pytest.mark.asyncio
async def test_an_invoice_paid_in_pieces_settles_each_fund_where_one_payment_would(client, session, auth):
    """An invoice of 0.05 / 0.03 / 0.01 on three funds, paid in pieces (0.04 then 0.01; 0.01,
    0.03, 0.01): at every running total each fund's receivable stands where one payment of that
    total leaves it (the owner's F1 shape), and each piece takes off the funds exactly what it
    pays, no fund ever paid back in. A piece paid and given back in full leaves the next
    payment splitting as if it had never been."""
    from test_fund_movements import _setup
    from test_income_accounts import _issued, _item, _line
    from test_payment_refund_accounting import _pay, _refund
    f = await _setup(client, auth)
    item = await _item(client, auth, "Gift")
    lines = [_line(item, "A", 0.05, fund_id=f["R"]), _line(item, "B", 0.03, fund_id=f["U1"]),
             _line(item, "C", 0.01, fund_id=f["U2"])]

    async def invoice():
        return await _issued(client, auth, "invoice", lines, subtotal=0.09, total=0.09)

    once = {}
    for total in ("0.01", "0.04", "0.05"):
        inv = await invoice()
        await _pay(client, session, auth, inv, float(total))
        once[D(total)] = await _receivable_by_fund(session, auth, inv)
    for pieces in (["0.04", "0.01"], ["0.01", "0.03", "0.01"]):
        inv = await invoice()
        before, running = await _receivable_by_fund(session, auth, inv), D(0)
        for amount in pieces:
            await _pay(client, session, auth, inv, float(amount))
            running += D(amount)
            after = await _receivable_by_fund(session, auth, inv)
            paid = {k: D(str(before.get(k, 0))) - D(str(after.get(k, 0))) for k in {*before, *after}}
            assert after == once[running] and sum(paid.values()) == D(amount) \
                and all(v >= 0 for v in paid.values()), (pieces, running, before, after, once[running])
            before = after
    inv = await invoice()
    index = await _pay(client, session, auth, inv, 0.04)
    r = await _refund(client, inv, auth, payment_index=index, amount=0.04)
    assert r.status_code == 200, r.text
    await _pay(client, session, auth, inv, 0.05)
    assert await _receivable_by_fund(session, auth, inv) == once[D("0.05")]


# ── Receipt undo: the reversal copies the receipt legs it reverses ─────────

async def _doc_cells(session, auth, doc: str, account: str | None = None) -> dict:
    """Net debit per (account, fund) of the posted auto entries of ``doc``, nonzero cells only."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{doc}:%")))).scalars().all()
    cells: dict = {}
    for row in rows:
        if (row.state or {}).get("status") != "posted":
            continue
        for e in row.state.get("entries") or []:
            if account is None or e["account"] == account:
                key = (e["account"], e.get("fund_id"))
                cells[key] = cells.get(key, D(0)) + D(str(e.get("debit") or 0)) - D(str(e.get("credit") or 0))
    return {k: v for k, v in cells.items() if v}


@pytest.mark.asyncio
async def test_a_receipt_undo_takes_the_goods_off_the_lot_account_in_the_fund_the_receipt_booked(client, session, auth):
    """Funds on. A lot on its own inventory account holds 3 at 30.00; an order line carrying an
    unrestricted fund adds 2 at 10.00 and the order is finalized into its bill. Undoing the
    receipt takes the goods off the lot, so the lot's account nets to nothing for the document
    in every fund, and what moves to the bill line's account stays in that fund."""
    from test_fund_movements import _setup
    from test_landed_cost_pools import _doc, _finalize, _receive
    funds = await _setup(client, auth)
    await _on_account(client, session, auth, "1134")
    lot = await _lot(client, auth, f"BAFB-{uuid.uuid4().hex[:6]}", 3, 30.0)
    doc = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Lot", "quantity": 2,
                                                       "unit_price": 10.0, "fund_id": funds["U1"]}])
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 2})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    cells = await _doc_cells(session, auth, doc)
    assert {k: v for k, v in cells.items() if k[0] == "1134"} == {}
    assert {k for k in cells if k[0] == "1130-P"} == {("1130-P", funds["U1"])}


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_a_receipt_undone_after_the_purchase_account_moved_puts_its_goods_where_the_bill_booked_its_line(
        client, session, auth, moved):
    """A lot on its own inventory account takes in 1 of 2 at 10.00 before the order is finalized
    into its bill, which books the other 10.00 on purchased inventory (1130-P). Purchased
    inventory then moves to a new account (or stays) and the receipt is undone: its 10.00 joins
    the bill's line on 1130-P, the account the bill booked it on, never the new one, and reverting
    the bill then leaves nothing."""
    from test_landed_cost_pools import _doc, _finalize, _receive
    from test_posting_roles_lots import _new_inventory_account, _remap
    await _on_account(client, session, auth, "1134")
    lot = await _lot(client, auth, f"BAN1-{uuid.uuid4().hex[:6]}", 3, 30.0)
    doc = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Lot", "quantity": 2, "unit_price": 10.0}])
    line = {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 1}
    assert (await _receive(client, auth, doc, line)).status_code == 200
    await _finalize(client, auth, doc)
    if moved:
        await _remap(session, auth, await _new_inventory_account(client, auth, "1137"), "inventory_purchased")
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _doc_cells(session, auth, doc) == {("1130-P", None): 20, ("2110", None): -20}
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _doc_cells(session, auth, doc) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_a_receipt_undone_after_the_purchase_account_moved_and_its_bill_reverted_leaves_nothing(
        client, session, auth, moved):
    """A lot on its own inventory account takes in 2 at 10.00 from an order finalized into its
    bill; purchased inventory then moves to a new account (or stays), the receipt is undone and
    the bill reverted to draft. Every account nets to nothing for the document."""
    from test_landed_cost_pools import _doc, _finalize, _receive
    from test_posting_roles_lots import _new_inventory_account, _remap
    await _on_account(client, session, auth, "1134")
    lot = await _lot(client, auth, f"BAN2-{uuid.uuid4().hex[:6]}", 3, 30.0)
    doc = await _doc(client, auth, "purchase_order", [{"item_id": lot, "name": "Lot", "quantity": 2, "unit_price": 10.0}])
    line = {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 2}
    assert (await _receive(client, auth, doc, line)).status_code == 200
    await _finalize(client, auth, doc)
    if moved:
        await _remap(session, auth, await _new_inventory_account(client, auth, "1137"), "inventory_purchased")
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _doc_cells(session, auth, doc) == {}
