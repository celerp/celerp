"""A write-off or count list asked for twice under one request key is one list, named by both answers."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio


async def _location(client, headers) -> str:
    r = await client.post("/companies/me/locations", headers=headers, json={"name": "Shop", "type": "warehouse"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _item(client, headers, location: str) -> str:
    r = await client.post("/items", headers=headers, json={
        "sku": "KEY-1", "name": "Goods", "quantity": 5, "sell_by": "piece", "location_id": location,
        "status": "available"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.parametrize("path", ["/lists/writeoff", "/lists/audit"])
async def test_the_second_answer_names_the_list_the_first_made(client, auth, path):
    headers = auth["headers"]
    location = await _location(client, headers)
    item = await _item(client, headers, location)
    body = {"idempotency_key": "one-click",
            **({"entity_ids": [item]} if path == "/lists/writeoff" else {"location_id": location})}
    answers = [await client.post(path, headers=headers, json=body) for _ in range(2)]
    assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]
    assert answers[0].json() == answers[1].json()
    made = await client.get(f"/lists/{answers[1].json()['id']}", headers=headers)
    assert (made.status_code, made.json()["ref_id"]) == (200, answers[1].json()["ref_id"])


async def test_a_key_used_for_another_list_is_refused(client, auth):
    headers = auth["headers"]
    location = await _location(client, headers)
    item = await _item(client, headers, location)
    first = await client.post("/lists/audit", headers=headers, json={"location_id": location, "idempotency_key": "k"})
    assert first.status_code == 200, first.text
    second = await client.post("/lists/writeoff", headers=headers, json={"entity_ids": [item], "idempotency_key": "k"})
    assert second.status_code == 409
    assert second.json()["detail"]["message_key"] == "documents.err_already_submitted"
