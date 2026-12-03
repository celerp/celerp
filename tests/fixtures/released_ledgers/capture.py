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
in stock and booked as that release booked stock on hand."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("pre366_capture", Path(__file__).resolve().parent.parent / "pre366" / "capture.py")
_pre366 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pre366)

pytestmark = pytest.mark.asyncio


async def test_capture(client, session):
    auth = await _pre366._company(session)
    items = {}
    for sku, unit in (("BIG", 100000000000000.10), ("SMALL", 10.10)):
        r = await client.post("/items", headers=auth["headers"], json={
            "sku": sku, "name": sku, "quantity": 3, "cost_price": unit, "sell_by": "piece", "status": "available"})
        assert r.status_code == 200, r.text
        items[sku] = r.json()["id"]
    await _pre366._balance_sheet(client, auth)
    out = {"companies": {"booked": await _pre366._dump(session, auth, items, {})}}
    Path(os.environ["FIXTURE_OUT"]).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
