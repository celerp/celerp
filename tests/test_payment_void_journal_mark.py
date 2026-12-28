# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A voided payment's own entry reads Voided in the journal, with a link to the entry that
reversed it.

The void posts a dated counter-entry and leaves the payment's entry as it was, so the books
keep both dates. The journal reads the counter-entry back onto the payment's entry, the
same Voided mark a voided document's entries carry, so nobody takes the payment as standing.
"""
from __future__ import annotations

import pytest
from fasthtml.common import to_xml

from test_payment_refund_accounting import _invoice, _pay, _refund
from ui.components.journal import entry_anchor, journal_rows, journal_table

pytestmark = pytest.mark.asyncio


async def _journal(client, auth) -> dict:
    r = await client.get("/accounting/journal", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return {e["je_id"]: e for e in r.json()["entries"]}


async def _entry_heading(data: dict, je_id: str) -> str:
    html = to_xml(journal_table(journal_rows({"entries": list(data.values())}, items=False), items=False))
    start = html.index(f'id="{entry_anchor(je_id)}"')
    return html[start:html.index("</tr>", start)]


async def test_a_voided_payments_entry_reads_voided_with_a_link_to_its_reversal(client, session, auth):
    inv = await _invoice(client, auth, 40.0)
    index = await _pay(client, session, auth, inv, 40.0)
    r = await client.post(f"/docs/{inv}/void-payment", headers=auth["headers"], json={"payment_index": index})
    assert r.status_code == 200, r.text

    entries = await _journal(client, auth)
    paid = entries[f"je:auto:{inv}:pay:{index}"]
    reversal = next(e for je_id, e in entries.items() if je_id.startswith(f"je:auto:{inv}:payvoid:"))
    assert paid["status"] == "posted", "the payment's own entry stays posted: the reversal is a dated entry"
    assert paid.get("reversed_by") == {"je_id": reversal["je_id"], "ts": reversal["ts"]}, \
        "the payment's entry did not name the entry that reversed it"

    heading = await _entry_heading(entries, paid["je_id"])
    assert "badge--void" in heading and "Voided" in heading
    assert f"#{entry_anchor(reversal['je_id'])}" in heading, "the Voided mark did not link to the reversal"
    assert "reversed_by" not in reversal or reversal["reversed_by"] is None


async def test_a_standing_or_refunded_payment_is_not_marked_voided(client, session, auth):
    inv = await _invoice(client, auth, 50.0)
    standing = await _pay(client, session, auth, inv, 20.0)
    refunded = await _pay(client, session, auth, inv, 30.0)
    assert (await _refund(client, inv, auth, payment_index=refunded, amount=30.0)).status_code == 200

    entries = await _journal(client, auth)
    for index in (standing, refunded):
        entry = entries[f"je:auto:{inv}:pay:{index}"]
        assert entry.get("reversed_by") is None
        assert "badge--void" not in await _entry_heading(entries, entry["je_id"])


async def test_a_voided_entry_still_reads_voided_with_its_reason():
    """The shared Voided mark keeps a voided entry's own reason on its heading."""
    data = {"entries": [{"je_id": "je:x", "ts": "2026-01-05", "memo": "Rent", "status": "void",
                         "void_reason": "Entered twice", "entries": []}]}
    heading = await _entry_heading({"je:x": data["entries"][0]}, "je:x")
    assert "badge--void" in heading and "Voided: Entered twice" in heading


async def test_the_void_mark_stands_apart_from_the_description():
    from fasthtml.common import to_xml
    from ui.components.journal import _entry_cells

    description = to_xml(_entry_cells({"ts": "2026-01-05", "source": "INV-1", "memo": "Sale", "status": "void"}, False)[2])
    assert "</span> <span" in " ".join(description.split()), description


async def test_a_voided_documents_entry_names_it_by_its_number():
    """The reason is stored with the document's internal id; the heading shows its number."""
    entry = {"je_id": "je:x", "ts": "2026-01-05", "memo": "Sale", "status": "void", "lines": [],
             "source_doc": {"doc_id": "doc:PF-2601-0005", "doc_ref": "INV-2601-0003"},
             "void_reason": "Reversed: doc:PF-2601-0005 voided"}
    heading = await _entry_heading({"je:x": entry}, "je:x")
    assert "Reversed: INV-2601-0003 voided" in heading, heading
