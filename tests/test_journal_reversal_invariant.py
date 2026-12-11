# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A journal entry's effect is cancelled at most once: by voiding it, or by one reversal
that is itself still standing. Voiding an entry a standing reversal already cancels is
refused with what to do instead; reversing one that is void or already reversed is
refused; and when the accountant voids an entry the client has meanwhile reversed, the
client's reversal is voided with it, with a notice. Both companies' trial balances are
checked after every step, and a refusal changes nothing."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from migration_support import auth, maker, real_client, real_engine  # noqa: F401
from test_company_backup_lifecycle import _data_dir  # noqa: F401
from test_company_handoff_identity_restore import _link_verified  # noqa: F401
from test_peer_sync_end_to_end import _company_of, _route_to_app
from ui.i18n import date_text, refusal_text
from test_peer_two_way_sync import (ADJUSTED, _journals, _notices, _pair_journals, _post_journal,
                                    _received, _two_way)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]


async def _net(client, tok: str) -> dict[str, Decimal]:
    """Debit less credit per account on the trial balance."""
    r = await client.get("/accounting/trial-balance", headers=auth(tok))
    assert r.status_code == 200, r.text
    return {line["code"]: Decimal(str(line["total_debit"])) - Decimal(str(line["total_credit"]))
            for line in r.json()["lines"]}


async def _ledger_rows(engine, company_id: str) -> int:
    from celerp.models.ledger import LedgerEntry
    async with maker(engine)() as s:
        return await s.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == uuid.UUID(company_id)))


async def _books(client, engine, tok: str, firm_tok: str, client_company: str, firm_company: str):
    return (await _net(client, tok), await _net(client, firm_tok))


async def _start(real_client, real_engine, monkeypatch, amount: float = 100.0, memo: str = "Accrue audit fee"):
    """The firm posts a journal and the client takes it; both books before it, and its ids."""
    tok, firm_tok, client_company, credential, _ = await _pair_journals(real_client, real_engine)
    firm_company = _company_of(firm_tok)
    _route_to_app(monkeypatch, [])
    await _two_way(client_company, credential)  # anything the copy left to settle
    before = await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company)
    firm_je = await _post_journal(real_client, firm_tok, ADJUSTED, amount, memo)
    await _two_way(client_company, credential)
    [row] = await _received(real_client, tok)
    return tok, firm_tok, client_company, firm_company, credential, firm_je, row["id"], before


def _moved(books, before) -> dict[str, Decimal]:
    """What the steps since ``before`` left on each account, per company."""
    return tuple({code: net - base.get(code, Decimal(0)) for code, net in now.items()
                  if net != base.get(code, Decimal(0))} for now, base in zip(books, before))


async def _reverse(real_client, tok: str, je_id: str):
    return await real_client.post(f"/accounting/journal-entries/{je_id}/reverse", headers=auth(tok))


async def _void(real_client, tok: str, je_id: str):
    return await real_client.post(f"/accounting/journal-entries/{je_id}/void", json={}, headers=auth(tok))


async def test_firm_cannot_void_an_entry_the_client_reversed(real_client, real_engine, monkeypatch):
    """Original, then the client's reversal reaches the firm, then the firm voids the
    original: refused with what to do instead, nothing written in either company, and
    every later sync changes nothing."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == (
        {"6500": Decimal(100), "6200": Decimal(-100)}, {"6500": Decimal(100), "6200": Decimal(-100)})
    assert (await _reverse(real_client, tok, local)).status_code == 200
    await _two_way(client_company, credential)
    settled = await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company)
    assert _moved(settled, before) == ({}, {})

    rows = await _ledger_rows(real_engine, firm_company)
    r = await _void(real_client, firm_tok, firm_je)
    assert r.status_code == 422, r.text
    detail = refusal_text(r.json()["detail"])
    assert "Reversal of Accrue audit fee" in detail and date_text(date.fromisoformat(ADJUSTED)) in detail and "undo" in detail.lower(), detail
    assert await _ledger_rows(real_engine, firm_company) == rows  # nothing written
    assert (await _journals(real_engine, firm_company))[firm_je]["status"] == "posted"
    assert await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company) == settled

    bulk = await real_client.post("/accounting/journal-entries/bulk-void", json={"je_ids": [firm_je]},
                                  headers=auth(firm_tok))
    assert bulk.status_code == 200, bulk.text
    assert (await _journals(real_engine, firm_company))[firm_je]["status"] == "posted"
    for _ in range(2):  # retries change nothing
        await _two_way(client_company, credential)
        assert await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company) == settled


async def test_firm_void_before_sync_takes_the_client_reversal_with_it(real_client, real_engine, monkeypatch):
    """The client reverses the firm's journal and, before that reaches the firm, the firm
    voids it: on the next sync the client's entry and its reversal are both voided, with a
    notice, and the firm never posts the reversal. Both books end where they began."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    reversal = await _reverse(real_client, tok, local)
    assert reversal.status_code == 200, reversal.text
    assert (await _void(real_client, firm_tok, firm_je)).status_code == 200
    await _two_way(client_company, credential)

    client_books = await _journals(real_engine, client_company)
    assert client_books[local]["status"] == "void"
    assert client_books[reversal.json()["je_id"]]["status"] == "void"
    assert not [s for s in (await _journals(real_engine, firm_company)).values() if s.get("reverses") == firm_je]
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == ({}, {})
    told = [body for _, body, _ in await _notices(real_engine, client_company)
            if "Accrue audit fee" in body and "reversal" in body.lower() and "void" in body.lower()]
    assert len(told) == 1, told

    settled = await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company)
    rows = (await _ledger_rows(real_engine, client_company), await _ledger_rows(real_engine, firm_company))
    for _ in range(2):
        await _two_way(client_company, credential)
    assert await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company) == settled
    assert len([body for _, body, _ in await _notices(real_engine, client_company)
                if "Accrue audit fee" in body and "reversal" in body.lower() and "void" in body.lower()]) == 1
    assert (await _ledger_rows(real_engine, client_company), await _ledger_rows(real_engine, firm_company)) == rows


async def test_an_undone_reversal_lets_the_firm_void_and_cannot_be_undone_again(
        real_client, real_engine, monkeypatch):
    """The client reverses and then undoes its reversal; the firm may then void its
    journal, and the void reaches the client. Undoing the undo afterwards would cancel the
    voided entry a second time and is refused, posting nothing."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    reversal = await _reverse(real_client, tok, local)
    undo = await _reverse(real_client, tok, reversal.json()["je_id"])
    assert undo.status_code == 200, undo.text
    await _two_way(client_company, credential)
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == (
        {"6500": Decimal(100), "6200": Decimal(-100)}, {"6500": Decimal(100), "6200": Decimal(-100)})

    assert (await _void(real_client, firm_tok, firm_je)).status_code == 200, "a standing entry may be voided"
    await _two_way(client_company, credential)
    assert (await _journals(real_engine, client_company))[local]["status"] == "void"
    settled = await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company)
    assert _moved(settled, before) == ({}, {})

    rows = await _ledger_rows(real_engine, client_company)
    again = await _reverse(real_client, tok, undo.json()["je_id"])
    assert again.status_code == 422, again.text
    assert await _ledger_rows(real_engine, client_company) == rows
    await _two_way(client_company, credential)
    assert await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company) == settled


async def test_a_voided_entry_cannot_be_reversed(real_client, real_engine):
    """Within one company: a void entry, or one already reversed, cannot be reversed by a
    reversal arriving from the client either; the firm refuses it and posts nothing."""
    from celerp.services import peer_journals

    tok, firm_tok, client_company, credential, _ = await _pair_journals(real_client, real_engine)
    firm_company = _company_of(firm_tok)
    firm_je = await _post_journal(real_client, firm_tok, ADJUSTED, 30.0, "Voided first")
    assert (await _void(real_client, firm_tok, firm_je)).status_code == 200
    from celerp.db import get_session_ctx
    from celerp.models.company_peer import CompanyPeerGrant
    async with get_session_ctx() as session:
        grant = await session.scalar(select(CompanyPeerGrant).where(
            CompanyPeerGrant.company_id == uuid.UUID(firm_company),
            CompanyPeerGrant.source_company_id == uuid.UUID(client_company)).limit(1))
        rows = await _ledger_rows(real_engine, firm_company)
        with pytest.raises(Exception) as refused:
            await peer_journals.receive_journal(session, grant=grant, source_entity_id="je:client-reversal",
                                                source_revision=1, data={
                "memo": "Reversal of Voided first", "ts": ADJUSTED, "status": "posted",
                "reverses": {"origin": firm_je},
                "entries": [{"account": "6500", "debit": 0.0, "credit": 30.0},
                            {"account": "6200", "debit": 30.0, "credit": 0.0}]})
        await session.rollback()
    assert getattr(refused.value, "status_code", None) == 422, refused.value
    assert "Voided first" in refusal_text(refused.value.detail) and "Nothing was posted" in refusal_text(refused.value.detail)
    assert await _ledger_rows(real_engine, firm_company) == rows


async def test_racing_void_and_reversal_cancel_once(real_client, real_engine, monkeypatch):
    """The firm voids its journal while the client's reversal of it is arriving: whichever
    lands first wins and the other is refused, so the firm's books end where they began,
    and after the next syncs the client's do too."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    assert (await _reverse(real_client, tok, local)).status_code == 200
    await asyncio.gather(_two_way(client_company, credential), _void(real_client, firm_tok, firm_je),
                         return_exceptions=True)
    for _ in range(3):
        await _two_way(client_company, credential)
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == ({}, {})


async def test_one_sync_takes_a_reversal_and_its_undo_in_order(real_client, real_engine, monkeypatch):
    """The client reverses the firm's journal and undoes that reversal before syncing.
    However their ids sort, one sync delivers the reversal before its undo, so the firm
    takes both in that run and the original stands in both books, with nothing held."""
    from celerp.services import peer_journals

    real = peer_journals.reversal_id

    def undo_sorts_first(je_id: str) -> str:
        rid = real(je_id)
        return rid.replace("je:reversal:", "je:reversal:a" if je_id.startswith("je:reversal:")
                           else "je:reversal:z", 1)

    monkeypatch.setattr(peer_journals, "reversal_id", undo_sorts_first)
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    reversal = await _reverse(real_client, tok, local)
    undo = await _reverse(real_client, tok, reversal.json()["je_id"])
    assert undo.status_code == 200, undo.text
    assert undo.json()["je_id"] < reversal.json()["je_id"]
    results = await _two_way(client_company, credential)
    assert results["journals_out"].ok, results["journals_out"].errors
    assert results["journals_out"].attention == []
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == (
        {"6500": Decimal(100), "6200": Decimal(-100)}, {"6500": Decimal(100), "6200": Decimal(-100)})


async def test_a_reversal_follows_the_original_lines_after_the_account_changes(
        real_client, real_engine, monkeypatch):
    """The client renames the account an accountant's journal posted to and makes it its
    General expense account, then reverses the journal: the reversal takes the original
    lines back off the same accounts in both companies, not the firm's General expense."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, before = await _start(
        real_client, real_engine, monkeypatch)
    renamed = await real_client.patch("/accounting/accounts/6500", headers=auth(tok),
                                      json={"name": "Audit and review fees"})
    assert renamed.status_code == 200, renamed.text
    role = await real_client.put("/accounting/posting-accounts/general_expense", headers=auth(tok),
                                 json={"code": "6500"})
    assert role.status_code == 200, role.text
    reversal = await _reverse(real_client, tok, local)
    assert reversal.status_code == 200, reversal.text
    await _two_way(client_company, credential)
    assert _moved(await _books(real_client, real_engine, tok, firm_tok, client_company, firm_company), before) == (
        {}, {})
    firm_side = [je for je in (await _journals(real_engine, firm_company)).values()
                 if je.get("memo") == "Reversal of Accrue audit fee"]
    assert [je["status"] for je in firm_side] == ["posted"]


# A journal an older release posted and synced past today's ceiling (money.MAX_AMOUNT): every
# correction of it copies what was posted, so it is taken in both companies; a new amount past
# the ceiling is still refused where it is posted.
_HISTORICAL = 2e15


async def _stored_before(engine, company_id: str, je_id: str, line=None) -> None:
    """``je_id`` in ``company_id`` as an older release stored it: each moving side at
    _HISTORICAL, then through ``line`` when given."""
    from sqlalchemy.orm.attributes import flag_modified

    from celerp.models.projections import Projection

    async with maker(engine)() as s:
        row = await s.get(Projection, (uuid.UUID(company_id), je_id))
        older = [{**e, **{side: _HISTORICAL for side in ("debit", "credit") if e.get(side)}}
                 for e in row.state["entries"]]
        row.state = {**row.state, "entries": [line(e) for e in older] if line else older}
        flag_modified(row, "state")
        await s.commit()


async def _synced(client_company: str, credential: str) -> None:
    results = await _two_way(client_company, credential)
    for name, result in results.items():
        assert result.ok, (name, result.errors)
        assert result.attention == [], (name, result.attention)


def _figures(je: dict) -> list[tuple]:
    return sorted((e.get("debit") or 0.0, e.get("credit") or 0.0, e.get("fx_debit"), e.get("fx_credit"))
                  for e in je["entries"])


def _against_euro(entry: dict) -> dict:
    """A line an older release kept with its foreign amount on the other side."""
    if entry.get("debit"):
        return {**entry, "fx_currency": "EUR", "fx_credit": 1e15}
    return entry


def _signed(entry: dict) -> dict:
    """A line an older release's batch import kept as a negative debit in place of a credit."""
    if entry.get("credit"):
        return {**entry, "debit": -entry["credit"], "credit": 0.0}
    return entry


def _signed_legs(entry: dict) -> dict:
    """A line an older release's batch import kept as two signed legs, each a stored figure,
    whose net (123456789012345.01) no stored float keeps."""
    side, other = ("debit", "credit") if entry.get("debit") else ("credit", "debit")
    return {**entry, side: 123456789012345.0, other: -0.01}


def _as_sides(figures: list[tuple]) -> list[tuple]:
    """Each line as what it moves: a negative amount read on the opposite side, the net on its
    side when a stored float keeps it, else each leg as its own line."""
    out = []
    for d, c, fd, fc in figures:
        net = Decimal(repr(d)) - Decimal(repr(c))
        if (d >= 0 and c >= 0) or Decimal(repr(float(net))) == net:
            out.append((max(d - c, 0.0), max(c - d, 0.0), fd, fc) if d < 0 or c < 0 else (d, c, fd, fc))
        else:
            out += [(max(d, 0.0), max(-d, 0.0), fd, fc), (max(-c, 0.0), max(c, 0.0), fd, fc)]
    return sorted(out)


_OLDER = [None, _against_euro, _signed, _signed_legs]
_OLDER_IDS = ["past-ceiling", "contradictory-direction", "signed-amount", "signed-legs-net-unkept"]


@pytest.mark.parametrize("line", _OLDER, ids=_OLDER_IDS)
async def test_a_historical_firm_journal_is_reversed_undone_and_voided_in_both_companies(
        real_client, real_engine, monkeypatch, line):
    """The firm's journal, posted and synced under an older release's rules, is reversed by the
    client, the reversal undone, then the journal voided by the firm: each step reaches the other
    company with the posted figures, and syncing again changes nothing."""
    tok, firm_tok, client_company, firm_company, credential, firm_je, local, _ = await _start(
        real_client, real_engine, monkeypatch)
    await _stored_before(real_engine, firm_company, firm_je, line)
    await _stored_before(real_engine, client_company, local, line)
    posted = _figures((await _journals(real_engine, firm_company))[firm_je])

    reversal = await _reverse(real_client, tok, local)
    assert reversal.status_code == 200, reversal.text
    await _synced(client_company, credential)
    firm = await _journals(real_engine, firm_company)
    [taken] = [je for je in firm.values() if je.get("reverses") == firm_je]
    assert taken["status"] == "posted"
    swapped = sorted((c, d, fc, fd) for d, c, fd, fc in _as_sides(posted))
    assert _figures(taken) == swapped

    undo = await _reverse(real_client, tok, reversal.json()["je_id"])
    assert undo.status_code == 200, undo.text
    await _synced(client_company, credential)
    assert (await _void(real_client, firm_tok, firm_je)).status_code == 200, "an undone reversal frees the journal"
    await _synced(client_company, credential)
    assert (await _journals(real_engine, client_company))[local]["status"] == "void"

    settled = (await _journals(real_engine, client_company), await _journals(real_engine, firm_company))
    for _ in range(2):
        await _synced(client_company, credential)
    assert (await _journals(real_engine, client_company), await _journals(real_engine, firm_company)) == settled


@pytest.mark.parametrize("line", _OLDER, ids=_OLDER_IDS)
async def test_a_historical_client_journal_is_voided_in_both_companies(real_client, real_engine, monkeypatch, line):
    """The client's journal, posted and synced under an older release's rules, is voided by the
    client: the void reaches the firm's copy."""
    tok, firm_tok, client_company, credential, _ = await _pair_journals(real_client, real_engine)
    firm_company = _company_of(firm_tok)
    _route_to_app(monkeypatch, [])
    mine = await _post_journal(real_client, tok, ADJUSTED, 100.0, "Owner drawings")
    await _synced(client_company, credential)
    [copy] = [eid for eid, je in (await _journals(real_engine, firm_company)).items()
              if (je.get("peer_source") or {}).get("journal") == mine]
    await _stored_before(real_engine, client_company, mine, line)
    await _stored_before(real_engine, firm_company, copy, line)

    assert (await _void(real_client, tok, mine)).status_code == 200
    await _synced(client_company, credential)
    assert (await _journals(real_engine, firm_company))[copy]["status"] == "void"


async def test_a_client_journal_past_the_ceiling_is_new_at_the_firm_and_refused(
        real_client, real_engine, monkeypatch):
    """A client journal stored past the ceiling and never sent is a new posting in the firm's
    books: the firm refuses it and posts nothing."""
    tok, firm_tok, client_company, credential, _ = await _pair_journals(real_client, real_engine)
    firm_company = _company_of(firm_tok)
    _route_to_app(monkeypatch, [])
    await _two_way(client_company, credential)
    mine = await _post_journal(real_client, tok, ADJUSTED, 100.0, "Owner drawings")
    await _stored_before(real_engine, client_company, mine)
    results = await _two_way(client_company, credential)
    assert not results["journals_out"].ok or results["journals_out"].attention
    assert not [je for je in (await _journals(real_engine, firm_company)).values()
                if (je.get("peer_source") or {}).get("journal") == mine]


async def test_a_signed_client_journal_never_sent_is_new_at_the_firm_and_refused(
        real_client, real_engine, monkeypatch):
    """A client journal an older release stored with a negative amount, balanced, and never sent
    is a new posting in the firm's books: the firm refuses it and posts nothing."""
    from sqlalchemy.orm.attributes import flag_modified

    from celerp.models.projections import Projection

    tok, firm_tok, client_company, credential, _ = await _pair_journals(real_client, real_engine)
    firm_company = _company_of(firm_tok)
    _route_to_app(monkeypatch, [])
    await _two_way(client_company, credential)
    mine = await _post_journal(real_client, tok, ADJUSTED, 100.0, "Owner drawings")
    async with maker(real_engine)() as s:
        row = await s.get(Projection, (uuid.UUID(client_company), mine))
        debit, credit = sorted(row.state["entries"], key=lambda e: -(e.get("debit") or 0))
        signed = [debit, {**credit, "debit": -40.0, "credit": 0.0}, {**credit, "credit": 60.0}]
        row.state = {**row.state, "entries": signed}
        flag_modified(row, "state")
        await s.commit()
    results = await _two_way(client_company, credential)
    assert not results["journals_out"].ok or results["journals_out"].attention
    assert not [je for je in (await _journals(real_engine, firm_company)).values()
                if (je.get("peer_source") or {}).get("journal") == mine]
