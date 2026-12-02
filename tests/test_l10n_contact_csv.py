# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Contact CSV with tax identities: the export writes the number valid today under tax_id and every
row under tax_ids (JSON); the batch import reads tax_ids, else converts a plain tax_id by the
country rule, checks each row by the one identity rule and lists a failing line as an error
without writing it."""
from __future__ import annotations

import csv
import io
import json
import uuid

from l10n_b_support import contact_state, zz_company
from tax_money_support import contact, ok
from test_helpers import refused_records
from test_l10n_tax_identities import _contact_tax_ids, _row


def _record(name: str, **data) -> dict:
    return {"entity_id": f"contact:{uuid.uuid4()}", "event_type": "crm.contact.created",
            "data": {"name": name, "email": f"{uuid.uuid4().hex[:8]}@t.test", **data},
            "source": "csv_import", "idempotency_key": f"k-{uuid.uuid4().hex}"}


async def _batch(client, auth, *records: dict) -> dict:
    return ok(await client.post("/crm/contacts/import/batch", headers=auth["headers"],
                                json={"records": list(records)}))


async def _by_name(client, auth) -> dict[str, dict]:
    r = ok(await client.get("/crm/contacts", headers=auth["headers"], params={"limit": 500}))
    return {c["name"]: c for c in r["items"] if not c.get("is_self")}


async def test_contact_csv_tax_ids_roundtrip(client, session):
    auth = await zz_company(client, session)
    rows = [_row("111111111"), _row("222222222", "2026-11-01"), _row("X-1", None, "other", "Old number")]
    cid = await contact(client, auth, "Buyer PH", "customer")
    ok(await _contact_tax_ids(client, auth, cid, rows))

    r = await client.get("/crm/contacts/export/csv", headers=auth["headers"])
    assert r.status_code == 200, r.text
    [exported] = [c for c in csv.DictReader(io.StringIO(r.text)) if c["name"] == "Buyer PH"]
    assert exported["tax_id"] == "222222222"
    assert json.loads(exported["tax_ids"]) == rows

    # The exported cell re-imports to the same rows on a second company.
    other = await zz_company(client, session)
    result = await _batch(client, other, _record("Buyer PH", tax_ids=exported["tax_ids"]))
    assert (result["created"], result["errors"]) == (1, []), result
    [imported] = (await _by_name(client, other)).values()
    assert (await contact_state(client, other, imported["entity_id"]))["tax_ids"] == rows
    assert "tax_id" not in await contact_state(client, other, imported["entity_id"])

    # Every V13 case is listed against its own line and nothing of it is written.
    bad = {
        "Not JSON": "ph-tin 123",
        "Not rows": json.dumps({"scheme": "ph-tin"}),
        "Scheme outside the pack": json.dumps([_row("123456789", scheme="es-nif")]),
        "Empty number": json.dumps([_row("")]),
        "Number over 64": json.dumps([_row("1" * 65)]),
        "Bad date": json.dumps([_row("123456789", "2026-13-01")]),
        "Duplicate": json.dumps([_row("123456789"), _row("987654321")]),
    }
    result = await _batch(client, other, *(_record(name, tax_ids=cell) for name, cell in bad.items()),
                          _record("Clean line", tax_ids=json.dumps([_row("333333333")])))
    assert result["created"] == 1, result
    assert set(refused_records(result["errors"])) == set(bad), result
    assert set(await _by_name(client, other)) == {"Buyer PH", "Clean line"}

    # A file with only tax_id converts by the country rule; a 70-character value stays whole.
    long_value = "7" * 70
    result = await _batch(client, other, _record("Plain PH", tax_id="444444444"),
                          _record("Long value", tax_id=long_value))
    assert (result["created"], result["errors"]) == (2, []), result
    found = await _by_name(client, other)
    plain = await contact_state(client, other, found["Plain PH"]["entity_id"])
    longer = await contact_state(client, other, found["Long value"]["entity_id"])
    assert plain["tax_ids"] == [{"scheme": "ph-tin", "number": "444444444", "label": "", "valid_from": None}]
    assert longer["tax_ids"] == [{"scheme": "other", "number": long_value, "label": "", "valid_from": None}]
    assert "tax_id" not in plain and "tax_id" not in longer
