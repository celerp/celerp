# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Cash-basis tax: a code marked cash basis is due as the document is paid.

At issue its tax posts to the pending tax role of the document's side (auto_je._tax_by_target).
After every allocation that changes what the document still owes (a payment, a credit note
applied, a refund, a void of any of them), ``settle`` moves the pending tax to the side's tax
role so that what stays pending is the tax share of what is still outstanding. Every pending
line names the code it holds tax for and the account that tax is due on (``tax_code`` and
``tax_account``, auto_je.due_tags: the code's own account, else the side's tax account), so each
code is held, moved and read on its own, never shared over the document's other codes, also when
they are due on one account (the account's balance is the sum of its codes'). Each move is its
own entry of the document (``cashbasis:{n}``), sized from the ledger fund by fund and code by
code (each one's pending tax against what its issue put there, so every fund and code clears on
its own), so it never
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
from celerp.services.money import Booked, booked_shares, money_net, money_total, round_money, to_decimal, to_stored_float
from celerp.services.posting_dates import correction_day
from celerp.tax_regimes import cash_basis_cutoff, charged, doc_side, tax_entries

MOVE, CUTOFF = "cashbasis", "cashcutoff"
_ROLES = {"sales": (R.TAX_OUTPUT_PENDING, R.TAX_OUTPUT), "purchase": (R.TAX_INPUT_PENDING, R.TAX_INPUT)}
_SKIP = (None, "draft", "void")


def _roles(state: dict) -> tuple[R, R]:
    """The pending role and the tax role of a document's side."""
    return _ROLES[doc_side(state.get("doc_type"))]


# What a pending line holds tax for: its code and the account that tax is due on (auto_je.held_for).
Held = tuple[str | None, str]
# By fund (None: no fund), then by what the tax is held for.
Cells = dict[str | None, dict[Held, Decimal]]


def _held_on(settings: dict, state: dict, e: dict, due: str) -> Held | None:
    """What a line of a document's pending tax role holds tax for (auto_je.held_for; with no
    ``tax_account``: ``due``, the side's tax account); None for any other line."""
    from celerp.services.auto_je import held_for
    if _roles(state)[0].value not in line_roles(settings, e):
        return None
    code, account = held_for(e)
    return code, account or due


async def _side_due(session, company_id, state: dict) -> str:
    """The account of a document's side's tax role."""
    due = _roles(state)[1]
    return (await resolve_many(session, company_id, [due]))[due]


async def _pending(session, company_id, doc_id: str, state: dict) -> tuple[Cells, Cells, bool]:
    """From the document's posted entries, by fund and by what each pending line holds tax for
    (_held_on): what its pending tax role holds now and what its issue
    and returns put there (moves left out), each as a debit balance, and whether a cut-off entry
    posted."""
    from celerp.services.auto_je import _doc_auto_jes, _doc_je_prefix
    settings = await current_settings(session, company_id)
    prefix = _doc_je_prefix(doc_id)
    due = await _side_due(session, company_id, state)
    now: Cells = {}
    put: Cells = {}
    cut = False
    for row in await _doc_auto_jes(session, company_id, doc_id, posted=True):
        family = row.entity_id[len(prefix):].split(":")[0]
        cut = cut or family == CUTOFF
        for e in row.state.get("entries") or []:
            held = _held_on(settings, state, e, due)
            if held is None:
                continue
            net = money_net(e.get("debit") or 0, e.get("credit") or 0)
            for cells in (now, *([put] if family not in (MOVE, CUTOFF) else [])):
                by = cells.setdefault(e.get("fund_id") or None, {})
                by[held] = money_total((by.get(held, Decimal(0)), net))
    return now, put, cut


async def issued(session, company_id, doc_id: str, state: dict) -> dict[Held, Decimal]:
    """What a document's issue and returns put on its pending tax role and still hold there before
    any move, by what it is held for (_held_on), over every fund (_pending), each as a debit balance."""
    out: dict[Held, Decimal] = {}
    for cells in (await _pending(session, company_id, doc_id, state))[1].values():
        for held, v in cells.items():
            out[held] = money_total((out.get(held, Decimal(0)), v))
    return out


def _nonzero(cells: Cells, currency: str) -> Cells:
    kept = {fund: {a: v for a, v in by.items() if round_money(v, currency)} for fund, by in cells.items()}
    return {fund: by for fund, by in kept.items() if by}


async def _move_lines(session, company_id, state: dict, amounts: Cells, currency: str) -> list[dict]:
    """Lines taking each amount in ``amounts`` (a debit balance, by fund and by what it is held
    for) off the document's pending tax role onto the account it is due on, every line in its fund."""
    from celerp.services.auto_je import _line, due_tags
    pending, due = _roles(state)
    acc = await resolve_many(session, company_id, [pending, due])

    def side(value: Decimal, is_debit: bool) -> dict:
        return {"debit": to_stored_float(abs(value)), "credit": 0.0} if is_debit else \
            {"debit": 0.0, "credit": to_stored_float(abs(value))}
    lines = []
    for fund, cells in amounts.items():
        tag = {"fund_id": fund} if fund else {}
        for (code, account), amount in cells.items():
            lines.append({**_line(acc[pending], pending, **side(amount, amount < 0)), **due_tags((code, account)), **tag})
            lines.append({**(_line(acc[due], due, **side(amount, amount > 0)) if account == acc[due]
                             else {"account": account, **side(amount, amount > 0)}), **tag})
    return lines


async def _post(session, company_id, user_id, doc_id: str, state: dict, family: str, amounts: Cells,
                day: str, idem: str = "", binding: str | None = None) -> str:
    """Post a move of cash-basis tax dated ``day``, the day of the event that moved it, so the tax
    lands in that day's return period. A move with no day would fall in none: refused."""
    if not day:
        raise ValueError(f"a cash-basis move of {doc_id} needs the day of the event that moves it")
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
    code by code (_held_on), in the share of the note that credits the document, and what it
    credits off the due. A note carrying no cash-basis tax takes none, so crediting an untaxed
    line moves no tax, and one on a single code takes that code's. Goods sent
    back to the supplier already took their own tax off ``issued`` (their return's entry is the
    document's), so what their return took off what it owes (``returned_credit``) comes off the due.
    The notes are Documents' own: refused (ModuleOff) while the company cannot use that module."""
    from celerp.modules.boundary import company_settings, require_on
    require_on(await company_settings(company_id, session), "celerp-docs")
    from celerp_docs.routes import credit_applications
    left = {fund: dict(cells) for fund, cells in issued.items()}
    due = money_net(amount_due(state), state.get("returned_credit") or 0)
    for note_id, note, credits in (await credit_applications(session, company_id, {doc_id: state}))[doc_id]:
        _, theirs, _ = await _pending(session, company_id, note_id, note)
        whole = amount_due(note)
        for fund, cells in theirs.items():
            for held, tax in cells.items():
                share = (booked_shares([Booked(abs(tax), whole)], [min(credits, whole)], currency)[0]
                         if whole > 0 else abs(tax))
                mine = left.setdefault(fund, {})
                mine[held] = money_total((mine.get(held, Decimal(0)), _signed(share, tax)))
        due = money_net(due, credits)
    return left, due


def _still_pending(left: Decimal, owed, due, currency: str) -> Decimal:
    """The part of a code's pending tax ``left`` (a debit balance: negative on a sale) after the
    credits that stays pending while ``owed`` of the ``due`` they left is outstanding: nothing once
    the credits leave nothing due (booked_shares takes nothing for no units)."""
    return _signed(booked_shares([Booked(abs(left), due)], [min(owed, due)], currency)[0], left)


async def settle(session, company_id, user_id, doc_ids, day: str) -> None:
    """Move each document's pending cash-basis tax to where it is due, so what stays pending in
    each fund, for each code, is what the credit notes crediting it left of the issue pending tax (_left)
    times the share still outstanding of what they left due (none once its cut-off posted), dated
    ``day``. Reads the document after the allocation; a no-op when nothing moves."""
    from celerp.services.auto_je import company_currency, has_cash_basis_tax
    currency = await company_currency(session, company_id)
    for doc_id in dict.fromkeys(d for d in doc_ids if d):
        row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
        state = row.state if row is not None and row.entity_type == "doc" else {}
        if state.get("status") in _SKIP or not has_cash_basis_tax(state):
            continue
        now, put, cut = await _pending(session, company_id, doc_id, state)
        owed = outstanding_balance(state)
        left, due = await _left(session, company_id, doc_id, state, put, currency)
        moves = _nonzero({fund: {held: amount - (Decimal(0) if cut or owed is None else _still_pending(
            left.get(fund, {}).get(held, Decimal(0)), owed, due, currency)) for held, amount in cells.items()}
            for fund, cells in now.items()}, currency)
        if moves:
            await _post(session, company_id, user_id, doc_id, state, MOVE, moves, day)


async def share_due_in(session, company_id, settings: dict, doc_id: str, state: dict,
                       days: tuple[str, str]) -> dict[tuple[str | None, str | None], Decimal]:
    """The share of a document's cash-basis tax that fell due from the first to the last ISO day
    of ``days``, by what its codes hold it pending for (auto_je.cash_basis_key: the code and the
    account it names, None for the side's tax account): what its settle and cut-off entries dated
    then took off the pending role for that code, over what its issue put there for it (_held_on;
    a move undone by a later settle, or by a void's reversal, counts against its own day). What
    the issue put is read from the posting of its latest life (_latest_lives), voided or not: a
    void takes that tax back by its own entries, which are moves on their day, never a change of
    what the issue put. Goods sent back took their own tax off the pending role too, and a credit
    note's release (auto_je.release_credit_note_open) takes back the tax its open credit held; neither is part of
    the issue, and neither settles tax due. A code whose issue put nothing pending (a 0% rate, a tax that rounds to
    nothing) defers nothing and is absent from the answer: it is due on its tax day, as accrual."""
    from celerp.services.auto_je import _GOODS_MOVEMENTS, _doc_auto_jes, _doc_je_prefix
    from celerp.services.ledger_rows import entry_rows
    prefix = _doc_je_prefix(doc_id)
    due = await _side_due(session, company_id, state)
    put: dict[Held, Decimal] = {}
    moved: dict[Held, Decimal] = {}
    rows = await _doc_auto_jes(session, company_id, doc_id)
    issue = _latest_lives(prefix, [row for row in rows if _family(prefix, row) not in (MOVE, CUTOFF, "release", *_GOODS_MOVEMENTS)])
    for row in rows:
        family = _family(prefix, row)
        if row.entity_id in issue:
            # The posting itself (a void out of a locked period adds its reversal as a second row).
            dated = entry_rows(row.entity_id, row.state, include_void=True)[:1]
        elif family in (MOVE, CUTOFF):
            dated = entry_rows(row.entity_id, row.state)
        else:
            continue
        for _, entry, day in dated:
            for e in entry.get("entries") or []:
                held = _held_on(settings, state, e, due)
                if held is None:
                    continue
                net = money_net(e.get("debit") or 0, e.get("credit") or 0)
                if row.entity_id in issue:
                    put[held] = money_total((put.get(held, Decimal(0)), net))
                elif days[0] <= day <= days[1]:
                    moved[held] = money_total((moved.get(held, Decimal(0)), net))
    out = {}
    for key in _targets(state):
        held = (key[0], key[1] or due)
        if put.get(held):
            out[key] = -moved.get(held, Decimal(0)) / put[held]
    return out


def _family(prefix: str, row: Projection) -> str:
    return row.entity_id[len(prefix):].split(":")[0]


def _latest_lives(prefix: str, rows: list[Projection]) -> set[str]:
    """The ids of the latest life of each entry family among ``rows``: a revert to draft starts a
    new cycle (fin, fin:1, ...) and a restore a new copy of one (fin:unvoid:1, ...), so the
    latest is the one with the highest cycle, then copy; only an entry the ledger reads, voided
    or not (ledger_rows.entry_rows), lives."""
    from celerp.services.ledger_rows import entry_rows
    latest: dict[str, tuple[list[int], str]] = {}
    for row in rows:
        if not entry_rows(row.entity_id, row.state or {}, include_void=True):
            continue
        suffix = row.entity_id[len(prefix):]
        key = [int(n) if n.isdigit() else 0 for n in suffix.split(":")[1:]]
        family = suffix.split(":")[0]
        if family not in latest or key > latest[family][0]:
            latest[family] = (key, row.entity_id)
    return {entity_id for _, entity_id in latest.values()}


def _targets(state: dict) -> list[tuple[str | None, str | None]]:
    """What a document's cash-basis codes hold their tax pending for (auto_je.cash_basis_key), as
    its issue holds it (auto_je._tax_by_target)."""
    from celerp.services.auto_je import Pending, _tax_by_target
    return [(t.code, t.due) for t in _tax_by_target(state, _roles(state)[0]) if isinstance(t, Pending)]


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
        now, _, cut = await _pending(session, company_id, row.entity_id, state)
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
