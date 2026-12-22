# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Every ledger line names and links where it came from.

A line posted by a document links to that document. A line with no document used to show
only its date and "--": a change in an item's value could not be traced to the item. Such a
line now names the item (its SKU and name) and links to it; any other line without a
document names and links its own journal entry. The account ledger, the profit and loss
drill-down, the general ledger detail and the journal all read the same source.
"""
from __future__ import annotations

import re
import uuid
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from sqlalchemy import select

from celerp.accounting_roles import LOT_ACCOUNT_FIELD, AccountRole
from celerp.events.engine import emit_event
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.je_keys import je_void_data
from celerp.services.ledger_rows import REVERSAL_SUFFIX
from test_cost_restatement import _invoice, _item, _set_cost, _state
from test_list_old_rule_total_ui import _browser, _token
from test_lot_value_boundary import _role
from ui.routes.financial_reports import subject_token

pytestmark = pytest.mark.asyncio


async def _value_entry(session, auth, lot: str) -> str:
    session.expire_all()
    ids = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    [je_id] = [i for i in ids if f"{lot}:value-changed:" in i]
    return je_id


async def _costed_lot(client, session, auth) -> tuple[str, str, str, str]:
    """A lot whose cost was corrected: (lot, sku, its inventory account, the entry)."""
    sku = f"LS-{uuid.uuid4().hex[:6]}"
    lot = await _item(client, auth, 100.0, sku=sku)
    r = await _set_cost(client, auth, lot, 130.0)
    assert r.status_code == 200, r.text
    account = (await _state(session, auth, lot))[LOT_ACCOUNT_FIELD]
    return lot, sku, account, await _value_entry(session, auth, lot)


async def _ledger_line(client, auth, account: str, je_id: str) -> dict:
    r = await client.get(f"/accounting/ledger/{account}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    [line] = [l for l in r.json()["lines"] if l["je_id"] == je_id]
    return line


def _row_with(html: str, text: str) -> str:
    [row] = [r for r in re.findall(r"<tr\b.*?</tr>", html, re.S) if text in r]
    return row


def _hrefs(row: str) -> list[str]:
    return [unquote(h) for h in re.findall(r'href="([^"]*)"', row)]


def _entry_link(je_id: str) -> tuple[str, str]:
    return ("/accounting", je_id)


def _journal_query(href: str) -> tuple[str, str]:
    """A link's page and the journal entry it filters the journal to."""
    parts = urlsplit(href)
    return (parts.path, dict(parse_qsl(parts.query)).get("q", ""))


async def _manual_entry(client, session, auth, memo: str, **line) -> str:
    """A manual entry with no document: cash in against retained earnings, the first line
    carrying ``line``'s extra fields."""
    cash, equity = (await _role(session, auth, AccountRole.DEFAULT_DEPOSIT.value),
                    await _role(session, auth, AccountRole.RETAINED_EARNINGS.value))
    r = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": "2026-02-10", "memo": memo, "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": cash, "debit": 25.0, "credit": 0.0, **line}, {"account": equity, "debit": 0.0, "credit": 25.0}]})
    assert r.status_code == 200, r.text
    return r.json().get("je_id") or r.json()["id"]


async def test_lot_value_change_line_names_and_links_the_item(client, session, auth):
    lot, sku, account, je_id = await _costed_lot(client, session, auth)

    line = await _ledger_line(client, auth, account, je_id)

    assert line["source"]["kind"] == "item" and line["source"]["id"] == lot, line
    assert sku in line["source"]["label"], line
    # With no document, the line's reference is its source, as on the statement.
    assert line["doc_ref"] == line["source"]["label"], line
    async with _browser(_token(auth)) as ui:
        r = await ui.get(f"/reports/ledger/{account}")
    assert r.status_code == 200, r.text[:300]
    # The item's opening stock names it too; this is the correction's row.
    row = _row_with(r.text, "Stock cost corrected")
    assert sku in row and f"/inventory/{lot}" in _hrefs(row), row


async def test_earlier_value_change_entry_resolves_its_item(client, session, auth):
    """An entry booked before entries named their item still finds it, through the item
    change it was booked for."""
    lot, sku, account, je_id = await _costed_lot(client, session, auth)
    event = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == je_id,
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalar_one()
    event.metadata_ = {k: v for k, v in (event.metadata_ or {}).items() if k in ("trigger", "event")}
    await session.commit()

    line = await _ledger_line(client, auth, account, je_id)

    assert line["source"] == {"kind": "item", "id": lot, "label": line["source"]["label"]}, line
    assert sku in line["source"]["label"]


async def test_only_an_items_own_entry_id_names_the_item():
    """An entry's id names an item only when it is one of the entries an item books for its own
    value; any other id, even one that holds the same words, names none."""
    from celerp.services.lot_origin import LOT_ENTRY_KINDS, lot_entry_id, lot_of_entry

    for kind in LOT_ENTRY_KINDS:
        own = lot_entry_id("item:abc", kind, 7)
        assert lot_of_entry(own) == "item:abc"
        assert lot_of_entry(own.replace("je:auto:", "je:doc:", 1)) is None
    assert lot_of_entry("je:auto:item:abc:writeoff_cost:0") is None


async def test_pnl_drilldown_line_links_the_item(client, session, auth):
    """Units found in a count are a stock gain on the profit and loss statement; opening
    that line from the statement shows which item it was."""
    sku = f"LP-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": 5, "sell_by": "piece", "status": "available", "cost_price": 10.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    assert (await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 8})).status_code == 200
    gain = await _role(session, auth, AccountRole.STOCK_GAIN.value)

    async with _browser(_token(auth)) as ui:
        r = await ui.get(f"/reports/ledger/{gain}", params={"src": "pnl"})

    assert r.status_code == 200, r.text[:300]
    row = _row_with(r.text, sku)
    assert f"/inventory/{lot}" in _hrefs(row), row


async def test_journal_line_without_document_links_the_entry(client, session, auth):
    """A manual entry has no document and no item: its line names and links the entry."""
    cash, equity = (await _role(session, auth, AccountRole.DEFAULT_DEPOSIT.value),
                    await _role(session, auth, AccountRole.RETAINED_EARNINGS.value))
    r = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": "2026-02-10", "memo": "Owner top-up", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": cash, "debit": 25.0, "credit": 0.0}, {"account": equity, "debit": 0.0, "credit": 25.0}]})
    assert r.status_code == 200, r.text
    je_id = r.json().get("je_id") or r.json()["id"]

    line = await _ledger_line(client, auth, cash, je_id)

    assert line["source"]["kind"] == "entry" and line["source"]["id"] == je_id, line
    assert line["source"]["label"], line
    async with _browser(_token(auth)) as ui:
        r = await ui.get(f"/reports/ledger/{cash}")
    row = _row_with(r.text, "Owner top-up")
    assert _entry_link(je_id) in [_journal_query(h) for h in _hrefs(row)], row
    assert "--" not in re.sub(r"<[^>]+>", "|", row).split("|"), row


async def test_an_entry_link_opens_that_entry_alone(client, session, auth):
    """The journal filtered by an entry's id shows that entry and no other."""
    first, second = await _manual_entry(client, session, auth, "First top-up"), \
        await _manual_entry(client, session, auth, "Second top-up")
    async with _browser(_token(auth)) as ui:
        r = await ui.get("/accounting", params={"q": first, "from": "2026-02-10", "to": "2026-02-10"})
    assert r.status_code == 200, r.text[:300]
    assert "First top-up" in r.text and "Second top-up" not in r.text, second


async def test_general_ledger_detail_names_the_item(client, session, auth):
    lot, sku, account, je_id = await _costed_lot(client, session, auth)

    r = await client.get("/accounting/general-ledger", headers=auth["headers"], params={"include_lines": "true"})

    assert r.status_code == 200, r.text
    lines = [l for row in r.json()["rows"] for l in row.get("lines", []) if l["je_id"] == je_id]
    assert lines and all(l["source"]["kind"] == "item" and l["source"]["id"] == lot for l in lines), lines
    assert all(sku in l["source"]["label"] for l in lines)


async def test_journal_names_the_item(client, session, auth):
    lot, sku, _, je_id = await _costed_lot(client, session, auth)

    r = await client.get("/accounting/journal", headers=auth["headers"])

    assert r.status_code == 200, r.text
    [entry] = [e for e in r.json()["entries"] if e["je_id"] == je_id]
    assert entry["source"]["kind"] == "item" and entry["source"]["id"] == lot, entry
    assert sku in entry["source"]["label"]


async def test_document_lines_keep_their_document_link(client, session, auth):
    lot = await _item(client, auth, 100.0)
    doc_id = await _invoice(client, session, auth, lot)
    r = await client.get(f"/accounting/journal/by-doc/{doc_id}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    entry = r.json()["entries"][0]
    account = entry["lines"][0]["account"]

    line = await _ledger_line(client, auth, account, entry["je_id"])

    assert line["doc_id"] == doc_id, line
    async with _browser(_token(auth)) as ui:
        r = await ui.get(f"/reports/ledger/{account}")
    assert f"/docs/{doc_id}" in _hrefs(r.text), r.text[:300]


async def test_a_voided_value_change_reversal_names_the_item(client, session, auth):
    """The reversal of a voided value change, posted on a day the person picked, is traced
    to the same item as the change."""
    lot, sku, account, je_id = await _costed_lot(client, session, auth)
    entry = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == je_id))).scalar_one()
    await emit_event(session, company_id=auth["company_id"], entity_id=je_id, entity_type="journal_entry",
                     event_type="acc.journal_entry.voided", data={**je_void_data("Entered twice", entry.state), "reversed_on": entry.state["ts"][:10]},
                     actor_id=None, location_id=None, source="test", idempotency_key=f"test:void:{je_id}")
    await session.commit()

    line = await _ledger_line(client, auth, account, je_id + REVERSAL_SUFFIX)

    assert line["source"]["kind"] == "item" and line["source"]["id"] == lot, line
    assert sku in line["source"]["label"]


async def test_stock_made_available_names_the_item(client, session, auth):
    """A draft made available is put on the books by an entry with no document; its line
    names and links the item."""
    sku = f"LM-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": 2, "sell_by": "piece", "status": "draft", "cost_price": 15.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    r = await client.post("/items/bulk/make-available", headers=auth["headers"], json={"entity_ids": [lot]})
    assert r.status_code == 200, r.text
    session.expire_all()
    ids = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    [je_id] = [i for i in ids if f"{lot}:made-available:" in i]
    account = (await _state(session, auth, lot))[LOT_ACCOUNT_FIELD]

    line = await _ledger_line(client, auth, account, je_id)

    assert line["source"]["kind"] == "item" and line["source"]["id"] == lot, line
    assert sku in line["source"]["label"]


@pytest.mark.parametrize("path", [
    "/reports/export/general-ledger/csv",
    "/reports/export/extended-journal/csv", "/reports/print/extended-journal",
    "/accounting/export/journal/csv", "/accounting/print/journal"])
async def test_every_print_and_export_of_entries_names_the_item(client, session, auth, path):
    lot, sku, _, _ = await _costed_lot(client, session, auth)

    async with _browser(_token(auth)) as ui:
        r = await ui.get(path)

    assert r.status_code == 200, r.text[:300]
    assert sku in r.text, r.text[:600]


async def test_statement_line_without_document_names_and_links_the_entry(client, session, auth):
    """A manual entry against a customer shows on their statement with the entry's name and a
    link to it, on screen and in the statement's export."""
    r = await client.post("/crm/contacts", headers=auth["headers"], json={"name": f"Buyer {uuid.uuid4().hex[:4]}"})
    assert r.status_code == 200, r.text
    contact = r.json().get("id") or r.json()["entity_id"]
    receivable = await _role(session, auth, AccountRole.RECEIVABLE.value)
    equity = await _role(session, auth, AccountRole.RETAINED_EARNINGS.value)
    r = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": "2026-02-11", "memo": "Opening balance owed", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": receivable, "debit": 40.0, "credit": 0.0, "contact": contact},
            {"account": equity, "debit": 0.0, "credit": 40.0}]})
    assert r.status_code == 200, r.text
    je_id = r.json().get("je_id") or r.json()["id"]
    label = (await _ledger_line(client, auth, receivable, je_id))["source"]["label"]
    subject = {"account": subject_token("c", contact), "date_from": "2026-02-01", "date_to": "2026-02-28"}
    r = await client.get(f"/accounting/soa/{contact}", headers=auth["headers"],
                         params={"date_from": "2026-02-01", "date_to": "2026-02-28"})
    assert r.status_code == 200, r.text
    [line] = [row for row in r.json()["rows"] if row["je_id"] == je_id]
    assert line["doc_ref"] == label == line["source"]["label"], line

    async with _browser(_token(auth)) as ui:
        page = await ui.get("/reports/statement", params=subject)
        exported = await ui.get("/reports/export/statement/csv", params=subject)

    assert page.status_code == 200, page.text[:300]
    row = _row_with(page.text, "2026-02-11")
    assert label in row and _entry_link(je_id) in [_journal_query(h) for h in _hrefs(row)], row
    assert exported.status_code == 200 and label in exported.text, exported.text[:400]


async def test_bank_matching_reads_entries_without_a_document(client, session, auth):
    """Bank statement matching reads the same source map; an item entry and a manual entry,
    neither with a document, carry no identifier and break nothing."""
    from celerp_accounting.bank_statements import _entry_identifiers

    _, _, _, value_je = await _costed_lot(client, session, auth)
    manual_je = await _manual_entry(client, session, auth, "Float")

    assert await _entry_identifiers(session, uuid.UUID(str(auth["company_id"])), [value_je, manual_je]) == {}
