# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""One received record per legal document of a sender. A file sent again for the same document is
a revision of it; a different document never replaces one already received, whatever state the
first is in. For an e-invoice the supplier's number is unique only within its document type and
its year (EN 16931 BT-1 with BT-3 and BT-2), so a credit note numbered like an invoice, or a number
the supplier reuses in a new year, is a document of its own. Every writer of a received identity is
a row here, driven through its own door."""
from __future__ import annotations

import dataclasses

import pytest

from l10n_b_support import zz_company
from tax_money_support import ok
from test_einvoice_category_conservation import _book, _import, _imported, _invoice, _received, _stored, _written

_FIRST = _invoice((("100.00", "S", 21),), number="2026-0001")

# second document: (how it differs from the first, expected): "own" = a record of its own,
# "revision" = the first record revised.
_SECOND = {
    "credit-note-same-year": (dict(type_code="381"), "own"),
    "invoice-next-year": (dict(issue_date="2027-01-08", due_date="2027-02-07"), "own"),
    "credit-note-next-year": (dict(type_code="381", issue_date="2027-01-08", due_date=None), "own"),
    "invoice-resent-same-year": (dict(issue_date="2026-10-06"), "revision"),
}


async def _first_in(client, auth, fmt: str, state: str) -> tuple[str, str | None]:
    """The first document received and left unbooked, booked as a draft, or booked and posted."""
    rid = await _imported(client, auth, _written(fmt, _FIRST))
    if state == "unbooked":
        return rid, None
    bill = await _book(client, auth, rid)
    if state == "posted":
        r = await client.post(f"/docs/{bill['id']}/finalize", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return rid, bill["id"]


def _second(change: dict):
    lines = (("40.00", "S", 21),)
    return dataclasses.replace(_invoice(lines, number=_FIRST.number), **change)


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("state", ["unbooked", "draft", "posted"])
@pytest.mark.parametrize("second", list(_SECOND))
async def test_a_different_document_never_replaces_one_received(client, session, second, state, fmt):
    auth = await zz_company(client, session, "zzES", "EUR")
    rid, booked = await _first_in(client, auth, fmt, state)
    before = await _stored(client, auth, rid)
    change, expected = _SECOND[second]
    other = await _imported(client, auth, _written(fmt, _second(change)))
    rows = {row["id"]: row for row in await _received(client, auth)}
    if expected == "revision":
        assert other == rid and list(rows) == [rid] and rows[rid]["revision_count"] == 2
        assert float(rows[rid]["total"]) == 48.4
        return
    assert other != rid and set(rows) == {rid, other}
    first = rows[rid]
    assert (first["revision_count"], float(first["total"]), first["booked_id"]) == (1, 121.0, booked)
    assert (await _stored(client, auth, rid))["document"] == before["document"]
    assert (rows[other]["revision_count"], float(rows[other]["total"]), rows[other]["booked_id"]) == (1, 48.4, None)
    assert rows[other]["doc_type"] == ("credit_note" if change.get("type_code") == "381" else "invoice")
    if booked is not None:
        bill = ok(await client.get(f"/docs/{booked}", headers=auth["headers"]))
        assert float(bill["total"]) == 121.0


def _bundle(document: str | None, total: float) -> dict:
    doc = {"doc_type": "invoice", "ref_id": "INV-9", "company_name": "Sender Ltd", "currency": "EUR",
           "issue_date": "2026-10-05", "line_items": [{"description": "Widget", "quantity": 1, "unit_price": total}]}
    bundle = {"version": 1, "doc": doc}
    if document is not None:
        bundle["source"] = {"installation": "inst-x", "company": "co-1", "document": document}
    return bundle


async def _bundle_in(client, auth, bundle: dict) -> str:
    r = await client.post("/docs/import-bundle", headers=auth["headers"], json=bundle, follow_redirects=False)
    assert r.status_code == 302, r.text
    return r.headers["location"].rsplit("/", 1)[-1]


# A Celerp bundle names the sender's own document, unique in its installation and company: the same
# document sent again revises it, another document is its own record; a bundle with no source block
# is keyed by its content, so only the same content lands on the same record.
_BUNDLES = {
    "bundle-same-document-resent": ((_bundle("doc-a", 100.0), _bundle("doc-a", 90.0)), "revision"),
    "bundle-other-document": ((_bundle("doc-a", 100.0), _bundle("doc-b", 100.0)), "own"),
    "bundle-no-source-other-content": ((_bundle(None, 100.0), _bundle(None, 90.0)), "own"),
    "bundle-no-source-same-content": ((_bundle(None, 100.0), _bundle(None, 100.0)), "repeat"),
}


@pytest.mark.parametrize("case", list(_BUNDLES))
async def test_a_shared_bundle_lands_on_the_record_of_its_document(client, session, case):
    auth = await zz_company(client, session, "zzES", "EUR")
    (a, b), expected = _BUNDLES[case]
    first, second = await _bundle_in(client, auth, a), await _bundle_in(client, auth, b)
    counts = {row["id"]: row["revision_count"] for row in await _received(client, auth)}
    assert counts == {"revision": {first: 2}, "repeat": {first: 1}, "own": {first: 1, second: 1}}[expected]
    assert (second == first) == (expected != "own")
