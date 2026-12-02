# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Funds: the funds setting, fund maintenance and movements between funds.

A fund is an entity (``fund:<id>``) projected from fund.created, fund.updated,
fund.archived and fund.unarchived. Journal lines name it in ``fund_id``; lines without
one are the unrestricted group. What a posting may do with funds is judged at the
journal boundary (journal_accounts.check_fund_rules). Every change here that reads fund
balances holds the fund ledger exclusively (lock_fund_ledger), so no posting commits
between the check and the change. Money moves between funds only through
post_fund_movement, the one caller of the movement grant.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import ADDED_WHEN_TURNED_ON, AccountRole, catalog_refusal, chart_from_elsewhere
from celerp.db import get_session
from celerp.events.engine import (
    emit_event, find_event_by_idempotency, keyed_event, refuse_other_request, request_fingerprint,
)
from celerp.models.company import Company
from celerp.models.projections import Projection
from celerp.services.account_roles import role_map, set_role
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.company_lock import lock_fund_ledger, locked_company
from celerp.services.company_settings import record_change
from celerp.schemas.numbers import PositiveFloat
from celerp.services.je_keys import je_idempotency_key
from celerp.services.journal_accounts import (
    FUND_MOVEMENT_TYPES, FUNDS_ENABLED, RestrictedFundMovement, fund_account_balances, fund_movement_grant,
    fund_name, funds_by_id, funds_enabled, line_change, lock_accounts, released_by_line,
)
from celerp.services.journal_reversals import standing_reversal_ids
from celerp.services.ledger_rows import journal_rows
from celerp.services.money import money_text, money_total, money_value, round_money, to_decimal, to_float, to_stored_float
from celerp.services.peer_lines import (
    CONNECTION_DEFAULTS, UNRESTRICTED, ChangeFundIn, change_posted_fund, checked, copy_posted_lines, default_active,
    default_key, outside_waiting, records_carrying,
)
from celerp.services.permissions import read_authority, require_permission
from celerp.services.visible_text import visible_text
from celerp_accounting.models import Account

router = APIRouter(dependencies=[Depends(get_current_user)])

class FundsSettingIn(BaseModel):
    enabled: bool


class FundIn(BaseModel):
    request_key: str
    name: str
    restricted: bool = False
    purpose: str | None = None
    opening_date: str | None = None


class FundPatch(BaseModel):
    """A field left out keeps its value; an empty purpose or opening date clears it."""
    name: str | None = None
    restricted: bool | None = None
    purpose: str | None = None
    opening_date: str | None = None


def _view(fund_id: str, state: dict) -> dict:
    return {"id": fund_id, "name": state["name"], "restricted": bool(state.get("restricted")),
            "purpose": state.get("purpose"), "opening_date": state.get("opening_date"),
            "archived": bool(state.get("archived"))}


async def fund_balances(session: AsyncSession, company_id) -> dict[str, dict[str, Decimal]]:
    """Each fund's non-zero posted balance (debit less credit) by account."""
    return {fund: held for fund, held in (await fund_account_balances(session, company_id)).items() if fund}


async def _refuse_held(session: AsyncSession, company_id, fund_ids=None) -> None:
    """Refuse while any of ``fund_ids`` (every fund when None) holds a balance, naming
    each fund and the accounts it holds them on."""
    held = await fund_balances(session, company_id)
    held = {f: accounts for f, accounts in held.items() if fund_ids is None or f in fund_ids}
    if held:
        funds = await funds_by_id(session, company_id, held)
        named = "; ".join(f"{funds.get(f, {}).get('name', f)}: {', '.join(sorted(accounts))}"
                          for f, accounts in sorted(held.items(), key=lambda kv: funds.get(kv[0], {}).get("name", kv[0])))
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.balance_held", funds=named))


async def _has_postings(session: AsyncSession, company_id, fund_id: str) -> bool:
    rows = await session.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry"))
    return any(isinstance(line, dict) and line.get("fund_id") == fund_id
               for (state,) in rows for line in (state or {}).get("entries") or ())


def _name(raw: str | None) -> str:
    name = visible_text(raw)
    if not name:
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.name_required"))
    return name


async def _refuse_taken(session: AsyncSession, company_id, name: str, *, other_than: str | None = None) -> None:
    for fund_id, state in (await funds_by_id(session, company_id)).items():
        if fund_id != other_than and str(state.get("name", "")).casefold() == name.casefold():
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.name_taken", name=name))


def _purpose(restricted: bool, raw: str | None) -> str | None:
    purpose = visible_text(raw) or None
    if restricted and purpose is None:
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.purpose_required"))
    return purpose


def _opening_date(raw: str | None) -> str | None:
    """The day the fund opened as YYYY-MM-DD, or None when left empty."""
    from celerp_accounting.routes import _require_iso_date  # routes imports this module

    day = (raw or "").strip() or None
    try:
        _require_iso_date(day, "")
    except HTTPException:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_date_invalid", field=catalog_refusal("funds.opening_date"))) from None
    return day


async def _emit(session: AsyncSession, company_id, fund_id: str, event_type: str, data: dict, user, key: str,
                metadata: dict | None = None):
    return await emit_event(session, company_id=company_id, entity_id=fund_id, entity_type="fund",
                            event_type=event_type, data=data, actor_id=user.id, location_id=None,
                            source="api", idempotency_key=key, metadata_=metadata or {})


async def _fund(session: AsyncSession, company_id, fund_id: str) -> dict:
    state = (await funds_by_id(session, company_id, {fund_id})).get(fund_id)
    if state is None:
        raise HTTPException(status_code=404, detail=catalog_refusal("fund.not_found"))
    return state


async def _map_restricted_net_assets(session: AsyncSession, company_id, settings: dict, user) -> None:
    """Point the restricted net assets role at an account the first time funds go on, only
    at the account Celerp adds for it now (ADDED_WHEN_TURNED_ON). An account the chart
    already holds at that number is the company's own, and a chart from elsewhere predates
    the role, so neither is guessed from a number: turning funds on is refused until the
    role has its account in Posting accounts."""
    role = AccountRole.RESTRICTED_NET_ASSETS
    if role_map(settings).get(role.value):
        return
    code, name, parent = ADDED_WHEN_TURNED_ON[role]
    if chart_from_elsewhere(settings) or code in (await lock_accounts(session, company_id, {code}) or {}):
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.turn_on_role_unmapped", role=role.value))
    from celerp_accounting.import_service import add_posting_account
    await add_posting_account(session, company_id, code=code, name=name, account_type="equity", parent_code=parent)
    await set_role(session, company_id, role.value, code, user.id)


@router.get("/funds", openapi_extra={"x-celerp-agent": True}, summary="List every fund, archived ones included, with whether it is restricted and its balance.")
async def list_funds(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("view_financial_reports"),
) -> dict:
    """List every fund, archived ones included, by name: whether it is restricted, its
    purpose and its opening date. Use it to find the fund to put a record on or to move
    money from."""
    funds = await funds_by_id(session, company_id)
    return {"items": sorted((_view(f, s) for f, s in funds.items()), key=lambda v: v["name"].casefold())}


@router.get("/funds/waiting", openapi_extra={"x-celerp-agent": True}, summary="List the records brought in from outside that wait for a fund to be chosen.")
async def list_waiting_for_funds(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    """List the records from outside (a connection, a file import, your accountant) that
    wait for a fund choice before they post, with how many there are. Choose a fund on each,
    or set a default fund on the connection so its records stop waiting."""
    return await outside_waiting(session, company_id)


@router.put("/funds/setting", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Turn fund accounting on or off for the company.")
async def set_funds_setting(
    payload: FundsSettingIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Turn funds on or off for the company. They can't be turned on while an unposted
    record from outside carries fund details, and can't be turned off until every fund is
    back to zero and no unposted record has a fund chosen."""
    await lock_fund_ledger(session, company_id, shared=False)
    company = await locked_company(session, company_id)
    if funds_enabled(company.settings or {}) != payload.enabled:
        if payload.enabled:
            # Every fund key an unposted record carries at turn-on came from outside: funds
            # off keeps them as sent, and turning off waits for local choices to clear.
            if carried := await records_carrying(session, company_id, ("fund_choice", "fund_id")):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "fund.turn_on_outside_keys", count=len(carried), records=", ".join(carried)))
            await _map_restricted_net_assets(session, company_id, company.settings or {}, user)
            company = await locked_company(session, company_id)
        else:
            await _refuse_held(session, company_id)
            if chosen := await records_carrying(session, company_id, ("fund_choice", "fund_id")):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "fund.turn_off_choices_held", records=", ".join(chosen)))
        settings = {**(company.settings or {}), FUNDS_ENABLED: payload.enabled}
        record_change(settings, FUNDS_ENABLED, user.id)
        company.settings = settings
        await session.commit()
    return {"enabled": payload.enabled}


class ConnectionDefaultIn(BaseModel):
    origin: str
    source_key: str
    value: str | None
    expected_version: int
    request_key: str


# The accounting apps whose documents arrive with origin accounting_system.
_ACCOUNTING_SYSTEMS = {"quickbooks": "QuickBooks", "xero": "Xero"}


async def _connections(session: AsyncSession, company_id) -> dict[tuple[str, str], str]:
    """Every connection records from outside arrive through here, each with its label: a
    connected company sending documents and a client sending journals (a live key this
    company issued), the accountant whose journals reached these books (the client keeps no
    key of its own for it) and QuickBooks or Xero."""
    from celerp.models.company_peer import CompanyPeerAttention, CompanyPeerGrant
    from celerp.models.connector_config import ConnectorConfig

    found: dict[tuple[str, str], str] = {}
    now = datetime.now(timezone.utc)
    for grant in (await session.scalars(select(CompanyPeerGrant).where(
            CompanyPeerGrant.company_id == company_id, CompanyPeerGrant.revoked_at.is_(None),
            CompanyPeerGrant.expires_at > now))).all():
        for origin, scope in (("connected_company", "documents"), ("client", "journals")):
            if scope in (grant.scopes or []):
                found.setdefault((origin, str(grant.source_company_id)), grant.label)
    for firm, name in (await session.execute(select(
            Projection.state["peer_origin"]["firm_company"].as_string(),
            Projection.state["peer_origin"]["firm"].as_string()).where(
            Projection.company_id == company_id, Projection.entity_type == "journal_entry",
            Projection.state["peer_origin"].as_string().is_not(None)).distinct())).all():
        found.setdefault(("accountant", firm), name or firm)
    for firm, fix in (await session.execute(select(CompanyPeerAttention.source_company_id, CompanyPeerAttention.fix).where(
            CompanyPeerAttention.company_id == company_id, CompanyPeerAttention.entity_type == "journals"))).all():
        found.setdefault(("accountant", str(firm)), (fix or {}).get("firm") or str(firm))
    for platform in (await session.scalars(select(ConnectorConfig.connector).where(
            ConnectorConfig.company_id == str(company_id),
            ConnectorConfig.connector.in_(list(_ACCOUNTING_SYSTEMS))))).all():
        found[("accounting_system", platform)] = _ACCOUNTING_SYSTEMS[platform]
    return found


async def _default_items(session: AsyncSession, company_id, settings: dict) -> list[dict]:
    stored = settings.get(CONNECTION_DEFAULTS) or {}
    funds = await funds_by_id(session, company_id)
    items = []
    for (origin, source_key), label in sorted((await _connections(session, company_id)).items()):
        entry = stored.get(default_key(origin, source_key)) or {}
        active = False
        if entry.get("fund_choice"):
            role, current = await read_authority(session, company_id, uuid.UUID(entry["set_by"]))
            active = default_active(entry, current, role, funds)
        items.append({"origin": origin, "source_key": source_key, "label": label,
                      "fund_choice": entry.get("fund_choice"), "set_by": entry.get("set_by"),
                      "set_at": entry.get("set_at"), "version": entry.get("version", 0), "active": active})
    return items


@router.get("/funds/connection-defaults", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": "a connection setting: the fund each connection posts to, with no balance", "x-celerp-agent-result-permissions": ["manage_accounting"]}, summary="List the default fund of each connection that brings in records.")
async def list_connection_defaults(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """List the default fund of each connection that brings in records. Records from a
    connection with an active default take that fund when they arrive and post without
    waiting. A default is inactive while none is set or the person who set it can no longer
    choose funds."""
    company = await session.get(Company, company_id)
    return {"items": await _default_items(session, company_id, dict(company.settings or {}))}


@router.put("/funds/connection-defaults", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-key": "request_key"}, summary="Set, change or clear the default fund of one connection.")
async def set_connection_default(
    payload: ConnectionDefaultIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set, change or clear the default fund of one connection. New records from it take
    that fund when they arrive; records already in are not changed. A save made from an
    out-of-date copy is refused, and sending the same save again answers with what it
    saved."""
    await lock_fund_ledger(session, company_id, shared=False)
    company = await locked_company(session, company_id)
    settings = dict(company.settings or {})
    key = default_key(payload.origin, payload.source_key)
    stored = dict(settings.get(CONNECTION_DEFAULTS) or {})
    entry = stored.get(key) or {}
    request = payload.model_dump(mode="json")
    if entry.get("request_key") == payload.request_key:
        refuse_other_request(entry.get("request"), request)
    else:
        if not funds_enabled(settings):
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.not_enabled"))
        if (payload.origin, payload.source_key) not in await _connections(session, company_id):
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.connection_unknown"))
        if payload.expected_version != entry.get("version", 0):
            raise HTTPException(status_code=409, detail={**catalog_refusal("fund.default_stale"),
                                                         "code": "stale_version"})
        if payload.value is not None:
            checked(await funds_by_id(session, company_id), payload.value, "posting.fund.document_choice_missing")
        entry = {"fund_choice": payload.value, "set_by": str(user.id),
                 "set_at": datetime.now(timezone.utc).isoformat(), "version": entry.get("version", 0) + 1,
                 "request_key": payload.request_key, "request": request_fingerprint(request)}
        company.settings = {**settings, CONNECTION_DEFAULTS: {**stored, key: entry}}
        await session.commit()
    return {k: entry.get(k) for k in ("fund_choice", "set_by", "set_at", "version")}


@router.post("/funds", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key"}, summary="Add a new fund, such as a restricted grant or an unrestricted general fund.")
async def create_fund(
    payload: FundIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Add a fund. Mark it restricted, with a purpose, when a donor limited what the money
    may be spent on; leave it unrestricted for money you set aside yourself. Sending the same
    request again answers with the fund it added instead of adding a second one."""
    await lock_fund_ledger(session, company_id, shared=False)
    fund_id = f"fund:{uuid.uuid5(uuid.NAMESPACE_URL, f'{company_id}:{payload.request_key}')}"
    request = payload.model_dump(mode="json")
    if await keyed_event(session, company_id, f"fund:{fund_id}:created", request) is not None:
        return _view(fund_id, (await funds_by_id(session, company_id, {fund_id}))[fund_id])
    company = await locked_company(session, company_id)
    if not funds_enabled(company.settings or {}):
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.not_enabled"))
    name = _name(payload.name)
    await _refuse_taken(session, company_id, name)
    data = {"name": name, "restricted": payload.restricted, "purpose": _purpose(payload.restricted, payload.purpose),
            "opening_date": _opening_date(payload.opening_date)}
    await _emit(session, company_id, fund_id, "fund.created", data, user, f"fund:{fund_id}:created",
                {"request": request_fingerprint(request)})
    await session.commit()
    return _view(fund_id, {**data, "archived": False})


@router.patch("/funds/{fund_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Rename a fund or change its opening date.")
async def update_fund(
    fund_id: str,
    payload: FundPatch,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Rename a fund or change its opening date. Whether it is restricted, and its purpose,
    can change only until something is posted to it; after that, add a new fund and move the
    money to it."""
    await lock_fund_ledger(session, company_id, shared=False)
    state = await _fund(session, company_id, fund_id)
    restricted = state.get("restricted") if payload.restricted is None else payload.restricted
    purpose = _purpose(bool(restricted), state.get("purpose") if payload.purpose is None else payload.purpose)
    changes: dict = {}
    if payload.name is not None and (name := _name(payload.name)) != state["name"]:
        await _refuse_taken(session, company_id, name, other_than=fund_id)
        changes["name"] = name
    if (restricted, purpose) != (state.get("restricted"), state.get("purpose")):
        if await _has_postings(session, company_id, fund_id):
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.restriction_locked", fund=state["name"]))
        changes.update(restricted=restricted, purpose=purpose)
    if payload.opening_date is not None and (day := _opening_date(payload.opening_date)) != state.get("opening_date"):
        changes["opening_date"] = day
    if changes:
        await _emit(session, company_id, fund_id, "fund.updated", changes, user, f"fund:{fund_id}:{uuid.uuid4()}")
        await session.commit()
        state = {**state, **changes}
    return _view(fund_id, state)


async def _set_archived(session: AsyncSession, company_id, fund_id: str, archived: bool, user) -> dict:
    await lock_fund_ledger(session, company_id, shared=False)
    state = await _fund(session, company_id, fund_id)
    if bool(state.get("archived")) != archived:
        if archived:
            await _refuse_held(session, company_id, {fund_id})
        await _emit(session, company_id, fund_id, "fund.archived" if archived else "fund.unarchived", {}, user,
                    f"fund:{fund_id}:{uuid.uuid4()}")
        await session.commit()
    return _view(fund_id, {**state, "archived": archived})


@router.post("/funds/{fund_id}/archive", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Archive a fund that holds nothing so nothing new can be posted to it.")
async def archive_fund(
    fund_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Archive a fund that holds nothing, so nothing new can be posted to it. Unarchive
    brings it back."""
    return await _set_archived(session, company_id, fund_id, True, user)


@router.post("/funds/{fund_id}/unarchive", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Bring an archived fund back so records can be posted to it again.")
async def unarchive_fund(
    fund_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Bring an archived fund back so records can be posted to it again."""
    return await _set_archived(session, company_id, fund_id, False, user)


class _Movement(BaseModel):
    request_key: str
    date: date
    reason: str = Field(min_length=1)


class TransferIn(_Movement):
    from_fund: str | None
    to_fund: str | None
    amount: PositiveFloat
    account: str | None = None


class BackingIn(BaseModel):
    je_id: str
    line_index: int
    amount: PositiveFloat


class ReleaseIn(_Movement):
    fund: str
    to_fund: str | None
    backing: list[BackingIn]
    account: str | None = None


class ReallocateIn(TransferIn):
    donor_authorization: str


class AssignmentIn(BaseModel):
    account: str
    fund: str | None
    amount: PositiveFloat


class OpeningIn(_Movement):
    assignments: list[AssignmentIn] = Field(min_length=1)


class ReverseIn(BaseModel):
    date: date
    reason: str = Field(min_length=1)


def _distinct(giver: str | None, receiver: str | None) -> None:
    if giver == receiver:
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.movement_same_fund"))


async def _leg_lines(session: AsyncSession, company_id, settings: dict, legs) -> list[dict]:
    """The journal lines of moving each leg's ``amount`` of ``account`` from the fund
    ``giver`` to ``receiver`` (None: the unrestricted group): the account changes hands
    and each fund's net assets (restricted net assets for a restricted fund, retained
    earnings otherwise) take the other side."""
    roles = role_map(settings)
    currency = str(settings.get("currency") or "USD")
    funds = await funds_by_id(session, company_id)
    accounts = await lock_accounts(session, company_id, {account for _, _, account, _ in legs}) or {}

    def line(fund_id, account, amount):
        return {"account": account, "debit": to_stored_float(max(amount, Decimal(0))),
                "credit": to_stored_float(max(-amount, Decimal(0))), **({"fund_id": fund_id} if fund_id else {})}

    def net_assets(fund_id):
        restricted = (funds.get(fund_id or "") or {}).get("restricted")
        return roles.get(AccountRole.RESTRICTED_NET_ASSETS if restricted else AccountRole.RETAINED_EARNINGS)

    lines = []
    for giver, receiver, account, amount in legs:
        amount = money_value(amount, currency)
        if (accounts.get(account) or {}).get("account_type") in ("liability", "equity"):
            amount = -amount
        lines += [line(giver, net_assets(giver), amount), line(giver, account, -amount),
                  line(receiver, account, amount), line(receiver, net_assets(receiver), -amount)]
    return lines


async def post_fund_movement(session: AsyncSession, company_id, *, ts: date, reason: str, actor,
                             request_key: str | None = None, request: dict | None = None,
                             je_id: str | None = None, kind: str | None = None,
                             legs=(), entries: list[dict] | None = None, reverses: str | None = None,
                             details: dict | None = None) -> dict:
    """Post one movement between funds: ``kind`` built from ``legs`` (giver, receiver,
    account, amount) or from the prebuilt ``entries``, or the reversal of the movement
    ``reverses`` (of type ``kind`` when given, else any fund movement type). It holds the
    fund ledger exclusively and opens the movement grant for this entry and ``actor``
    only; the journal boundary judges the rest (journal_accounts.check_fund_rules). The
    entry is ``je_id``, else minted from ``request_key``, which binds to the caller's whole
    ``request``: the same request again answers with the entry it posted, any other is refused
    (refuse_other_request). The caller commits, so the movement can share its transaction."""
    await lock_fund_ledger(session, company_id, shared=False)
    request = {"kind": kind, "reverses": reverses, **(request or {})}
    je_id = je_id or f"je:fund:{uuid.uuid5(uuid.NAMESPACE_URL, f'{company_id}:{request_key}')}"
    if (posted := await session.get(Projection, (company_id, je_id))) is not None:
        if request_key is not None:
            created = await find_event_by_idempotency(
                session, company_id, je_idempotency_key(je_id, (posted.state or {}).get("je_type"), "c"))
            refuse_other_request(((created.metadata_ if created else None) or {}).get("request"), request)
        return {"je_id": je_id}
    company = await locked_company(session, company_id)
    if reverses is not None:
        original = await session.get(Projection, (company_id, reverses))
        state = original.state if original is not None and original.entity_type == "journal_entry" else {}
        original_kind = state.get("je_type") or kind  # a close posted before closes carried a type
        if original_kind not in ({kind} if kind else FUND_MOVEMENT_TYPES) or state.get("status") != "posted":
            raise HTTPException(status_code=404, detail=catalog_refusal("fund.movement_not_found"))
        kind = original_kind
        entries = copy_posted_lines(reverses, state.get("entries"), reverse=True)
    elif entries is None:
        entries = await _leg_lines(session, company_id, company.settings or {}, legs)
    data = {"memo": reason, "ts": ts.isoformat(), "entries": entries, "je_type": kind, "status": "posted",
            "reason": reason, **({"reverses": reverses} if reverses else {}), **(details or {})}
    async with fund_movement_grant(company_id, je_id, actor):
        await emit_event(session, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
                         event_type="acc.journal_entry.created", data=data, actor_id=actor, location_id=None,
                         source="api", idempotency_key=je_idempotency_key(je_id, kind, "c"),
                         metadata_={"request": request_fingerprint(request)} if request_key is not None else {},
                         keep_gifts=reverses is not None)
    return {"je_id": je_id}


async def _posted(session: AsyncSession, movement) -> dict:
    """Commit a fund route's movement and answer with it."""
    posted = await movement
    await session.commit()
    return posted


async def _account(session: AsyncSession, company_id, chosen: str | None) -> str | None:
    """The account a movement moves: the one chosen, else the default deposit account."""
    if chosen:
        return chosen
    company = await locked_company(session, company_id)
    return role_map(company.settings or {}).get(AccountRole.DEFAULT_DEPOSIT)


@router.post("/funds/transfer", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": "*"}, summary="Move money between two unrestricted funds, or between a fund and money on no fund.")
async def transfer_between_funds(
    payload: TransferIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Move money between two unrestricted funds, or between a fund and money on no fund,
    for example to set money aside for a project. For restricted money use a release from
    restriction or a reallocation instead."""
    _distinct(payload.from_fund, payload.to_fund)
    account = await _account(session, company_id, payload.account)
    return await _posted(session, post_fund_movement(
        session, company_id, request_key=payload.request_key, request=payload.model_dump(mode="json"),
        ts=payload.date, reason=payload.reason, actor=user.id,
        kind="fund_transfer", legs=[(payload.from_fund, payload.to_fund, account, payload.amount)]))


@router.get("/funds/release-spending", openapi_extra={"x-celerp-agent": True}, summary="List the spending a release from restriction can pay for, newest first.")
async def list_release_spending(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """List the spending a release from restriction can pay for, newest first: each posted
    expense line on no fund that has not been reversed, with how much of it is still left to
    release. Post the purpose spending with no fund first; it then appears here."""
    from celerp_accounting.routes import _base_currency  # routes imports this module
    base = await _base_currency(session, company_id)
    rows = await journal_rows(session, company_id)
    nodes = {entity_id: state for entity_id, state, _ in rows}
    reversed_ = {state["reverses"] for state in nodes.values() if state.get("reverses")}
    expense = set(await session.scalars(select(Account.code).where(
        Account.company_id == company_id, Account.account_type == "expense")))
    taken = await released_by_line(session, company_id)
    items = []
    for entity_id, state, day in rows:
        if entity_id in reversed_ and standing_reversal_ids(nodes, entity_id):
            continue
        for index, line in enumerate(state.get("entries") or ()):
            if not isinstance(line, dict) or line.get("fund_id") or line.get("account") not in expense:
                continue
            left = line_change(line) - taken.get((entity_id, index), Decimal(0))
            if left > 0:
                items.append({"je_id": entity_id, "line_index": index, "date": day, "memo": state.get("memo"),
                              "account": line["account"], "description": line.get("description"),
                              "left": money_text(left, base)})
    items.sort(key=lambda i: (i["date"], i["je_id"], -i["line_index"]), reverse=True)
    return {"items": items}


@router.post("/funds/release", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": "*"}, summary="Release restricted money to an unrestricted fund once it was spent on its purpose.")
async def release_from_restriction(
    payload: ReleaseIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Release restricted money to an unrestricted fund once it has been spent on its
    purpose. The release names the spending it pays for and can't be more than what is left
    of it. To move restricted money to another fund with the same purpose, reallocate
    instead."""
    _distinct(payload.fund, payload.to_fund)
    if not payload.backing:
        funds = await funds_by_id(session, company_id, {payload.fund})
        raise RestrictedFundMovement("posting.fund.release_backing_missing", fund=fund_name(funds, payload.fund))
    account = await _account(session, company_id, payload.account)
    amount = money_total(b.amount for b in payload.backing)
    return await _posted(session, post_fund_movement(
        session, company_id, request_key=payload.request_key, request=payload.model_dump(mode="json"),
        ts=payload.date, reason=payload.reason, actor=user.id,
        kind="fund_release", legs=[(payload.fund, payload.to_fund, account, amount)],
        details={"backing": [b.model_dump() for b in payload.backing]}))


@router.post("/funds/reallocate", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": "*"}, summary="Move restricted money to another restricted fund with the same purpose.")
async def reallocate_restricted_funds(
    payload: ReallocateIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Move restricted money to another restricted fund with the same purpose, when the
    donor has agreed in writing; the movement records that agreement. Money spent on its
    purpose is released instead."""
    _distinct(payload.from_fund, payload.to_fund)
    account = await _account(session, company_id, payload.account)
    return await _posted(session, post_fund_movement(
        session, company_id, request_key=payload.request_key, request=payload.model_dump(mode="json"),
        ts=payload.date, reason=payload.reason, actor=user.id,
        kind="fund_reallocation", legs=[(payload.from_fund, payload.to_fund, account, payload.amount)],
        details={"donor_authorization": payload.donor_authorization}))


@router.post("/funds/opening", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": "*"}, summary="Give part of each account's opening balance to a fund when the company starts using funds.")
async def opening_balances_by_fund(
    payload: OpeningIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Give part of each account's balance to a fund when you start using funds, as at the
    opening date. Each line takes its amount from money on no fund. Later movements are
    transfers, releases or reallocations."""
    for assignment in payload.assignments:
        _distinct(None, assignment.fund)
    return await _posted(session, post_fund_movement(
        session, company_id, request_key=payload.request_key, request=payload.model_dump(mode="json"),
        ts=payload.date, reason=payload.reason, actor=user.id,
        kind="fund_opening", legs=[(None, a.fund, a.account, a.amount) for a in payload.assignments]))


@router.post("/funds/movements/{je_id}/reverse", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-result-permissions": "*"}, summary="Undo a movement between funds by posting its reversal.")
async def reverse_fund_movement(
    je_id: str,
    payload: ReverseIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo a movement between funds by posting its reversal; fund activity lists each
    movement. Sending the same reversal again answers with the one already posted; a second reversal
    with another date or reason is refused."""
    return await _posted(session, post_fund_movement(
        session, company_id, request_key=f"reverse:{je_id}", request=payload.model_dump(mode="json"), ts=payload.date,
        reason=payload.reason, actor=user.id, reverses=je_id))


@router.get("/journal/{entity_id}/funds", openapi_extra={"x-celerp-agent": True}, summary="Show a posted journal entry's lines with the fund of each.")
async def journal_funds(
    entity_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Show a posted journal entry's lines, numbered from 1, each with its account and the
    fund it posted on. Read it before changing the fund of an entry from outside."""
    row = await session.get(Projection, (company_id, entity_id))
    if row is None or row.entity_type != "journal_entry":
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_je_not_found"))
    state = dict(row.state or {})
    entries = [line for line in state.get("entries") or [] if isinstance(line, dict)]
    names = dict((await session.execute(select(Account.code, Account.name).where(
        Account.company_id == company_id, Account.code.in_({line.get("account") for line in entries})))).all())
    return {"je_id": entity_id, "version": row.version, "ts": str(state.get("ts") or "")[:10],
            "memo": state.get("memo") or "", "lines": [
                {"n": n, "account": line.get("account"), "name": names.get(line.get("account"), line.get("account")),
                 "debit": to_float(line.get("debit") or 0), "credit": to_float(line.get("credit") or 0),
                 "fund": line.get("fund_id") or UNRESTRICTED} for n, line in enumerate(entries, 1)]}


class JournalChangeFundIn(ChangeFundIn):
    """Change fund on a posted outside journal: ``all`` the fund of the entry and of every line
    ``lines`` (line number from 1 -> fund id or "unrestricted") does not name."""
    all: str | None = None


@router.post("/journal/{entity_id}/change-fund", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": ["reallocate_restricted_funds"]}, summary="Change the fund of a posted journal entry that came from outside, with a reason.")
async def change_journal_fund(
    entity_id: str,
    payload: JournalChangeFundIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Change the fund of a posted journal entry that came from outside, with a reason. The
    entry is voided and posted again on the new funds in one step."""
    result = await change_posted_fund(session, company_id, entity_id, payload, user.id, journal=True,
                                      **({"document": payload.all} if payload.all is not None else {}))
    await session.commit()
    return result
