# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An issued governed invoice still ships and takes goods back: fulfilment records what happens
to the document after issue and changes nothing that was issued."""

from __future__ import annotations

import copy

import pytest
from fastapi import HTTPException

from celerp.compliance.guard import refuse_issued_change
from l10n_b_support import zz_company  # noqa: F401
from l10n_c_support import data_dir, first_location, governed  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from line_actions_support import line, line_ids
from test_l10n_c_issuance import _authority, _run  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


async def _issued_two_lines(client, session, lot_qty=2):
    """A governed invoice the authority accepted, two lines of 2 from lots of ``lot_qty``."""
    auth = await zz_company(client, session, "zzPH")
    await governed(client, auth, "zzPH")
    loc = await first_location(client, auth)
    h = auth["headers"]
    ids = []
    for sku in ("PRV-A", "PRV-B"):
        r = await client.post("/items", headers=h, json={"sku": sku, "name": sku, "quantity": lot_qty, "sell_by": "piece",
                                                         "status": "available", "location_id": loc})
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    r = await client.post("/docs", headers=h, json={"doc_type": "invoice", "from_location_id": loc,
                                                    "line_items": [line(ids[0], 2, sku="PRV-A"), line(ids[1], 2, sku="PRV-B")]})
    assert r.status_code == 200, r.text
    d = r.json()["id"]
    r = await client.post(f"/docs/{d}/finalize", headers=h)
    assert r.status_code == 200, r.text
    await _run()
    return h, d, await line_ids(client, h, d)


async def _issued(client, h, d) -> dict:
    r = await client.get(f"/docs/{d}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json().get("legal_facts"), "the invoice must be issued under the obligation"
    return r.json()


async def test_an_issued_invoice_ships_part_of_a_lot(client, session, zz_modules, data_dir):
    h, d, lines = await _issued_two_lines(client, session, lot_qty=5)
    before = await _issued(client, h, d)
    r = await client.post(f"/docs/{d}/fulfill-lines", headers=h, json={"line_ids": lines})
    assert r.status_code == 200, r.text
    after = await _issued(client, h, d)
    assert after["legal_facts"] == before["legal_facts"] and after["total"] == before["total"]
    assert [li["item_id"] for li in after["line_items"]] != [li["item_id"] for li in before["line_items"]]


async def test_an_issued_invoice_takes_back_one_of_two_shipped_lines(client, session, zz_modules, data_dir):
    h, d, lines = await _issued_two_lines(client, session)
    r = await client.post(f"/docs/{d}/fulfill-lines", headers=h, json={"line_ids": lines})
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{d}/revert-lines", headers=h, json={"line_ids": lines[:1]})
    assert r.status_code == 200, r.text
    assert (await _issued(client, h, d))["fulfillment_status"] == "partial"


async def test_an_issued_invoice_takes_back_every_shipped_line(client, session, zz_modules, data_dir):
    h, d, lines = await _issued_two_lines(client, session)
    r = await client.post(f"/docs/{d}/fulfill-lines", headers=h, json={"line_ids": lines})
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{d}/revert-lines", headers=h, json={"line_ids": lines})
    assert r.status_code == 200, r.text


_ISSUED = {"legal_facts": {"number": "INV-1"}, "line_items": [
    {"item_id": "item:a", "entity_id": "item:a", "sku": "A", "quantity": 2, "unit_price": 10.0, "taxes": []}]}


def _lines(**change) -> dict:
    new = copy.deepcopy(_ISSUED["line_items"])
    new[0].update(change)
    return {"fields_changed": {"line_items": {"old": _ISSUED["line_items"], "new": new}}}


async def test_only_the_lot_a_line_ships_from_may_change_once_issued():
    refuse_issued_change(_ISSUED, "doc.updated", _lines(item_id="item:b", entity_id="item:b"))
    refused = [_lines(unit_price=9.0), _lines(quantity=1), _lines(sku="B"), _lines(item_id="item:b", taxes=[{"rate": 5}]),
               {"fields_changed": {"line_items": {"old": [], "new": []}}},
               {"fields_changed": {**_lines(item_id="item:b")["fields_changed"], "notes": {"old": "", "new": "x"}}},
               # What the event says the lines were is never trusted over the stored document.
               {"fields_changed": {"line_items": {"old": [{**_ISSUED["line_items"][0], "unit_price": 9.0}],
                                                  "new": [{**_ISSUED["line_items"][0], "unit_price": 9.0, "item_id": "item:b"}]}}},
               None]
    for data in refused:
        with pytest.raises(HTTPException) as exc:
            refuse_issued_change(_ISSUED, "doc.updated", data)
        assert exc.value.status_code == 409 and exc.value.detail["message_key"] == "compliance.issue_issued", data
