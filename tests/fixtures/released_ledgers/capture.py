"""Capture a company's books from a released Celerp into a frozen fixture of the shape
``pre366.load`` reads: its ledger events, the projection rows its handlers wrote, its chart
of accounts and its settings, exactly as stored.

Run from the release's own checkout, with this file and ``../pre366/capture.py`` (whose
company and dump helpers it uses) in that checkout's ``tests/fixtures``:
``FIXTURE_OUT=<this repo>/tests/fixtures/released_ledgers/<version>.json pytest -p no:cacheprovider
tests/fixtures/released_ledgers/capture.py``. Demo data only. The fixture is written before
the test ends, so a teardown check of that release flagging the borrowed helpers leaves it whole.

Company ``booked``: lot ``BIG`` (3 at a unit cost of 100,000,000,000,000.10, whose value the
release worked out and booked with its own arithmetic) and lot ``SMALL`` (3 at 10.10), both
in stock and booked as that release booked stock on hand.

Company ``part_received``: a bill for 3 units at 10.00 with freight of 100,000,000,000,000.10,
finalized, 1 unit received (the freight that receipt capitalised is the release's own figure).

Company ``drawn_ahead``: the same with freight of 100,000,000,000,000.06, where the receipt took
a cent more than its exact third of the freight (the release's float arithmetic).

Company ``open_run``: lot ``BIG`` (1 kg at 100,000,000,000,000.10) of which 0.333 kg is issued to a
manufacturing run left open, nothing received.

Company ``assets``: the fixed-assets demo company, started, its delivery van registered as an
asset (its fa. records)."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("pre366_capture", Path(__file__).resolve().parent.parent / "pre366" / "capture.py")
_pre366 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pre366)

# The fixed-assets module's own test fixtures: its slot contributions registered and its sample
# asset bills seeded on sign-up, as its tests run the demo company.
_FA_TESTS = Path(__file__).resolve().parents[3] / "default_modules" / "celerp-fixed-assets" / "tests"
sys.path.insert(0, str(_FA_TESTS))
_spec = importlib.util.spec_from_file_location("fa_conftest", _FA_TESTS / "conftest.py")
_fa_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fa_conftest)
_module_slots = _fa_conftest._module_slots
core_sample_records_only = _fa_conftest.core_sample_records_only
import fa_fixtures  # noqa: E402

pytestmark = pytest.mark.asyncio


async def test_capture(client, session):
    # The demo company signs up first: sign-up is refused once any company exists.
    assets = await _assets(client, session)
    auth = await _pre366._company(session)
    items = {}
    for sku, unit in (("BIG", 100000000000000.10), ("SMALL", 10.10)):
        r = await client.post("/items", headers=auth["headers"], json={
            "sku": sku, "name": sku, "quantity": 3, "cost_price": unit, "sell_by": "piece", "status": "available"})
        assert r.status_code == 200, r.text
        items[sku] = r.json()["id"]
    await _pre366._balance_sheet(client, auth)
    out = {"booked": await _pre366._dump(session, auth, items, {})}
    out["part_received"] = await _part_received(client, session, 100000000000000.10, 3, 1)
    out["drawn_ahead"] = await _part_received(client, session, 100000000000000.06, 3, 1)
    out["open_run"] = await _open_run(client, session)
    out["assets"] = assets
    Path(os.environ["FIXTURE_OUT"]).write_text(json.dumps({"companies": out}, indent=1, sort_keys=True) + "\n")


async def _ok(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


async def _part_received(client, session, shipping: float, quantity: int, receipts: int) -> dict:
    """A bill for ``quantity`` units at 10.00 with freight ``shipping``, finalized, and
    ``receipts`` receipts of one unit each."""
    auth = await _pre366._company(session)
    h = auth["headers"]
    bill = (await _ok(await client.post("/docs", headers=h, json={
        "doc_type": "bill", "contact_id": "supplier:1", "shipping": shipping,
        "line_items": [{"sku": "PART", "name": "Part", "quantity": quantity, "unit_price": 10.0}]})))["id"]
    await _ok(await client.post(f"/docs/{bill}/finalize", headers=h))
    for _ in range(receipts):
        await _ok(await client.post(f"/docs/{bill}/receive", headers=h, json={"location_id": "", "received_items": [
            {"receive_as": "stock", "po_line_index": 0, "sku": "PART", "name": "Part", "quantity_received": 1}]}))
    return await _pre366._dump(session, auth, {}, {"bill": bill})


async def _open_run(client, session) -> dict:
    auth = await _pre366._company(session)
    h = auth["headers"]
    big = (await _ok(await client.post("/items", headers=h, json={
        "sku": "BIG", "name": "BIG", "quantity": 1, "cost_price": 100000000000000.10, "sell_by": "kg",
        "status": "available"})))["id"]
    await _pre366._balance_sheet(client, auth)
    made = (await _ok(await client.post("/items", headers=h, json={
        "sku": "MADE", "name": "MADE", "quantity": 0, "sell_by": "piece", "status": "available"})))["id"]
    run = (await _ok(await client.post("/manufacturing", headers=h, json={
        "description": "open", "inputs": [{"item_id": big, "quantity": 0.333}], "output_item_id": made})))["id"]
    await _ok(await client.post(f"/manufacturing/{run}/issue", headers=h, json={}))
    return await _pre366._dump(session, auth, {"BIG": big, "MADE": made}, {"open": run})


async def _assets(client, session) -> dict:
    from celerp.models.accounting import UserCompany
    from sqlalchemy import select

    fa = await fa_fixtures.start_demo(client, session)
    van = await fa.line("Delivery van")
    asset = (await fa.register(van["source"], key="reg"))["assets"][0]["id"]
    user = (await session.execute(select(UserCompany.user_id).where(
        UserCompany.company_id == fa.auth["company_id"]))).scalars().first()
    return await _pre366._dump(session, {**fa.auth, "user_id": user}, {"VAN": asset}, {}, located=True)
