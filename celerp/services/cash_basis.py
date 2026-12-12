# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Cash-basis tax: a code marked cash basis is due as the document is paid.

At issue its tax posts to the pending tax role of the document's side (auto_je._tax_by_target).
After every allocation that changes what the document still owes (a payment, a credit note
applied, a refund, a void of any of them), ``settle`` moves the pending tax to the side's tax
role so that what stays pending is the tax share of what is still outstanding. Each move is its
own entry of the document (``cashbasis:{n}``), sized from the ledger fund by fund (each fund's
pending tax against what its issue put there, so every fund clears on its own), so it never
drifts and a void needs no reversal of its own: the next settle puts it right. Voiding the document reverses
the moves with its other entries (a recognition family).

At the cut-off the country pack declares (``cash_basis_cutoff``: month, day and years after the
issue year), tax still pending on a document is due whatever was paid: ``preview`` lists those
documents and ``confirm`` posts each one's remainder (``cashcutoff:{n}``) on its cut-off date. Undo is
voiding that entry."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

from celerp.accounting_roles import AccountRole as R, catalog_refusal
from celerp.events.engine import find_event_by_idempotency, refuse_other_request, request_fingerprint
from celerp.models.projections import Projection
from celerp.services.account_roles import current_settings, line_roles, resolve_many
from celerp.services.business_time import company_today
from celerp.services.company_lock import locked_company
from celerp.services.doc_balance import amount_due, outstanding_balance
from celerp.services.je_keys import je_idempotency_key
from celerp.services.money import Booked, allocate_pro_rata, booked_shares, money_net, money_total, round_money, to_decimal, to_stored_float
from celerp.services.posting_dates import correction_day
from celerp.tax_regimes import cash_basis_cutoff, charged, doc_side, tax_entries

MOVE, CUTOFF = "cashbasis", "cashcutoff"
_ROLES = {"sales": (R.TAX_OUTPUT_PENDING, R.TAX_OUTPUT), "purchase": (R.TAX_INPUT_PENDING, R.TAX_INPUT)}
_SKIP = (None, "draft", "void")


def _roles(state: dict) -> tuple[R, R]:
    """The pending role and the tax role of a document's side."""
    return _ROLES[doc_side(state.get("doc_type"))]


# By fund (None: no fund), then by the account the tax is due on.
Cells = dict[str | None, dict[str, Decimal]]


async def _pending(session, company_id, doc_id: str, state: dict, currency: str) -> tuple[Cells, Cells, bool]:
    """From the document's posted entries, by fund and by the account its tax is due on: what its
    pending tax role holds now and what its issue put there (moves left out), each as a debit
    balance, and whether a cut-off entry posted. What the issue put there is shared over the
    accounts by the tax its codes charge on each (_accounts); every move names the accounts it
    took the tax to, so an account holds what the issue put there less what moves took to it."""
    from celerp.services.auto_je import _doc_auto_jes, _doc_je_prefix
    settings = await current_settings(session, company_id)
    pending = _roles(state)[0].value
    prefix = _doc_je_prefix(doc_id)
    issued: dict[str | None, Decimal] = {}
    moved: Cells = {}
    cut = False
    for row in await _doc_auto_jes(session, company_id, doc_id, posted=True):
        family = row.entity_id[len(prefix):].split(":")[0]
        cut = cut or family == CUTOFF
        for e in row.state.get("entries") or []:
            net = to_decimal(e.get("debit") or 0) - to_decimal(e.get("credit") or 0)
            fund = e.get("fund_id") or None
            if pending in line_roles(settings, e):
                if family not in (MOVE, CUTOFF):
                    issued[fund] = money_total((issued.get(fund, Decimal(0)), net))
            elif family in (MOVE, CUTOFF):
                cells = moved.setdefault(fund, {})
                cells[e["account"]] = money_total((cells.get(e["account"], Decimal(0)), net))
    weights = (await _accounts(session, company_id, state))[2]
    put = {fund: _spread(amount, weights, currency) for fund, amount in issued.items()}
    now = {fund: {account: money_net(put.get(fund, {}).get(account, 0), moved.get(fund, {}).get(account, 0))
                  for account in {*put.get(fund, {}), *moved.get(fund, {})}}
           for fund in {*put, *moved}}
    return now, put, cut


def _targets(state: dict) -> dict[str | None, Decimal]:
    """Where a document's cash-basis tax is due, by the account its code names (None: the
    side's tax role), weighted by the tax charged there."""
    from celerp.tax_regimes import doc_tax_lists
    out: dict[str | None, Decimal] = {}
    for tax in (t for taxes in doc_tax_lists(state) for t in tax_entries(taxes)):
        if charged(tax) and tax.get("cash_basis"):
            out[tax.get("account")] = money_total((out.get(tax.get("account"), Decimal(0)), to_decimal(tax.get("amount") or 0)))
    return out


async def _accounts(session, company_id, state: dict) -> tuple[str, str, dict[str, Decimal]]:
    """A document's pending tax account, its side's tax account, and the tax its cash-basis codes
    charge by the account it is due on (_targets; a code naming no account is due on the side's)."""
    pending, due = _roles(state)
    acc = await resolve_many(session, company_id, [pending, due])
    out: dict[str, Decimal] = {}
    for key, amount in _targets(state).items():
        out[_account_of(key, acc[due])] = money_total((out.get(_account_of(key, acc[due]), Decimal(0)), amount))
    return acc[pending], acc[due], out


def _account_of(key: str | None, due: str) -> str:
    return due if key is None else key


def _spread(amount: Decimal, weights: dict[str, Decimal], currency: str) -> dict[str, Decimal]:
    """``amount`` shared over the accounts of ``weights`` in proportion, each part signed like it."""
    return {account: _signed(part, amount)
            for account, part in zip(weights, allocate_pro_rata(abs(amount), list(weights.values()), currency))}


def _nonzero(cells: Cells, currency: str) -> Cells:
    kept = {fund: {a: v for a, v in by.items() if round_money(v, currency)} for fund, by in cells.items()}
    return {fund: by for fund, by in kept.items() if by}


async def _move_lines(session, company_id, state: dict, amounts: Cells, currency: str) -> list[dict]:
    """Lines taking each amount in ``amounts`` (a debit balance, by fund and account) off the
    document's pending tax role onto the account it is due on, every line in its fund."""
    from celerp.services.auto_je import _line
    pending, due = _roles(state)
    acc = await resolve_many(session, company_id, [pending, due])

    def side(value: Decimal, is_debit: bool) -> dict:
        return {"debit": to_stored_float(abs(value)), "credit": 0.0} if is_debit else \
            {"debit": 0.0, "credit": to_stored_float(abs(value))}
    lines = []
    for fund, cells in amounts.items():
        tag = {"fund_id": fund} if fund else {}
        total = money_total(cells.values())
        if total:
            lines.append({**_line(acc[pending], pending, **side(total, total < 0)), **tag})
        for account, amount in cells.items():
            lines.append({**(_line(acc[due], due, **side(amount, amount > 0)) if account == acc[due]
                             else {"account": account, **side(amount, amount > 0)}), **tag})
    return lines


async def _post(session, company_id, user_id, doc_id: str, state: dict, family: str, amounts: Cells,
                day: str | None, idem: str = "", binding: str | None = None) -> str:
    from celerp.services.auto_je import (_doc_auto_jes, _doc_je_prefix, _emit_auto_posted_je, _recognition_root,
                                        company_currency)
    currency = await company_currency(session, company_id)
    prefix = _doc_je_prefix(doc_id)
    rows = [row.entity_id for row in await _doc_auto_jes(session, company_id, doc_id, f"{family}:")]
    suffix = f"{family}:{len({_recognition_root(r[len(prefix):]) for r in rows})}"
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=f"{prefix}{suffix}", record_id=doc_id,
        idem_create=idem or je_idempotency_key(doc_id, suffix, "c"),
        idem_posted=f"{idem}:p" if idem else je_idempotency_key(doc_id, suffix, "p"),
        memo=f"Cash-basis tax due for {doc_id}", ts=day,
        entries=await _move_lines(session, company_id, state, amounts, currency),
        metadata_={"trigger": f"doc.{family}", "source_doc": doc_id},
        extra={"binding": request_fingerprint(binding)} if binding else None)
    return f"{prefix}{suffix}"


def _signed(amount: Decimal, like: Decimal) -> Decimal:
    return -amount if like < 0 else amount


async def _left(session, company_id, doc_id: str, state: dict, issued: Cells, currency: str) -> tuple[Cells, Decimal]:
    """What of a document's issue pending tax and of what it is due the credit notes crediting
    it (credit_applications) left: each note takes off its own issue pending tax, fund by fund and
    on the account its own codes make it due on, in the share of the note that credits the
    document, and what it credits off the due. A note carrying no cash-basis tax takes none, so
    crediting an untaxed line moves no tax, and one on a single rate takes that rate's. Goods sent
    back to the supplier already took their own tax off ``issued`` (their return's entry is the
    document's), so what their return took off what it owes (``returned_credit``) comes off the due."""
    from celerp_docs.routes import credit_applications
    left = {fund: dict(cells) for fund, cells in issued.items()}
    due = money_net(amount_due(state), state.get("returned_credit") or 0)
    for note_id, note, credits in (await credit_applications(session, company_id, {doc_id: state}))[doc_id]:
        _, theirs, _ = await _pending(session, company_id, note_id, note, currency)
        whole = amount_due(note)
        for fund, cells in theirs.items():
            for account, tax in cells.items():
                share = (booked_shares([Booked(abs(tax), whole)], [min(credits, whole)], currency)[0]
                         if whole > 0 else abs(tax))
                mine = left.setdefault(fund, {})
                mine[account] = money_total((mine.get(account, Decimal(0)), _signed(share, tax)))
        due = money_net(due, credits)
    return left, due


def _still_pending(left: Decimal, owed, due, currency: str) -> Decimal:
    """The part of an account's pending tax ``left`` (a debit balance: negative on a sale) after the
    credits that stays pending while ``owed`` of the ``due`` they left is outstanding."""
    if due <= 0:
        return Decimal(0)
    return _signed(booked_shares([Booked(abs(left), due)], [min(owed, due)], currency)[0], left)


async def settle(session, company_id, user_id, doc_ids, day: str | None) -> None:
    """Move each document's pending cash-basis tax to where it is due, so what stays pending in
    each fund, for each account, is what the credit notes crediting it left of the issue pending tax (_left)
    times the share still outstanding of what they left due (none once its cut-off posted), dated
    ``day``. Reads the document after the allocation; a no-op when nothing moves."""
    from celerp.services.auto_je import company_currency, has_cash_basis_tax
    currency = await company_currency(session, company_id)
    for doc_id in dict.fromkeys(d for d in doc_ids if d):
        row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
        state = row.state if row is not None and row.entity_type == "doc" else {}
        if state.get("status") in _SKIP or not has_cash_basis_tax(state):
            continue
        now, issued, cut = await _pending(session, company_id, doc_id, state, currency)
        owed = outstanding_balance(state)
        left, due = await _left(session, company_id, doc_id, state, issued, currency)
        moves = _nonzero({fund: {account: held - (Decimal(0) if cut or owed is None else _still_pending(
            left.get(fund, {}).get(account, Decimal(0)), owed, due, currency)) for account, held in cells.items()}
            for fund, cells in now.items()}, currency)
        if moves:
            await _post(session, company_id, user_id, doc_id, state, MOVE, moves, day)


async def share_due_in(session, company_id, settings: dict, doc_id: str, state: dict,
                       days: tuple[str, str]) -> dict[str | None, Decimal]:
    """The share of a document's cash-basis tax that fell due from the first to the last ISO day
    of ``days``, by the account its code names (a tax's ``account``; None: the side's tax account):
    what its settle and cut-off entries dated then moved to that account, over what its issue put
    on the pending role for it (_accounts; a move undone by a later settle counts against its own
    day). Goods sent back took their own tax off the pending role too, which is no part of the issue."""
    from celerp.services.auto_je import _GOODS_MOVEMENTS, _doc_auto_jes, _doc_je_prefix, company_currency
    from celerp.services.ledger_rows import entry_rows
    pending = _roles(state)[0].value
    prefix = _doc_je_prefix(doc_id)
    issued, moved = Decimal(0), {}
    for row in await _doc_auto_jes(session, company_id, doc_id):
        family = row.entity_id[len(prefix):].split(":")[0]
        for _, entry, day in entry_rows(row.entity_id, row.state):
            for e in entry.get("entries") or []:
                net = money_net(e.get("debit") or 0, e.get("credit") or 0)
                if pending in line_roles(settings, e):
                    if family not in (MOVE, CUTOFF, *_GOODS_MOVEMENTS):
                        issued = money_total((issued, net))
                elif family in (MOVE, CUTOFF) and days[0] <= day <= days[1]:
                    moved[e["account"]] = money_total((moved.get(e["account"], Decimal(0)), net))
    _, due, weights = await _accounts(session, company_id, state)
    put = _spread(issued, weights, await company_currency(session, company_id))
    return {key: (moved.get(_account_of(key, due), Decimal(0)) / put[_account_of(key, due)]
                  if put.get(_account_of(key, due)) else Decimal(0)) for key in _targets(state)}


def _cutoff(settings: dict, issue_day: str) -> dt.date | None:
    """The cut-off of a document issued on ``issue_day`` under the applied pack, if it declares one."""
    rule = cash_basis_cutoff(settings)
    if not rule or not issue_day:
        return None
    return dt.date(int(str(issue_day)[:4]) + int(rule.get("years_after") or 0), int(rule["month"]), int(rule["day"]))


async def _due(session, company_id) -> list[dict]:
    from celerp.services.auto_je import company_currency, has_cash_basis_tax
    settings = await current_settings(session, company_id)
    today = await company_today(session, company_id)
    currency = await company_currency(session, company_id)
    out = []
    for row in (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type == "doc"))).scalars().all():
        state = row.state
        if state.get("status") in _SKIP or not has_cash_basis_tax(state):
            continue
        cutoff = _cutoff(settings, state.get("issue_date"))
        if cutoff is None or cutoff > today:
            continue
        pending = _roles(state)[0]
        now, _, cut = await _pending(session, company_id, row.entity_id, state, currency)
        now = _nonzero(now, currency)
        if cut or not now:
            continue
        total = money_total(held for cells in now.values() for held in cells.values())
        shown = -total if pending == R.TAX_OUTPUT_PENDING else total
        out.append({"doc_id": row.entity_id, "doc_type": state.get("doc_type"),
                    "number": state.get("doc_number") or row.entity_id.removeprefix("doc:"),
                    "issue_date": state.get("issue_date"), "cutoff": cutoff.isoformat(),
                    "pending": to_stored_float(shown), "_now": now, "_state": state})
    return sorted(out, key=lambda d: (d["cutoff"], d["doc_id"]))


def _shown(docs: list[dict]) -> list[dict]:
    return [{k: v for k, v in d.items() if not k.startswith("_")} for d in docs]


async def preview(session, company_id) -> dict:
    """``{"documents", "fingerprint", "message"}``: each document whose cut-off has passed with
    tax still pending, and the fingerprint a confirm must send. ``message`` says when there is none."""
    from ui.i18n import t
    docs = _shown(await _due(session, company_id))
    message = None if docs else t("tax.cash_basis_none_pending",
                                  date=(await company_today(session, company_id)).isoformat())
    return {"documents": docs, "fingerprint": request_fingerprint(docs), "message": message}


async def confirm(session, company_id, user_id, binding: str, idempotency_key: str) -> list[str]:
    """Post each listed document's pending remainder on its cut-off date, as the preview showed;
    the entry ids. A retry with the same key answers the first; 409 on a stale preview, 422
    when nothing is due or a cut-off falls in a locked period. Takes the company lock every
    payment, credit and void takes before it reads what is pending, so it reads what the last of
    them committed and none of them moves the same pending tax beside it."""
    await locked_company(session, company_id)
    key = f"{CUTOFF}:{idempotency_key}"
    done = await find_event_by_idempotency(session, company_id, f"{key}:0")
    if done is not None:
        refuse_other_request((done.data or {}).get("binding"), binding)
        ids = []
        while done is not None:
            ids.append(done.entity_id)
            done = await find_event_by_idempotency(session, company_id, f"{key}:{len(ids)}")
        return ids
    docs = await _due(session, company_id)
    if not docs:
        raise HTTPException(status_code=422, detail=catalog_refusal("tax.cash_basis_none_due"))
    if binding != request_fingerprint(_shown(docs)):
        raise HTTPException(status_code=409, detail=catalog_refusal("localization.stale_preview"))
    for d in docs:
        await correction_day(session, company_id, d["issue_date"], chosen=d["cutoff"])
    ids = []
    for n, d in enumerate(docs):
        ids.append(await _post(session, company_id, user_id, d["doc_id"], d["_state"], CUTOFF, d["_now"],
                               d["cutoff"], f"{key}:{n}", binding))
    return ids
