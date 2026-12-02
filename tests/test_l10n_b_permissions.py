# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Who may use the localization part B routes: every route refuses each role below the one it
needs and lets that role through; path ids of another company, an unknown return type, a malformed
period or box, and an e-invoice download of a draft or of a refused type are refused."""
from __future__ import annotations

import uuid

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import doc, finalized, line, ok
from test_l10n_exchange import ubl
from test_l10n_tax_returns import _path, period
from test_migration_lifecycle import _member_token

ROLES = ("viewer", "operator", "manager", "admin")


def _routes(rtype: str, per: str, invoice: str, cid: str, location: str) -> list[tuple[str, str, str, dict]]:
    """(lowest role allowed, method, path, request keywords) for every route part B adds or
    changes."""
    line_ref = {"doc_id": invoice, "line_index": 0, "digest": "stale"}
    return [
        ("manager", "GET", "/tax-returns", {}),
        ("manager", "GET", f"/tax-returns/{rtype}/periods", {}),
        ("manager", "GET", _path(rtype, per), {}),
        ("manager", "POST", _path(rtype, per, "prepare"), {}),
        ("manager", "POST", _path(rtype, per, "export"), {}),
        ("manager", "POST", _path(rtype, per, "file"), {"json": {"digest": "stale"}}),
        ("manager", "POST", _path(rtype, per, "amend"), {"json": {"reason": "Typo", "digest": "stale"}}),
        ("manager", "POST", _path(rtype, per, "lines/classify"), {"json": {**line_ref, "code_id": "x"}}),
        ("manager", "POST", _path(rtype, per, "lines/exclude"), {"json": {**line_ref, "reason": "Out"}}),
        ("manager", "POST", _path(rtype, per, "lines/unmark"), {"json": line_ref}),
        ("viewer", "GET", f"/docs/{invoice}/ubl", {}),
        ("viewer", "GET", f"/docs/{invoice}/cii", {}),
        ("operator", "POST", "/docs/import-einvoice",
         {"files": {"file": ("in.xml", ubl(), "application/xml")}}),
        ("admin", "PATCH", "/companies/me", {"json": {"settings": {"tax_ids": [], "tax_ids_fingerprint": ""}}}),
        ("admin", "PATCH", "/companies/me", {"json": {"settings": {"document_language": "es"}}}),
        ("admin", "PATCH", f"/companies/me/locations/{location}",
         {"json": {"address": {"country": "PH", "subdivision": "PH-00"}}}),
        ("operator", "PATCH", f"/crm/contacts/{cid}",
         {"json": {"fields_changed": {"tax_ids": {"new": [], "old_fingerprint": ""}}}}),
        ("operator", "PATCH", f"/crm/contacts/{cid}", {"json": {"fields_changed": {"document_language": {"new": "es"}}}}),
        ("manager", "GET", "/crm/contacts/export/csv", {}),
        ("manager", "POST", "/crm/contacts/import/batch", {"json": {"records": []}}),
    ]


async def test_permissions_b_routes(client, session, zz_modules):
    auth = await zz_company(client, session, "zzPH")
    rtype, per = "2550Q", period("zzPH")
    invoice = (await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0)])))["id"]
    cid = ok(await client.post("/crm/contacts", headers=auth["headers"],
                               json={"name": "Buyer", "contact_type": "customer"}))["id"]
    location = ok(await client.post("/companies/me/locations", headers=auth["headers"], json={
        "name": "Main", "type": "warehouse", "address": {"country": "PH"}, "is_default": True}))["id"]
    tokens = {role: await _member_token(session, auth["company_id"], role, f"{role}-{uuid.uuid4().hex[:6]}@t.test")
              for role in ROLES}

    for lowest, method, path, kwargs in _routes(rtype, per, invoice, cid, location):
        for role in ROLES:
            r = await client.request(method, path, headers={"Authorization": f"Bearer {tokens[role]}"}, **kwargs)
            if ROLES.index(role) < ROLES.index(lowest):
                assert r.status_code == 403, (role, method, path, r.status_code, r.text)
            else:
                assert r.status_code not in (401, 403), (role, method, path, r.status_code, r.text)


def _status(r, code: int, *words: str) -> None:
    assert r.status_code == code, r.text
    for word in words:
        assert word in r.text, (word, r.text)


async def test_permissions_b_path_ids_refused(client, session, zz_modules):
    auth = await zz_company(client, session, "zzPH")
    other = await zz_company(client, session, "zzPH")
    h = auth["headers"]
    per = period("zzPH")
    invoice = (await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0)])))["id"]

    # Another company's document: not found on every path that names it.
    for fmt in ("ubl", "cii"):
        _status(await client.get(f"/docs/{invoice}/{fmt}", headers=other["headers"]), 404)
    ret = ok(await client.post(_path("2550Q", per, "prepare"), headers=other["headers"]))
    for action, extra in (("lines/classify", {"code_id": "x"}), ("lines/exclude", {"reason": "Out"}),
                          ("lines/unmark", {})):
        r = await client.post(_path("2550Q", per, action), headers=other["headers"],
                              json={"doc_id": invoice, "line_index": 0, "digest": ret["digest"], **extra})
        _status(r, 404)

    # Unknown return type, malformed period, a box of no such return.
    _status(await client.get(_path("NOPE", per), headers=h), 422, "type")
    _status(await client.get("/tax-returns/NOPE/periods", headers=h), 422, "type")
    for bad in ("2026-13", "Q1", "2026-Q5"):
        _status(await client.get(_path("2550Q", bad), headers=h), 422, "period")
        _status(await client.post(_path("2550Q", bad, "prepare"), headers=h), 422, "period")
    _status(await client.get(_path("2550Q", per), headers=h, params={"box": "ZZ"}), 422, "box")

    # A draft invoice and a type the e-invoice writers refuse.
    draft = await doc(client, auth, "invoice", [line(100.0)])
    order = await doc(client, auth, "purchase_order", [line(100.0)])
    for fmt in ("ubl", "cii"):
        _status(await client.get(f"/docs/{draft}/{fmt}", headers=h), 409, "Issue the invoice first")
        _status(await client.get(f"/docs/{order}/{fmt}", headers=h), 409, "Purchase Order")

