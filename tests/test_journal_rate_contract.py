# CLASS record copy (exchange rates).
"""One rate contract at the journal boundary: a rate typed on a line, a rate a line's two
amounts imply and a rate copied from a posted line are judged by one rule, so an entry the
boundary accepts can always be reversed, voided, posted again and copied.

Every writer that reverses, voids, unvoids or copies a posted entry writes its lines through
peer_lines.copy_posted_lines and emit_event; the property is checked there, over generated
lines near the bounds (amounts at the ceiling, foreign amounts of one smallest unit, with and
without a typed rate), as any writer could send them."""
from __future__ import annotations

import random
import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import bank_statement_helpers as B

_CURRENCIES = {"KWD": 3, "JPY": 0, "EUR": 2}
_BOOKS = (0.01, 1.0, 123.45, 900000000000000.0, 999999999999999.0, 1e14)
# Typed rates: an ordinary one, and finite ones too large to round to a stored rate.
_TYPED = (1.0, 1.0, 1e108, 1e120, 1e300)


def _cases(seed: int, count: int) -> list[tuple[float, str, float, str, float]]:
    """(books amount, currency, foreign amount, rate kind, typed rate) near the bounds, seeded."""
    rng = random.Random(seed)
    out = []
    for _ in range(count):
        currency, dp = rng.choice(sorted(_CURRENCIES.items()))
        unit = 10.0 ** -dp
        books = rng.choice(_BOOKS + (round(rng.uniform(0.01, 1e6), 2),))
        foreign = rng.choice((unit, 1.0, 1e14, 999999999999999.0, round(rng.uniform(unit, 1e6), dp)))
        out.append((books, currency, foreign, rng.choice(("none", "implied", "typed")), rng.choice(_TYPED)))
    return out


def _lines(books: float, currency: str, foreign: float, rate: float | None) -> list[dict]:
    typed = {} if rate is None else {"fx_rate": rate}
    return [{"account": "1111", "debit": books, "credit": 0.0, "fx_debit": foreign, "fx_currency": currency, **typed},
            {"account": "4100", "debit": 0.0, "credit": books, "fx_credit": foreign, "fx_currency": currency, **typed}]


async def _emit(session, co, lines: list[dict]) -> str:
    from celerp.events.engine import emit_event

    je = f"je:{uuid.uuid4().hex}"
    await emit_event(session, company_id=uuid.UUID(co["company_id"]), entity_id=je, entity_type="journal_entry",
                     event_type="acc.journal_entry.created",
                     data={"status": "posted", "ts": "2026-03-01", "memo": "Rate", "entries": lines},
                     actor_id=uuid.UUID(co["user_id"]), location_id=None, source="import",
                     idempotency_key=uuid.uuid4().hex, metadata_={})
    await session.commit()
    return je


async def _accepted(session, co, lines: list[dict]) -> str | None:
    """The entry id when the boundary accepts ``lines``, None when it refuses them as a person's
    error would be refused (a keyed 422 or the event schema's refusal)."""
    try:
        return await _emit(session, co, lines)
    except (HTTPException, ValidationError) as exc:
        await session.rollback()
        if isinstance(exc, HTTPException):
            assert exc.status_code == 422 and isinstance(exc.detail, dict) and exc.detail.get("message_key"), exc
        return None


async def _stored(session, co, je: str) -> list[dict]:
    from celerp.models.projections import Projection

    session.expire_all()
    return (await session.get(Projection, (uuid.UUID(co["company_id"]), je))).state["entries"]


async def test_an_accepted_entry_reverses_and_copies_with_the_rate_it_stored(client, session):
    from celerp.services.peer_lines import copy_posted_lines

    co = await B.company(client)
    accepted = 0
    for books, currency, foreign, kind, typed_rate in _cases(20261130, 60):
        rate = {"none": None, "typed": typed_rate,
                "implied": float(Decimal(str(books)) / Decimal(str(foreign)))}[kind]
        je = await _accepted(session, co, _lines(books, currency, foreign, rate))
        if je is None:
            continue
        accepted += 1
        stored = await _stored(session, co, je)
        for reverse in (True, False):
            copy = await _emit(session, co, copy_posted_lines(je, stored, reverse=reverse))
            assert [e.get("fx_rate") for e in await _stored(session, co, copy)] == \
                [e.get("fx_rate") for e in stored], (books, currency, foreign, kind)
        if kind == "none":
            # The rate the two amounts implied, typed: the same contract gives the same answer.
            typed = [{**e, "fx_rate": e["fx_rate"]} for e in _lines(books, currency, foreign, stored[0]["fx_rate"])]
            assert await _accepted(session, co, typed), (books, currency, foreign, stored[0]["fx_rate"])
    assert accepted >= 20, accepted


async def test_an_implied_rate_past_the_amount_ceiling_reverses_through_the_accountant(client, session):
    """The reviewer's case: USD 9e14 against KWD 0.001 implies a rate of 9e17, which is a rate
    and not an amount, so no amount ceiling judges it; the accountant's reversal posts."""
    co = await B.company(client)
    je = f"je:{uuid.uuid4()}"
    r = await client.post("/accounting/import/batch", headers=co["h"], json={"records": [{
        "entity_id": je, "event_type": "acc.journal_entry.created", "source": "csv",
        "idempotency_key": uuid.uuid4().hex,
        "data": {"status": "posted", "ts": "2026-03-01", "memo": "Rate",
                 "entries": _lines(900000000000000.0, "KWD", 0.001, None)}}]})
    assert r.status_code == 200 and r.json().get("created") == 1, r.text
    assert {e["fx_rate"] for e in await _stored(session, co, je)} == {9e17}
    from test_copied_lines_precision import _stored_before

    await _stored_before(session, co, je, lambda e: e,
                         peer_origin={"journal": je, "firm": "Firm", "firm_company": str(uuid.uuid4())})
    v = await client.post(f"/accounting/journal-entries/{je}/reverse", headers=co["h"], json={})
    assert v.status_code == 200, v.text
