# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Journal entries and the lock date between a client company and its accountant.

The accountant's company (the firm) holds the client's copy and a key it issued to the
client. On the client's own sync run the client fetches the firm's manual journal entries
and lock date, posts each journal once in its own books, and sends its own manual journal
entries, its reversals of the firm's journals among them, back to the firm. Each side is
told what the other did: the client by a notice, the firm by its firm view. A journal
that arrived from the other side is never sent back to it, and an entry a document posted
is never sent at all: the document carries it.
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import PERIOD_LOCK_PATH, catalog_refusal, period_locked_refusal
from celerp.events.engine import emit_event, write_period_lock
from celerp.importers.results import keyed_reason, message_text
from celerp.models.company import Company
from celerp.models.company_peer import CompanyPeerDelivery, CompanyPeerIdentity
from celerp.models.projections import Projection
from celerp.schemas.numbers import LineFigure
from celerp.services import journal_reversals, peer_access, peer_accounts, peer_attention
from celerp.services.business_time import business_date_of
from celerp.services.company_lock import lock_company, locked_company
from celerp.services.je_keys import je_void_data
from celerp.services.money import books_currency, line_sides, money_display, money_text, money_total, to_decimal
from celerp.services.peer_lines import copied_header, copy_posted_lines
from celerp.services.posting_readiness import account_names
from ui.i18n import available_langs, date_text, t

FROM_ACCOUNTANT = "/settings/connectors/celerp#from-accountant"
# Period lock under an address of its own, so moving the lock date for older stock never
# withdraws these notices (notifications.service.mark_done).
LOCK_DATE = f"{PERIOD_LOCK_PATH}#period-lock-content"
_CATEGORY = "integrations"
_PAGE = 100
# The delivery marks of the firm's journals the client fetched.
INBOUND = "journals_in"
# Where a journal of the firm's comes from in the client's books (peer_lines.ORIGINS), and
# why it waits there when those books use funds.
ORIGIN = "accountant"
CLIENT_ORIGIN = "client"


# ---- shared ----------------------------------------------------------------------------

def local_id(firm_company: uuid.UUID, firm_journal: str) -> str:
    """The client's id for a journal of the firm's: the same on every run."""
    return "je:peer:" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"celerp-peer-journal:{firm_company}:{firm_journal}"))


def reversal_id(je_id: str) -> str:
    """The id of the one reversal a journal from the firm, or a reversal of one, may have."""
    return "je:reversal:" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"celerp-peer-reversal:{je_id}"))


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _amounts(line: dict) -> list[tuple[str, Decimal]]:
    """The side and amount of each figure the line moves (line_sides), a line moving nothing
    read as Cr 0."""
    return [(side, amount) for leg in line_sides(line)
            for side, key in (("Dr", "debit"), ("Cr", "credit")) if (amount := to_decimal(leg.get(key) or 0))
            ] or [("Cr", Decimal(0))]


async def _names(session: AsyncSession, company_id: uuid.UUID, entries: list[dict]) -> dict[str, str]:
    return await account_names(session, company_id, {line.get("account") for line in entries})


def _lines_text(entries: list[dict], names: dict[str, str], currency: str) -> str:
    """Each line as its account, with its name from ``names``, then side and amount in the books
    ``currency``'s precision (money_display): "6500 Audit fees Dr 125.00; 6200 Accruals Cr 125.00"."""
    out = []
    for line in entries:
        code = line.get("account")
        account = code if names[code] == code else f"{code} {names[code]}"
        out += [f"{account} {side} {money_display(amount, currency)}" for side, amount in _amounts(line)]
    return "; ".join(out)


async def _notify(session: AsyncSession, company_id: uuid.UUID, key: str, *,
                  action_url: str = FROM_ACCOUNTANT, **params) -> None:
    """One unmissable notice to the company, told once; the caller commits."""
    from celerp.notifications import service as notification_service
    await notification_service.notify_once(
        session, company_id, _CATEGORY, t(f"{key}.title", "en", **params),
        t(f"{key}.body", "en", **params), action_url=action_url,
        i18n={"title": f"{key}.title", "body": f"{key}.body", "params": params})


async def delivery_marks(session: AsyncSession, company_id: uuid.UUID, grant_id: uuid.UUID,
                         entity: str, entity_ids: list[str]) -> dict[str, CompanyPeerDelivery]:
    if not entity_ids:
        return {}
    rows = (await session.scalars(select(CompanyPeerDelivery).where(
        CompanyPeerDelivery.company_id == company_id, CompanyPeerDelivery.grant_id == grant_id,
        CompanyPeerDelivery.entity == entity, CompanyPeerDelivery.entity_id.in_(entity_ids)))).all()
    return {row.entity_id: row for row in rows}


async def mark(session: AsyncSession, *, company_id: uuid.UUID, grant_id: uuid.UUID, entity: str,
               entity_id: str, revision: int, refused: str | None) -> None:
    """Note the revision of a record that was sent or fetched, and why it was refused or
    declined, if it was, under the company's lock as every mark writer; the caller commits."""
    await lock_company(session, company_id)
    now = datetime.now(timezone.utc)
    await session.execute(pg_insert(CompanyPeerDelivery).values(
        id=uuid.uuid4(), company_id=company_id, grant_id=grant_id, entity=entity,
        entity_id=entity_id, revision=revision, refused=refused, at=now,
    ).on_conflict_do_update(constraint="uq_company_peer_delivery_record",
                            set_={"revision": revision, "refused": refused, "at": now}))


async def sent_marks(company_id: uuid.UUID, grant_id: uuid.UUID, entity: str,
                     entity_ids: list[str]) -> tuple[dict[str, tuple[int, str | None]], str | None]:
    """What became of each record's last delivery to the firm, (revision, refusal), and
    the lock date this key's firm last sent."""
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        marks = await delivery_marks(session, company_id, grant_id, entity, entity_ids)
        company = await session.get(Company, company_id)
        held = _firm_locks(company.settings or {} if company is not None else {}).get(str(grant_id), {})
    lock = held.get("date") if isinstance(held.get("date"), str) else None
    return {eid: (int(m.revision), m.refused) for eid, m in marks.items()}, lock


def refused_by_lock(refused: str | None, firm_lock: str | None) -> bool:
    """Whether a refusal was the firm's lock date, unchanged since: the same revision would
    be refused again, so it is not sent until it changes or the date does. The firm names
    the date as its reader reads it (date_text) in whichever language it runs in, or as an
    ISO day when it runs an older Celerp."""
    if not (refused and firm_lock):
        return False
    day = _day(firm_lock)
    return firm_lock in refused or (day is not None and any(
        date_text(day, lang) in refused for lang in available_langs()))


async def note_delivery(company_id: uuid.UUID, grant_id: uuid.UUID, entity: str, entity_id: str,
                        revision: int, refused: str | None, record: str) -> None:
    """Note a record the firm took, or refused; a refusal is told to the client once."""
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        await mark(session, company_id=company_id, grant_id=grant_id, entity=entity,
                   entity_id=entity_id, revision=revision, refused=refused)
        if refused is not None:
            await _notify(session, company_id, "notice.peer_record_refused",
                          record=record, reason=refused)
        await session.commit()


# ---- the firm's side: what the client fetches -----------------------------------------

async def _caller_grant(session: AsyncSession, ctx):
    if ctx.peer is None:
        raise HTTPException(403, t(peer_access.UNAVAILABLE))
    return await peer_access.authenticate(session, ctx.peer.credential,
                                          source_company_id=ctx.peer.source_company_id,
                                          scope=ctx.peer.scope)


async def journal_feed(session: AsyncSession, ctx, after: str = "") -> dict:
    """The firm's own manual journal entries after ``after``, posted or voided, for the
    client its key belongs to; never one that came from that client or another company
    (``peer_origin``), and never the void of an entry Change fund replaced (``replaced_by``):
    a fund change stays in these books, as fund ids never cross a company. A line naming a
    contact the client does not hold is held back with the reason. Each entry carries
    the firm's accounts its lines name, with their parents, for the client to place."""
    grant = await _caller_grant(session, ctx)
    if not isinstance(after, str) or len(after) > 512:
        raise HTTPException(422, "Invalid journal cursor")
    mapped = select(CompanyPeerIdentity.target_entity_id).where(
        CompanyPeerIdentity.company_id == grant.company_id,
        CompanyPeerIdentity.source_company_id == grant.source_company_id,
        CompanyPeerIdentity.entity_type == "journal_entry")
    rows = (await session.execute(select(Projection.entity_id, Projection.version, Projection.state).where(
        Projection.company_id == grant.company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id > after,
        Projection.state["je_type"].as_string() == "manual",
        Projection.state["status"].as_string().in_(("posted", "void")),
        Projection.state["peer_source"].as_string().is_(None),
        Projection.state["peer_origin"].as_string().is_(None),
        Projection.state["replaced_by"].as_string().is_(None),
        Projection.entity_id.not_in(mapped),
    ).order_by(Projection.entity_id).limit(_PAGE))).all()
    contacts = dict((await session.execute(select(
        CompanyPeerIdentity.target_entity_id, CompanyPeerIdentity.source_entity_id).where(
        CompanyPeerIdentity.company_id == grant.company_id,
        CompanyPeerIdentity.source_company_id == grant.source_company_id,
        CompanyPeerIdentity.entity_type == "contact"))).all())
    items = []
    for entity_id, version, state in rows:
        state = state or {}
        held = None
        entries = []
        for line in transport_lines(state.get("entries")):
            if line.get("contact"):
                if line["contact"] not in contacts:
                    held = "A line names a contact your books do not hold."
                else:
                    line["contact"] = contacts[line["contact"]]
            entries.append(line)
        accounts = await peer_accounts.outgoing(session, grant.company_id, grant.source_company_id,
                                                [line.get("account") for line in entries])
        items.append({"id": entity_id, "revision": int(version), "memo": state.get("memo") or "",
                      "ts": str(state.get("ts") or "")[:10], "status": state.get("status"),
                      "entries": entries, "held": held, "accounts": accounts})
    peer_access.mark_used(grant)
    await session.commit()
    return {"firm": grant.firm, "items": items,
            "next": rows[-1][0] if len(rows) == _PAGE else None}


async def lock_feed(session: AsyncSession, ctx) -> dict:
    """The firm's lock date for the client its key belongs to, and until when that key
    works, which is as long as the date binds the client."""
    grant = await _caller_grant(session, ctx)
    company = await session.get(Company, grant.company_id)
    lock = (company.settings or {}).get("lock_date")
    expires = grant.expires_at if grant.expires_at.tzinfo else grant.expires_at.replace(tzinfo=timezone.utc)
    await session.commit()
    return {"lock_date": lock if isinstance(lock, str) else None, "firm": grant.firm,
            "expires_at": expires.isoformat()}


# ---- the firm's side: what the client sends ---------------------------------------------

class _Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=64)
    # A line's figures are judged where it is posted (numbers.LineFigure): a new line at the
    # journal boundary (_client_lines), a reversal against the posting it reverses here; a
    # revision of a journal already taken is read by its mapping, whatever an older release's
    # batch import let its amounts be (money.line_sides).
    debit: LineFigure
    credit: LineFigure
    contact: str | None = Field(default=None, max_length=512)
    fx_debit: LineFigure | None = None
    fx_credit: LineFigure | None = None
    fx_currency: str | None = Field(default=None, max_length=3)
    fx_rate: LineFigure | None = None


# The line keys a journal carries between the firm and the client, either way; the fund a
# line belongs to is each company's own.
LINE_FIELDS = tuple(_Line.model_fields)
# Sent on firm lines by releases before funds; carries no fund data, so it is dropped on arrival.
LEGACY_LINE_KEY = "account_roles"


def transport_lines(entries) -> list[dict]:
    """A journal's lines as they travel: the keys LINE_FIELDS names that have a value."""
    return [{k: line[k] for k in LINE_FIELDS if line.get(k) is not None}
            for line in entries or [] if isinstance(line, dict)]


class _Reverses(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: str | None = Field(default=None, min_length=1, max_length=512)
    journal: str | None = Field(default=None, min_length=1, max_length=512)


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    journal: str = Field(min_length=1, max_length=512)
    declined: str | None = Field(default=None, min_length=1, max_length=2000)


class _Journal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    memo: str = Field(default="", max_length=2000)
    ts: str = Field(min_length=10, max_length=32)
    status: str = Field(pattern="^(posted|void)$")
    entries: list[_Line] = Field(min_length=2, max_length=500)
    reverses: _Reverses | None = None
    accounts: dict | None = None  # peer_accounts.parse


class _Answered(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: _Answer


async def _firm_journal(session: AsyncSession, company_id: uuid.UUID, je_id: str) -> dict | None:
    """A journal as it stands, read at its live entry: the copy Change fund posted in its
    place, when it did (auto_je.current_entry)."""
    from celerp.services.auto_je import current_entry

    row = await session.get(Projection, (company_id, await current_entry(session, company_id, je_id)))
    return dict(row.state or {}) if row is not None and row.entity_type == "journal_entry" else None


async def _answer(session: AsyncSession, grant, answer: _Answer) -> str:
    """The client posted a journal of the firm's, or declined it and said why."""
    journal = await _firm_journal(session, grant.company_id, answer.journal)
    if journal is None or journal.get("peer_source"):
        raise HTTPException(409, "The journal answered is not in these books.")
    where = dict(company_id=grant.company_id, source_company_id=grant.source_company_id,
                 kind=peer_attention.DECLINED, entity_type="journal_entry",
                 source_entity_id=answer.journal)
    if answer.declined is None:
        await peer_attention.clear(session, **where)
    else:
        await peer_attention.record(session, **{k: v for k, v in where.items() if k != "kind"},
                                    kind=peer_attention.DECLINED,
                                    label=journal.get("memo") or answer.journal,
                                    reason=catalog_refusal("peer.attention_declined", client=grant.label, why=answer.declined))
    return "updated"


async def _client_lines(session: AsyncSession, grant, journal: _Journal) -> list[dict]:
    """The lines of a client's journal as the firm posts them: its contacts and accounts
    the firm's own, balanced."""
    from celerp.services.journal_accounts import require_destinations
    from celerp.services.peer_identity import peer_identity

    company_id, source = grant.company_id, grant.source_company_id
    entries = []
    debits = credits = Decimal(0)
    for line in journal.entries:
        stored = line.model_dump(exclude_none=True)
        if line.contact:
            mapped = await peer_identity(session, target_company=company_id, source_company=source,
                                         entity_type="contact", source_entity_id=line.contact)
            if mapped is None:
                raise HTTPException(409, "A line names a contact that has not been sent yet.")
            stored["contact"] = mapped
        debits = money_total((debits, to_decimal(line.debit)))
        credits = money_total((credits, to_decimal(line.credit)))
        entries.append(stored)
    if debits != credits or debits == 0:
        raise HTTPException(422, "The journal entry does not balance.")
    company = await session.get(Company, company_id)
    placed = await peer_accounts.place(
        session, company_id=company_id, source_company_id=source,
        accounts=peer_accounts.parse(journal.accounts), codes=[e["account"] for e in entries],
        sender=grant.label, receiver=company.name, record=f"the journal {journal.memo or 'entry'}",
        firm=True)
    for stored in entries:
        stored["account"] = placed[stored["account"]]
    await require_destinations(session, company_id, {e["account"] for e in entries}, foreign_amounts=True)
    return entries


async def _post_client_journal(session: AsyncSession, grant, claim, data: dict, *, source_entity_id: str,
                               source_revision: int, actor_id, fund_grant, keep_gifts: bool = False) -> None:
    """Post a client's journal at the firm under ``claim``: marked as the client's, by
    ``actor_id`` (none for the sync) with the fund keys ``fund_grant`` lets it carry; a reversal
    (``keep_gifts``) copies posted lines with the gift answers they posted with."""
    from celerp.services.peer_identity import commit_peer_revision

    company_id, key = grant.company_id, f"peer:je:{grant.source_company_id}:{claim.source_key}"
    source = "connector" if actor_id is None else "api"
    await emit_event(session, origin=CLIENT_ORIGIN, fund_grant=fund_grant, keep_gifts=keep_gifts, company_id=company_id,
                     entity_id=claim.target_id, entity_type="journal_entry",
                     event_type="acc.journal_entry.created", data=data, actor_id=actor_id,
                     location_id=None, source=source, idempotency_key=f"{key}:c", metadata_={})
    await emit_event(session, company_id=company_id, entity_id=claim.target_id,
                     entity_type="journal_entry", event_type="acc.journal_entry.posted",
                     data={"ts": data["ts"]}, actor_id=actor_id, location_id=None, source=source,
                     idempotency_key=f"{key}:p", metadata_={})
    await commit_peer_revision(session, grant=grant, claim=claim, entity_type="journal_entry",
                               source_entity_id=source_entity_id, source_revision=source_revision)


async def receive_journal(session: AsyncSession, *, grant, source_entity_id: str,
                          source_revision: int, data: dict) -> str:
    """One manual journal entry of the client's, posted once in the firm's copy as the
    client posted it, its contacts the firm's own; a later revision that voids it voids
    the firm's. In books that use funds it is refused with the funds fix, kept as a hold
    until a firm user chooses a fund for each line (post_held). A reversal of a journal of the firm's is listed in the firm view with Post
    again, and reversing that reversal (Undo) removes it from the list. Also takes the
    client's answer to a journal of the firm's (``{"answer": ...}``)."""
    from celerp.services.journal_accounts import FundChoiceNeeded
    from celerp.services.peer_identity import claim_peer_revision, commit_peer_revision, peer_identity

    try:
        if isinstance(data, dict) and "answer" in data:
            return await _answer(session, grant, _Answered.model_validate(data).answer)
        journal = _Journal.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid journal entry") from exc
    if _day(journal.ts) is None:
        raise HTTPException(422, "Invalid journal entry")
    company_id, source = grant.company_id, grant.source_company_id
    claim = await claim_peer_revision(
        session, grant=grant, entity_type="journal_entry",
        source_entity_id=source_entity_id, source_revision=source_revision,
        data=journal.model_dump(mode="json"))
    if claim.replay:
        return "skipped"
    if claim.mapping is not None:
        from celerp.services.auto_je import current_entry

        live = await current_entry(session, company_id, claim.target_id)
        state = await _firm_journal(session, company_id, live) or {}
        if journal.status == "void" and state.get("status") == "posted":
            await emit_event(
                session, company_id=company_id, entity_id=live,
                entity_type="journal_entry", event_type="acc.journal_entry.voided",
                data=je_void_data(f"Voided by {grant.label}", state), actor_id=None,
                location_id=None, source="connector",
                idempotency_key=f"peer:je:{source}:{claim.source_key}:void", metadata_={})
        await commit_peer_revision(session, grant=grant, claim=claim, entity_type="journal_entry",
                                   source_entity_id=source_entity_id, source_revision=source_revision)
        return "updated"
    if journal.status == "void":
        return "skipped"  # voided before it was ever sent: nothing to post

    reverses = origin = None
    if journal.reverses is not None:
        if journal.reverses.origin is not None:
            origin = await _firm_journal(session, company_id, journal.reverses.origin)
            if origin is None or origin.get("peer_source"):
                raise HTTPException(409, "The journal it reverses is not in these books.")
            reverses = journal.reverses.origin
        elif journal.reverses.journal is not None:
            reverses = await peer_identity(session, target_company=company_id, source_company=source,
                                           entity_type="journal_entry",
                                           source_entity_id=journal.reverses.journal)
            if reverses is None:
                raise HTTPException(409, "The journal it reverses has not been sent yet.")
    if reverses is not None:
        # A reversal takes the lines it reverses back off the accounts they posted to here,
        # whatever the client's accounts and roles are now.
        reversed_state = origin or await _firm_journal(session, company_id, reverses) or {}
        entries = copy_posted_lines(reverses, reversed_state.get("entries"), reverse=True)
        if sorted(leg for e in entries for leg in _amounts(e)) != sorted(
                leg for line in journal.entries for leg in _amounts(line.model_dump())):
            raise HTTPException(409, "The reversal does not match the journal it reverses.")
    else:
        entries = await _client_lines(session, grant, journal)
    created = {"memo": journal.memo, "ts": journal.ts, "entries": entries, "je_type": "manual",
               "status": "posted",
               "peer_source": {"journal": source_entity_id, "company": str(source)},
               **({"reverses": reverses} if reverses else {})}
    actor = fund_grant = None
    if reverses is None:  # a reversal posts with the funds of the lines it reverses (rule V)
        created, actor, fund_grant = await _standing(session, company_id, CLIENT_ORIGIN, source, created)
    try:
        await _post_client_journal(session, grant, claim, created, source_entity_id=source_entity_id,
                                   source_revision=source_revision, actor_id=actor, fund_grant=fund_grant,
                                   keep_gifts=reverses is not None)
    except FundChoiceNeeded as exc:
        # Held for a firm user's choice (post_held): the placed lines and the journal
        # as sent, which the posting claims again; the client sends it on each sync till then.
        exc.fix = {**exc.fix, "revision": source_revision, "ts": journal.ts, "memo": journal.memo or "",
                   "client": grant.label, "entries": [{**e, "origin": CLIENT_ORIGIN} for e in entries],
                   "journal": journal.model_dump(mode="json")}
        raise
    where = dict(company_id=company_id, source_company_id=source, kind=peer_attention.REVERSAL,
                 entity_type="journal_entry")
    if origin is not None:
        memo = origin.get("memo") or reverses
        await peer_attention.record(
            session, **where, source_entity_id=reverses, label=memo,
            reason=catalog_refusal("peer.attention_reversed", client=grant.label, memo=memo,
                                   date=str(origin.get("ts"))[:10], posted=journal.ts[:10]))
    elif reverses is not None:
        undone = await _firm_journal(session, company_id, reverses) or {}
        firm_own = undone.get("reverses")
        if firm_own and not ((await _firm_journal(session, company_id, firm_own)) or {}).get("peer_source"):
            await peer_attention.clear(session, **where, source_entity_id=firm_own)
    return "created"


# ---- the client's side ------------------------------------------------------------------

@dataclass
class Fetched:
    """What became of one journal of the firm's on the client: the run's outcome, the
    answer to send the firm (None when it already has it), the reason it was declined, and
    whether that reason is the lock date, which the client moves in Period lock."""
    status: str
    answer: dict | None = None
    declined: str | None = None
    locked: bool = False


def _lock_of(settings: dict) -> date | None:
    return _day(settings.get("lock_date"))


def _firm_locks(settings: dict) -> dict[str, dict]:
    """Each accountant's lock date by the key it came through (apply_firm_lock)."""
    held = settings.get("firm_locks")
    return held if isinstance(held, dict) else {}


def _instant(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def firm_lock(settings: dict, now: datetime | None = None) -> dict | None:
    """The accountant's lock date that binds these books, {"date", "firm"}: the latest of
    those sent through keys still in force, that is not expired, revoked or no longer
    opening journals. None when no accountant holds a period closed."""
    when = now or datetime.now(timezone.utc)
    binding = None
    for held in _firm_locks(settings).values():
        day, expires = _day(held.get("date")), _instant(held.get("expires_at"))
        if day is None or held.get("ended") or expires is None or expires <= when:
            continue
        if binding is None or day > _day(binding["date"]):
            binding = {"date": held["date"], "firm": held.get("firm")}
    return binding


def _firm_lock_of(settings: dict) -> date | None:
    binding = firm_lock(settings)
    return _day(binding["date"]) if binding else None


@dataclass
class _Placed:
    """A journal of the firm's as the client's books would post it, or why they cannot
    (a keyed refusal):
    ``fix`` says how to fix a hold on one of its accounts (peer_accounts.AccountHold);
    ``locked`` that the lock date holds it."""
    entries: list[dict]
    reason: dict | None = None
    fix: dict | None = None
    locked: bool = False


async def _place_firm_journal(session: AsyncSession, company: Company, firm: str,
                              firm_company: uuid.UUID, item: dict) -> _Placed:
    from celerp.services.journal_accounts import require_destinations

    entries = [{k: v for k, v in line.items() if k != LEGACY_LINE_KEY} for line in item.get("entries") or []]
    if item.get("held"):
        return _Placed(entries, keyed_reason(str(item["held"])))
    extra = next((key for line in entries for key in line if key not in LINE_FIELDS), None)
    if extra is not None:
        return _Placed(entries, catalog_refusal("posting.fund.key_not_taken", field=str(extra)))
    lock = _lock_of(company.settings or {})
    day = _day(item.get("ts"))
    if day is None:
        return _Placed(entries, catalog_refusal("peer.journal_date_unreadable"))
    if lock is not None and day <= lock:
        return _Placed(entries, catalog_refusal("peer.journal_books_locked", date=lock), locked=True)
    for line in entries:
        contact = line.get("contact")
        if contact and await session.get(Projection, (company.id, contact)) is None:
            return _Placed(entries, catalog_refusal("peer.journal_contact_not_held"))
    try:
        placed = await peer_accounts.place(
            session, company_id=company.id, source_company_id=firm_company,
            accounts=peer_accounts.parse(item.get("accounts")),
            codes=[line.get("account") for line in entries], sender=firm, receiver=None,
            record=f"the journal {item.get('memo') or 'entry'}", firm=False)
        for line in entries:
            line["account"] = placed[line.get("account")]
        await require_destinations(session, company.id, {line.get("account") for line in entries}, foreign_amounts=True)
    except HTTPException as exc:
        return _Placed(entries, keyed_reason(exc), getattr(exc, "fix", None))
    return _Placed(entries)


async def _post(session: AsyncSession, company_id: uuid.UUID, je_id: str, data: dict, *,
                actor_id, grant) -> None:
    """Post a journal of the firm's as ``je_id``: marked as the accountant's, by ``actor_id``
    (none for the sync) with the fund keys ``grant`` lets it carry."""
    source = "connector" if actor_id is None else "api"
    await emit_event(session, origin=ORIGIN, fund_grant=grant, company_id=company_id, entity_id=je_id,
                     entity_type="journal_entry", event_type="acc.journal_entry.created", data=data,
                     actor_id=actor_id, location_id=None, source=source, idempotency_key=f"{je_id}:c",
                     metadata_={})
    await emit_event(session, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
                     event_type="acc.journal_entry.posted", data={"ts": data["ts"]}, actor_id=actor_id,
                     location_id=None, source=source, idempotency_key=f"{je_id}:p", metadata_={})


def _answer_record(item: dict, declined: str | None) -> dict:
    return {"answer": {"journal": item["id"], "declined": declined and declined[:2000]}}


async def apply_firm_journal(company_id: uuid.UUID, grant_id: uuid.UUID, firm: str,
                             firm_company: uuid.UUID, item: dict) -> Fetched:
    """Post one journal of the firm's in the client's books once, with a notice naming its
    date, accounts, amounts and the firm; void it when the firm voids it; or decline it
    with the reason, told once. In books that use funds it is held until a local user
    chooses a fund for each line (post_held). The firm hears of a decline, and of
    a posting that follows one, through the answer the caller sends (answered)."""
    from celerp.db import get_session_ctx
    from celerp.services.auto_je import current_entry
    from celerp.services.journal_accounts import FundChoiceNeeded

    firm_je, revision = str(item.get("id") or ""), item.get("revision")
    if not firm_je or type(revision) is not int or revision < 1:
        raise ValueError("The accountant's journal could not be read")
    je_id = local_id(firm_company, firm_je)
    memo = str(item.get("memo") or "") or "Journal entry"
    hold = dict(company_id=company_id, source_company_id=firm_company, entity_type="journals",
                source_entity_id=firm_je)
    async with get_session_ctx() as session:
        held = (await delivery_marks(session, company_id, grant_id, INBOUND, [firm_je])).get(firm_je)
        existing = await session.get(Projection, (company_id, je_id))
        state = dict(existing.state or {}) if existing is not None else None
        if item.get("status") == "void":
            if state is not None:
                # The firm voids the entry standing for its journal: the copy Change fund
                # posted in its place, when it did.
                je_id = await current_entry(session, company_id, je_id)
                state = await _firm_journal(session, company_id, je_id)
            if state is not None and state.get("status") == "posted":
                # A reversal posted here before the firm's void arrived already cancels the
                # entry; it is voided with it, so the entry is cancelled once.
                reversed_here = await journal_reversals.standing_reversals(session, company_id, je_id)
                for rid, reversal in reversed_here:
                    await emit_event(
                        session, company_id=company_id, entity_id=rid, entity_type="journal_entry",
                        event_type="acc.journal_entry.voided",
                        data=je_void_data(f"Voided by {firm}", reversal), actor_id=None,
                        location_id=None, source="connector", idempotency_key=f"{rid}:void", metadata_={})
                await emit_event(
                    session, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
                    event_type="acc.journal_entry.voided",
                    data=je_void_data(f"Voided by {firm}", state), actor_id=None,
                    location_id=None, source="connector", idempotency_key=f"{je_id}:void", metadata_={})
                await _notify(session, company_id, "notice.peer_journal_voided_reversal" if reversed_here
                              else "notice.peer_journal_voided",
                              memo=memo, date=str(state.get("ts"))[:10], firm=firm)
                status = "updated"
            else:
                status = "skipped"
            await peer_attention.clear(session, **hold)
            await mark(session, company_id=company_id, grant_id=grant_id, entity=INBOUND,
                       entity_id=firm_je, revision=revision, refused=None)
            await session.commit()
            return Fetched(status)
        if state is not None:
            # Posted already; the firm still lists it as declined until it hears otherwise.
            answer = _answer_record(item, None) if held is not None and held.refused else None
            if held is None:
                await mark(session, company_id=company_id, grant_id=grant_id, entity=INBOUND,
                           entity_id=firm_je, revision=revision, refused=None)
                await session.commit()
            return Fetched("skipped", answer)
        company = await locked_company(session, company_id)
        placed = await _place_firm_journal(session, company, firm, firm_company, item)
        reason, fix, notice = placed.reason, placed.fix, "notice.peer_journal_declined"
        entries = placed.entries
        if reason is None:
            sent = [dict(line) for line in entries]
            data = {"memo": item.get("memo") or "", "ts": item["ts"], "entries": entries,
                    "je_type": "manual", "status": "posted",
                    "peer_origin": {"journal": firm_je, "firm": firm, "firm_company": str(firm_company),
                                    "revision": revision}}
            try:
                data, actor, fund_grant = await _standing(session, company_id, ORIGIN, firm_company, data)
                await _post(session, company_id, je_id, data, actor_id=actor, grant=fund_grant)
            except FundChoiceNeeded as exc:
                # The lines wait in the hold, as placed, for a local user's choice.
                reason, notice = catalog_refusal("peer.journal_waiting_for_funds"), "notice.peer_journal_needs_funds"
                fix = {**exc.fix, "revision": revision, "ts": item["ts"], "memo": item.get("memo") or "",
                       "firm": firm, "entries": [{**line, "origin": ORIGIN} for line in sent]}
        if reason is not None:
            # The firm and the notice are told the reason's English, as the delivery mark holds it.
            text = message_text(reason)
            # Read before the rollback, which expires every row the session holds.
            told = held is not None and held.refused == text
            await session.rollback()
            await _notify(session, company_id, notice, memo=memo,
                          date=str(item.get("ts"))[:10], firm=firm, reason=text,
                          action_url=LOCK_DATE if placed.locked else FROM_ACCOUNTANT)
            if fix is not None:
                await peer_attention.record(session, **hold, label=memo, reason=reason, fix=fix)
            else:
                await peer_attention.clear(session, **hold)
            await session.commit()
            return Fetched("skipped", None if told else _answer_record(item, text), text, placed.locked)
        await peer_attention.clear(session, **hold)
        lines = _lines_text(entries, await _names(session, company_id, entries), books_currency(company.settings or {}))
        await _notify(session, company_id, "notice.peer_journal_posted", memo=memo,
                      date=str(item["ts"])[:10], lines=lines, firm=firm)
        if held is None or not held.refused:
            await mark(session, company_id=company_id, grant_id=grant_id, entity=INBOUND,
                       entity_id=firm_je, revision=revision, refused=None)
        await session.commit()
        return Fetched("created", _answer_record(item, None) if held is not None and held.refused else None)


async def answered(company_id: uuid.UUID, grant_id: uuid.UUID, item: dict, declined: str | None) -> None:
    """The firm has the client's answer to its journal."""
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        await mark(session, company_id=company_id, grant_id=grant_id, entity=INBOUND,
                   entity_id=str(item["id"]), revision=item["revision"], refused=declined)
        await session.commit()


async def chosen_entries(session: AsyncSession, company_id: uuid.UUID, sent: list[dict], *, every: str | None,
                         lines: dict[str, str | None], source: str = "user"):
    """A journal's lines as they travel (each marked with its origin) with the fund choices
    of ``every`` (the entry's) and ``lines`` (line number -> choice; none is no choice), and
    the grant that lets the entry carry them."""
    from celerp.services.peer_lines import chosen_journal_lines

    sent = [line for line in sent if isinstance(line, dict)]
    keys, grant = await chosen_journal_lines(session, company_id, sent, every=every, lines=lines, source=source)
    return [{**line, **chose} for line, chose in zip(transport_lines(sent), keys)], grant


async def _standing(session: AsyncSession, company_id: uuid.UUID, origin: str, source_key, data: dict):
    """``data`` (a journal arriving from ``origin``) with the connection's active standing
    default as the choice of the entry and every line, the user who set it and the grant;
    as it came, None and None without one."""
    from celerp.services.peer_lines import connection_default

    standing = await connection_default(session, company_id, origin, str(source_key))
    if standing is None:
        return data, None, None
    entries, grant = await chosen_entries(session, company_id, [{**e, "origin": origin} for e in data["entries"]],
                                          every=standing.fund, lines={}, source=standing.source)
    return {**data, "entries": entries, **grant.header}, standing.set_by, grant


async def post_held(session: AsyncSession, company_id: uuid.UUID, item_id, *, revision: int,
                    every: str | None, lines: dict[str, str | None], request_key: str,
                    actor_id) -> dict:
    """Post a record held for funds with a local user's choices: on the client a journal of
    the firm's, on the firm a client's journal (its hold keeps the journal as sent, claimed
    again here under the live grant), and a connected company's document
    (peer_documents.post_held_document). ``every`` is the entry's choice, and so of each line
    ``lines`` (line number -> choice) does not choose for; a line choice of none is no
    choice. The posting boundary judges it as ``actor_id`` posting it (a line nothing covers,
    money moved between funds) and the hold stays while it refuses. ``request_key`` binds to
    the whole request: the same request again answers with the entry it posted, any other is
    refused (refuse_other_request). The caller holds the company lock and
    commits."""
    from sqlalchemy import or_

    from celerp.events.engine import keyed_event, refuse_other_request, request_fingerprint
    from celerp.services import peer_documents
    from celerp.services.peer_identity import claim_peer_revision

    request = {"item_id": str(item_id), "revision": revision, "every": every, "lines": lines}
    chosen_doc = await keyed_event(session, company_id, peer_documents.held_choice_key(request_key), request)
    if chosen_doc is not None:
        return {"id": chosen_doc.entity_id}
    posted = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        or_(Projection.state["peer_origin"]["request_key"].as_string() == request_key,
            Projection.state["peer_source"]["request_key"].as_string() == request_key)).limit(1))).first()
    if posted is not None:
        origin = posted.state.get("peer_origin") or posted.state.get("peer_source") or {}
        refuse_other_request(origin.get("request"), request)
        return {"id": posted.entity_id}
    bound = request_fingerprint(request)
    item = await peer_accounts.held_item(session, company_id, item_id)
    fix = item.fix
    if fix.get("kind") == peer_documents.DOC_FUNDS:
        return await peer_documents.post_held_document(
            session, company_id, item, revision=revision, every=every, lines=lines,
            request_key=request_key, request=bound, actor_id=actor_id)
    if fix.get("kind") != "funds":
        raise HTTPException(422, t("peer.err_item_not_fixed_here"))
    if revision != fix.get("revision"):
        raise HTTPException(409, catalog_refusal("posting.fund.hold_changed"))
    entries, grant = await chosen_entries(session, company_id, fix.get("entries") or [], every=every, lines=lines)
    data = {"memo": fix.get("memo") or "", "ts": fix["ts"], "entries": entries, "je_type": "manual",
            "status": "posted", **grant.header}
    if "journal" in fix:  # a client's journal at the firm
        peer = await peer_access.live_grant(session, company_id, item.source_company_id, "journals")
        claim = await claim_peer_revision(
            session, grant=peer, entity_type="journal_entry", source_entity_id=item.source_entity_id,
            source_revision=revision, data=fix["journal"])
        if claim.replay or claim.mapping is not None:
            raise HTTPException(409, catalog_refusal("posting.fund.hold_changed"))
        je_id = claim.target_id
        data["peer_source"] = {"journal": item.source_entity_id, "company": str(item.source_company_id),
                               "request_key": request_key, "request": bound}
        await _post_client_journal(session, peer, claim, data, source_entity_id=item.source_entity_id,
                                   source_revision=revision, actor_id=actor_id, fund_grant=grant)
    else:
        je_id = local_id(item.source_company_id, item.source_entity_id)
        data["peer_origin"] = {"journal": item.source_entity_id, "firm": fix.get("firm"),
                               "firm_company": str(item.source_company_id), "revision": revision,
                               "request_key": request_key, "request": bound}
        await _post(session, company_id, je_id, data, actor_id=actor_id, grant=grant)
    await peer_attention.clear(session, company_id=company_id, source_company_id=item.source_company_id,
                               entity_type=item.entity_type, source_entity_id=item.source_entity_id)
    return {"id": je_id}


async def apply_firm_lock(company_id: uuid.UUID, grant_id: uuid.UUID, body: dict | None) -> bool:
    """Keep the lock date the firm sent through this key beside the client's own, apart
    from any other key's, and move the client's forward to it once, with a notice: never
    back, and the same date from this key never again, so the client may move its own
    back. ``body`` None means the key no longer works or no longer opens journals: its
    date stops binding until the key answers again (firm_lock). A record the firm refused
    is sent once more when its date changes. Returns whether anything changed."""
    from celerp.db import get_session_ctx
    from celerp.services.lot_origin import place_after_lock_change

    lock = firm = None
    if body is not None:
        lock, firm = body.get("lock_date"), body.get("firm")
        if (lock is not None and _day(lock) is None or not isinstance(firm, str) or not firm.strip()
                or _instant(body.get("expires_at")) is None):
            raise ValueError("The accountant's lock date could not be read")
    async with get_session_ctx() as session:
        company = await locked_company(session, company_id)
        original = dict(company.settings or {})
        settings = dict(original)
        locks = dict(_firm_locks(settings))
        held = dict(locks.get(str(grant_id)) or {})
        before = _day(held.get("date"))
        if body is None:
            if held:
                locks[str(grant_id)] = {**held, "ended": True}
        else:
            held = {"firm": firm, "date": lock, "expires_at": body["expires_at"],
                    "applied": held.get("applied")}
            locks[str(grant_id)] = held
        settings["firm_locks"] = locks
        moved = False
        if lock is not None and held.get("applied") != lock:
            own = _lock_of(settings)
            if own is None or _day(lock) > own:
                company.settings = settings
                write_period_lock(company, lock, None)
                settings = dict(company.settings)
                moved = True
            held["applied"] = lock
        if not locks:
            settings.pop("firm_locks")
        company.settings = settings
        if body is not None and before != (_day(lock) if lock else None):
            await session.execute(delete(CompanyPeerDelivery).where(
                CompanyPeerDelivery.company_id == company_id,
                CompanyPeerDelivery.grant_id == grant_id,
                CompanyPeerDelivery.entity != INBOUND,
                CompanyPeerDelivery.refused.is_not(None)))
        if moved:
            await _notify(session, company_id, "notice.peer_lock_applied", firm=firm, date=lock,
                          action_url=LOCK_DATE)
            await place_after_lock_change(session, company_id)
        await session.commit()
        return settings != original


async def from_accountant(session: AsyncSession, company_id: uuid.UUID) -> list[dict]:
    """The journals the firm posted in these books, newest first, each with the date its
    reversal would post on (None when no open date is left, with the lock date that
    closes today) and its reversal, if any."""
    company = await session.get(Company, company_id)
    settings = company.settings or {}
    books = books_currency(settings)
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.state["peer_origin"].as_string().is_not(None)))).all()
    ids = [reversal_id(str(eid)) for eid, _ in rows]
    reversals = {str(eid): dict(state or {}) for eid, state in (await session.execute(
        select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id, Projection.entity_id.in_(ids)))).all()} if ids else {}
    undone = {str(eid) for eid, in (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == company_id,
        Projection.entity_id.in_([reversal_id(r) for r in reversals])))).all()} if reversals else set()
    names = await _names(session, company_id, [line for _, state in rows for line in (state or {}).get("entries") or []])
    items = []
    for eid, state in rows:
        state = dict(state or {})
        rid = reversal_id(str(eid))
        reversal = reversals.get(rid)
        live = reversal is not None and reversal.get("status") == "posted" and reversal_id(rid) not in undone
        day, lock = reverse_day(settings, state.get("ts"))
        items.append({
            "id": str(eid), "memo": state.get("memo") or "", "ts": str(state.get("ts") or "")[:10],
            "status": state.get("status"), "firm": (state.get("peer_origin") or {}).get("firm"),
            "entries": state.get("entries") or [],
            "lines": _lines_text(state.get("entries") or [], names, books),
            "total": money_text(money_total(l.get("debit") for l in state.get("entries") or []), books),
            "reverse_on": day, "locked_through": lock,
            "reversal": ({"id": rid, "ts": str(reversal.get("ts"))[:10],
                          "undo_on": reverse_day(settings, reversal.get("ts"))[0]} if live else None),
        })
    items.sort(key=lambda i: (i["ts"], i["id"]), reverse=True)
    return items


def reverse_day(settings: dict, original) -> tuple[str | None, str | None]:
    """The date a reversal of an entry dated ``original`` posts on: that date while it is
    open in both the company's books and its accountant's, else today while today is.
    Returns (date, None), or (None, the lock date that closes today)."""
    locks = [d for d in (_lock_of(settings), _firm_lock_of(settings)) if d is not None]
    latest = max(locks) if locks else None
    day = _day(original)
    if day is not None and (latest is None or day > latest):
        return day.isoformat(), None
    today = date.fromisoformat(business_date_of(None, settings.get("timezone")))
    if latest is None or today > latest:
        return today.isoformat(), None
    return None, latest.isoformat()


async def reverse(session: AsyncSession, company_id: uuid.UUID, actor_id, je_id: str) -> dict:
    """Reverse a journal the firm posted, or undo such a reversal by reversing it: one
    reversal each, posted on reverse_day, with a notice when it posts today instead of the
    entry's own date. The reversal reaches the firm on the next sync. Commits. Asked from an
    entry Change fund replaced, it reverses the copy standing in its place
    (auto_je.current_entry), so the entry is reversed once whichever row it is asked from."""
    from celerp.services.auto_je import current_entry

    je_id = await current_entry(session, company_id, je_id)
    row = await session.get(Projection, (company_id, je_id))
    state = dict(row.state or {}) if row is not None and row.entity_type == "journal_entry" else None
    if state is None:
        raise HTTPException(404, t("acct.err_je_not_found"))
    if not (state.get("peer_origin") or (state.get("reverses") and je_id == reversal_id(state["reverses"]))):
        raise HTTPException(422, t("acct.err_reverse_not_from_accountant"))
    rid = reversal_id(je_id)
    existing = await session.get(Projection, (company_id, rid))
    if existing is not None:
        return {"je_id": rid, "ts": str((existing.state or {}).get("ts"))[:10], "already": True}
    if state.get("status") != "posted":
        raise HTTPException(422, t("acct.err_reverse_not_posted"))
    company = await locked_company(session, company_id)
    day, lock = reverse_day(company.settings or {}, state.get("ts"))
    if day is None:
        raise HTTPException(422, period_locked_refusal(lock))
    memo = state.get("memo") or ""
    await emit_event(session, company_id=company_id, entity_id=rid, entity_type="journal_entry",
                     event_type="acc.journal_entry.created", keep_gifts=True, data={
                         "memo": f"Reversal of {memo}" if memo else "Reversal", "ts": day,
                         "entries": copy_posted_lines(je_id, state.get("entries"), reverse=True),
                         **copied_header(state), "je_type": "manual", "status": "posted", "reverses": je_id},
                     actor_id=actor_id, location_id=None, source="manual",
                     idempotency_key=f"{rid}:c", metadata_={})
    await emit_event(session, company_id=company_id, entity_id=rid, entity_type="journal_entry",
                     event_type="acc.journal_entry.posted", data={"ts": day}, actor_id=actor_id,
                     location_id=None, source="manual", idempotency_key=f"{rid}:p", metadata_={})
    original = str(state.get("ts"))[:10]
    if day != original:
        await _notify(session, company_id, "notice.peer_reversal_today", memo=memo or "Journal entry",
                      original=original, date=day)
    await session.commit()
    return {"je_id": rid, "ts": day, "already": False}


async def prefill(session: AsyncSession, company_id: uuid.UUID, je_id: str) -> dict:
    """A new journal prefilled from one of these books' entries, dated on the first open
    day from today, with the entry's own date as ``source_ts``; nothing is posted."""
    row = await session.get(Projection, (company_id, je_id))
    if row is None or row.entity_type != "journal_entry":
        raise HTTPException(404, t("acct.err_je_not_found"))
    state = dict(row.state or {})
    company = await session.get(Company, company_id)
    settings = company.settings or {}
    day = date.fromisoformat(business_date_of(None, settings.get("timezone")))
    lock = _lock_of(settings)
    if lock is not None and day <= lock:
        day = lock + timedelta(days=1)
    return {"memo": state.get("memo") or "", "ts": day.isoformat(),
            "source_ts": str(state.get("ts") or "")[:10],
            "entries": [_typed_line(leg) for line in state.get("entries") or []
                        for leg in line_sides(line)]}


def _typed_line(line: Mapping) -> dict:
    """A posted journal line as the journal form takes it: a line kept in another currency as
    that currency, its rate and its amounts in it (the form converts them as it posted them),
    any other as its amounts in the books' currency."""
    currency = (line.get("fx_currency") or "").upper()
    foreign = currency and (line.get("fx_debit") or line.get("fx_credit"))
    prefix = "fx_" if foreign else ""
    return {"account": line.get("account"), "debit": line.get(prefix + "debit") or 0,
            "credit": line.get(prefix + "credit") or 0, "contact": line.get("contact"),
            **({"currency": currency, "rate": line.get("fx_rate")} if foreign else {})}


async def synced_source(session: AsyncSession, company_id: uuid.UUID, entity_type: str,
                        entity_id: str) -> str | None:
    """The connected company a record came from, through sync or in the copy this company
    was opened from, while it still holds a live key to this company, by its key's label;
    None when the record is this company's own."""
    from celerp.models.company_peer import CompanyPeerGrant

    sources = select(CompanyPeerIdentity.source_company_id).where(
        CompanyPeerIdentity.company_id == company_id,
        CompanyPeerIdentity.entity_type == entity_type,
        CompanyPeerIdentity.target_entity_id == entity_id)
    return await session.scalar(select(CompanyPeerGrant.label).where(
        CompanyPeerGrant.company_id == company_id,
        CompanyPeerGrant.source_company_id.in_(sources),
        CompanyPeerGrant.revoked_at.is_(None),
        CompanyPeerGrant.expires_at > datetime.now(timezone.utc)).limit(1))
