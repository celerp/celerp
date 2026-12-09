# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""ACC-004: every journal entry carries a readable number, derived from the ledger and never stored.

A document's entry reads as the document's own number (a second entry for the same document
gets -2, -3 in the order they were made); any other entry reads JE-nnnnn, its place among the
company's other entries. The number is the same every time it is asked for, whatever is posted
later or back-dated, unique within a company, and the search finds an entry by it or by its
old id."""

from __future__ import annotations

import re
import uuid

import pytest

from test_journal_gl_soa import _h, _invoice, _journal, _post_manual_je, _reg

_PLAIN = re.compile(r"JE-\d{5}")


async def _manual(client, tok, ts, memo):
    r = await _post_manual_je(client, tok, [
        {"account": "1120", "debit": 10.0, "credit": 0},
        {"account": "4100", "debit": 0, "credit": 10.0}], ts=ts, memo=memo)
    assert r.status_code == 200, r.text
    return r.json()["je_id"]


async def _numbers(client, tok, **params) -> dict[str, str]:
    data = await _journal(client, tok, **{"date_from": "2000-01-01", **params})
    assert all(e["entry_no"] for e in data["entries"])
    return {e["je_id"]: e["entry_no"] for e in data["entries"]}


@pytest.mark.asyncio
async def test_plain_entries_read_je_numbers_in_the_order_they_were_made(client):
    tok = await _reg(client)
    first = await _manual(client, tok, "2026-03-01", "first")
    second = await _manual(client, tok, "2026-01-01", "back-dated, made second")
    numbers = await _numbers(client, tok)
    assert _PLAIN.fullmatch(numbers[first]) and _PLAIN.fullmatch(numbers[second])
    assert int(numbers[second][3:]) == int(numbers[first][3:]) + 1


@pytest.mark.asyncio
async def test_a_number_never_changes_when_more_is_posted(client):
    tok = await _reg(client)
    first = await _manual(client, tok, "2026-03-01", "first")
    before = await _numbers(client, tok)
    await _manual(client, tok, "2025-01-01", "older date, made later")
    inv = await _invoice(client, tok)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    after = await _numbers(client, tok)
    assert {k: after[k] for k in before} == before
    assert after[first] == before[first]
    # Asking for a narrower window does not renumber what is left in it.
    window = await _numbers(client, tok, date_from="2026-03-01", date_to="2026-03-31")
    assert window[first] == before[first]


@pytest.mark.asyncio
async def test_a_documents_entries_read_as_the_document_number(client):
    tok = await _reg(client)
    inv = await _invoice(client, tok, total=120.0)
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    ref = (await client.get(f"/docs/{inv}", headers=_h(tok))).json()["ref_id"]
    pay = await client.post(f"/docs/{inv}/payment", headers=_h(tok), json={
        "payment_date": "2026-02-10", "amount": 120.0, "method": "transfer", "bank_account": "1111"})
    assert pay.status_code == 200, pay.text
    data = await _journal(client, tok, date_from="2000-01-01")
    mine = [e for e in data["entries"] if (e["source_doc"] or {}).get("doc_id") == inv]
    assert sorted(e["entry_no"] for e in mine) == [ref, f"{ref}-2"]
    # The document's own page of entries carries the same numbers.
    by_doc = (await client.get(f"/accounting/journal/by-doc/{inv}", headers=_h(tok))).json()["entries"]
    assert sorted(e["entry_no"] for e in by_doc) == [ref, f"{ref}-2"]


@pytest.mark.asyncio
async def test_numbers_are_unique_in_a_company_and_kept_by_a_void(client):
    tok = await _reg(client)
    ids = [await _manual(client, tok, "2026-01-05", f"m{i}") for i in range(3)]
    for _ in range(2):
        inv = await _invoice(client, tok)
        assert (await client.post(f"/docs/{inv}/finalize", headers=_h(tok))).status_code == 200
    before = await _numbers(client, tok)
    assert len(set(before.values())) == len(before)
    r = await client.post(f"/accounting/journal-entries/{ids[0]}/void", headers=_h(tok), json={"reason": "typo"})
    assert r.status_code == 200, r.text
    after = await _numbers(client, tok)
    assert after == before and len(set(after.values())) == len(after)


@pytest.mark.asyncio
async def test_a_piece_of_an_internal_id_finds_nothing(client):
    """Only a whole internal id finds its entry: a fragment of one (an amount like -5 typed
    into the box, part of a uuid) must not match ids the reader never sees."""
    tok = await _reg(client)
    entry = await _manual(client, tok, "2026-01-05", "findable")
    fragment = entry.split(":")[-1][9:18]  # the uuid's middle groups, e.g. "-4a1b-9c2"
    found = await _journal(client, tok, date_from="2000-01-01", q=fragment)
    assert found["entries"] == [], fragment
    found = await _journal(client, tok, date_from="2000-01-01", q="je:manual")
    assert found["entries"] == []


@pytest.mark.asyncio
async def test_the_search_finds_an_entry_by_its_number_or_its_old_id(client):
    tok = await _reg(client)
    entry = await _manual(client, tok, "2026-01-05", "findable")
    await _manual(client, tok, "2026-01-06", "other")
    number = (await _numbers(client, tok))[entry]
    for term in (number, number.lower(), entry, entry.upper()):
        found = await _journal(client, tok, date_from="2000-01-01", q=term)
        assert [e["je_id"] for e in found["entries"]] == [entry], term


@pytest.mark.asyncio
async def test_numbers_are_counted_per_company(client, session):
    from celerp.services.auth import decode_access_token
    from celerp_accounting.routes import _je_ordinals

    tok = await _reg(client)
    entry = await _manual(client, tok, "2026-01-05", "mine")
    company = uuid.UUID(str(decode_access_token(tok)["company_id"]))
    assert entry in await _je_ordinals(session, company)
    assert await _je_ordinals(session, uuid.uuid4()) == {}
