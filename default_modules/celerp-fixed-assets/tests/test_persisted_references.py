# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Every journal contribution a fixed asset records names the line as the books persisted it:
its account, side, amount and fund, after the posting splits an amount a stored float cannot
hold, after a reversal and after Change fund moves it."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from fa_fixtures import FA, assert_contributions_resolve
from test_fund_provenance import _funds

pytestmark = pytest.mark.asyncio

D = Decimal
CHARGE = "450000000000000.06"  # a month's charge a stored float cannot hold to the cent


async def _one_month_class(fa: FA) -> str:
    base = (await fa.classes())["Vehicles"]
    body = {k: base[k] for k in ("kind", "asset_account", "accumulated_depreciation_account",
                                 "depreciation_account", "method") if base.get(k) is not None}
    return (await fa.ok(await fa.post("/classes", {**body, "name": "One-month", "life_months": 1})))["id"]


async def _contributed(fa: FA, class_id: str, name: str) -> str:
    body = {"kind": "contributed", "class_id": class_id, "name": name, "available_date": "2026-01-15",
            "cost": CHARGE, "credit_account": "3100"}
    return (await fa.operate("/assets", body, key=f"c-{uuid.uuid4().hex[:8]}"))["assets"][0]["id"]


async def _run_line(fa: FA, asset: str) -> dict:
    from celerp.services.auto_je import current_entry
    from celerp.services.money import line_parts, money_total

    mv = next(m for m in await fa.entities("fa_movement") if m["asset_id"] == asset and m["operation"] == "run")
    c = mv["contributions"][0]
    live = await current_entry(fa.session, fa.auth["company_id"], c["journal_id"])
    entries = (await fa.state(live))["entries"]
    parts = [entries[k] for k in line_parts(entries, int(c["line_index"]))]
    return {"account": parts[0]["account"], "fund_id": parts[0].get("fund_id"), **{side: money_total(p.get(side) for p in parts) for side in ("debit", "credit")}}


async def test_split_run_lines_keep_each_contribution_on_its_own_leg(fa):
    """Two charges of 450,000,000,000,000.06 post as one month's journal whose lines the books
    split into whole units and cents: each asset's contribution still names its accumulated
    depreciation credit, before and after the run is reversed."""
    await fa.ok(await fa.patch("/settings", {"first_managed_period": "2026-01-01"}))
    cls = await _one_month_class(fa)
    car = await _contributed(fa, cls, "Car")
    van = await _contributed(fa, cls, "Van")
    await fa.operate("/runs", {"month": "2026-01"}, key="run-jan")
    accumulated = (await fa.classes())["One-month"]["accumulated_depreciation_account"]
    assert await assert_contributions_resolve(fa.session, fa.auth["company_id"]) >= 4
    for asset in (car, van):
        line = await _run_line(fa, asset)
        assert (line["account"], line["debit"], line["credit"]) == (accumulated, 0, 2 * D(CHARGE)), line
    await fa.operate("/runs/2026-01/reverse", {}, key="rev-jan")
    assert await assert_contributions_resolve(fa.session, fa.auth["company_id"]) >= 2



async def test_change_fund_moves_the_split_leg_it_names(fa):
    """A car bought on a gift-fund bill line at 900,000,000,000,000.50 over three months charges
    a month the books split into whole units and cents, beside a van on the same fund. Change
    fund on the car's bill moves the car's accumulated depreciation credit onto the new fund and
    leaves the van's share where it was; every contribution still names its persisted line."""
    from test_fund_provenance import _bill_asset_on, _bought, _change_bill

    await fa.ok(await fa.patch("/settings", {"first_managed_period": "2026-01-01"}))
    funds = await _funds(fa)
    base = (await fa.classes())["Vehicles"]
    await fa.ok(await fa.patch(f"/classes/{base['id']}", {"life_months": 3}))
    bill = await _bill_asset_on(fa, funds["R"], "Outreach car", 900000000000000.5)
    await _bought(fa, "1210", 6000, funds["R"], "Outreach van")
    car = (await fa.register((await fa.line("Outreach car"))["source"], key="reg-car"))["assets"][0]["id"]
    van = (await fa.register((await fa.line("Outreach van"))["source"], key="reg-van"))["assets"][0]["id"]
    await fa.operate("/runs", {"month": "2026-01"}, key="run-jan")
    await assert_contributions_resolve(fa.session, fa.auth["company_id"])

    await fa.ok(await _change_bill(fa, bill, funds["U"]))
    acc = base["accumulated_depreciation_account"]
    car_line, van_line = await _run_line(fa, car), await _run_line(fa, van)
    assert (car_line["account"], car_line.get("fund_id")) == (acc, funds["U"]), car_line
    assert (van_line["account"], van_line.get("fund_id"), D(str(van_line["credit"]))) == (acc, funds["R"], D("2000"))
    await assert_contributions_resolve(fa.session, fa.auth["company_id"])
