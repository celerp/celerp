# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tax returns: the country compliance module names the return types, their periods and boxes
(``return_mapping``) and writes the file an authority takes (``return_exporter``); core sums the
issued documents' tax snapshots into the boxes by report tag.

Placement: a line's taxes count on the document's tax day, a credit note or debit note signed
negative; a cash-basis tax counts by the share of it that fell due in the period
(cash_basis.share_due_in). A line whose tax has no code or category is unclassified until the
return classifies it with a company code (its report tags, amounts unchanged) or excludes it;
those marks are the return's own events, so totals, snapshots and journal entries never change.

Every figure a return shows comes from one function (``_compute``), and its digest covers the
placed lines and the marks, so filing or amending is refused when anything moved since the
return was prepared. Filing records the figures once and moves the lock date to the period end
when that is later; an amendment adds new figures beside the filed ones."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

from celerp.accounting_roles import AccountRole as R, catalog_refusal
from celerp.compliance import operations
from celerp.compliance.entries import NOT_CHECKED, SLOT, ask, keys_of, module_name, module_version, rule_version
from celerp.events.engine import emit_event, write_period_lock
from celerp.models.projections import Projection
from celerp.services.account_roles import line_roles
from celerp.services.business_time import business_today
from celerp.services.cash_basis import share_due_in
from celerp.services.ledger_rows import journal_rows
from celerp.services.money import (allocate_pro_rata, doc_rate, require_line_amount, round_money, split_to_base,
                                   to_decimal, to_stored_float)
from celerp.tax_regimes import charged, doc_side, line_tax, self_assessed, side_taxes, tax_day, tax_entries

ENTITY = "tax_return"
STATUSES = ("prepared", "filed", "amended")
REASON_MAX = 500
_DOC_TYPES = ("invoice", "credit_note", "bill", "debit_note")
_NEGATIVE = frozenset({"credit_note", "debit_note"})
_UNISSUED = (None, "draft", "void")
_SUBMITTED = ("filed", "amended")
_OUT, _IN = R.TAX_OUTPUT.value, R.TAX_INPUT.value
_INTERNAL = ("roles", "posted")


def refuse(status: int, key: str, **params):
    raise HTTPException(status_code=status, detail=catalog_refusal(f"tax_return.{key}", **params))


def entity_id(rtype: str, period: str) -> str:
    return f"{ENTITY}:{rtype}:{period}"


def _type_period(entity: str) -> tuple[str, str]:
    rtype, period = entity[len(ENTITY) + 1:].rsplit(":", 1)
    return rtype, period


@dataclass(frozen=True)
class Return:
    """One return of a company: its type and period, the module's dates and boxes, the
    company's settings, what is stored for it (an empty dict before any event) and where its
    newest filing stands with the tax authority (None when none was sent)."""
    type: str
    period: str
    start: str
    end: str
    boxes: list
    settings: dict
    stored: dict
    currency: str
    authority: dict | None

    @property
    def entity_id(self) -> str:
        return entity_id(self.type, self.period)

    @property
    def submitted(self) -> bool:
        return self.stored.get("status") in _SUBMITTED


def _module_failed(rtype: str):
    refuse(409, "err_module_failed", module=module_name("return_mapping", rtype), type=rtype)


def periods(settings: dict, rtype: str, today) -> list[dict]:
    """The module's periods of ``rtype``, newest first; 422 when the company has no such type."""
    answer = ask("return_mapping", rtype, settings, "periods", rtype, today)
    if answer is None:
        refuse(422, "err_type", type=rtype)
    if answer is NOT_CHECKED:
        _module_failed(rtype)
    return answer


async def _stored(session, company_id, entity: str) -> dict:
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity})
    return dict(row.state) if row is not None and row.entity_type == ENTITY else {}


async def _authority(session, company_id, entity: str) -> dict | None:
    """The newest ``return`` operation of the return at its state: the authority's message and
    ids, or None when no filing was sent."""
    opened = [o for o in await operations.for_document(session, company_id, entity) if o.kind == "return"]
    if not opened:
        return None
    row = await operations.newest(session, opened[-1].operation_id)
    return {"operation": row.operation_id, "state": row.state, "message": row.response or "",
            "ids": json.loads(row.authority_ref or "{}")}


async def resolve(session, company, rtype: str, period: str, *, live: bool = True) -> Return:
    """The return of ``rtype`` for ``period``. With ``live`` its module must be in use (409
    naming the stored module otherwise); without, a stored return reads with no module."""
    settings = dict(company.settings or {})
    stored = await _stored(session, company.id, entity_id(rtype, period))
    authority = await _authority(session, company.id, entity_id(rtype, period))
    currency = str(settings.get("currency") or "USD").upper()
    if not SLOT.is_available("return_mapping", rtype, settings):
        if not stored:
            refuse(422, "err_type", type=rtype)
        if live:
            refuse(409, "err_module_off", module=stored.get("module_name") or stored.get("module") or rtype)
        return Return(rtype, period, stored.get("start", ""), stored.get("end", ""), [], settings, stored, currency,
                      authority)
    row = next((p for p in periods(settings, rtype, business_today(settings.get("timezone")))
                if p["period"] == period), None)
    if row is None:
        refuse(422, "err_period", period=period, type=rtype)
    boxes = ask("return_mapping", rtype, settings, "boxes", rtype)
    if boxes is NOT_CHECKED or boxes is None:
        _module_failed(rtype)
    return Return(rtype, period, row["start"], row["end"], boxes, settings, stored, currency, authority)


async def _docs(session, company_id) -> list[tuple[str, dict]]:
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string().in_(_DOC_TYPES)))).all()
    return [(entity, state) for entity, state in rows
            if state.get("status") not in _UNISSUED or (state.get("status") == "void" and state.get("reversed_on"))]


def _unclassified(tax: dict) -> bool:
    return not tax.get("code_id") or not tax.get("category")


def _money(value: Decimal, currency: str) -> float:
    return to_stored_float(round_money(value, currency))


def _sources(doc: dict, dcur: str) -> list[tuple[int, str, Decimal, list[dict]]]:
    """Every tax a document charges as (position, source, base, taxes), from the tax lists its
    entry books (doc_tax_lists): each line at its index, then the shipping and the document
    taxes at the two positions after the last line. A tax holding no base of its own applies to
    its line's amount, to the shipping, or (a document tax) to the lines' total."""
    from celerp.services.auto_je import doc_tax_lists

    bases = [require_line_amount(line, dcur) for line in doc.get("line_items") or [] if isinstance(line, dict)]
    sources = ["line"] * len(bases) + ["shipping", "document"]
    bases += [to_decimal(doc.get("shipping") or 0), sum(bases, Decimal(0))]
    return [(n, source, base, tax_entries(taxes))
            for n, (source, base, taxes) in enumerate(zip(sources, bases, doc_tax_lists(doc)))]


async def _compute(session, company_id, ret: Return) -> dict:
    """The return's figures as the books stand: placed tax rows, box totals, unclassified and
    excluded lines, missing withholding certificates, the reconciliation to the tax accounts
    and the digest of the placed rows and marks."""
    tz, cur = ret.settings.get("timezone"), ret.currency
    marks = ret.stored.get("marks") or {}
    placed, unclassified, excluded, certificates = [], [], [], []
    docs = await _docs(session, company_id)
    ledger, moved, settled = await _movement(session, company_id, ret, {doc_id for doc_id, _ in docs})
    for doc_id, doc in docs:
        side, sign = doc_side(doc.get("doc_type")), Decimal(-1 if doc.get("doc_type") in _NEGATIVE else 1)
        dcur = str(doc.get("currency") or cur).upper()
        mine, loose_rows, out_rows = len(placed), len(unclassified), len(excluded)
        # Placed on its tax day; a document voided out of a locked period also comes off on the
        # day its reversal posts (reversed_on), as its entries do.
        accrual = sum((Decimal(1 if ret.start <= day <= ret.end else 0) * weight for day, weight in (
            (tax_day(doc, tz).isoformat(), 1), (str(doc.get("reversed_on") or ""), -1))), Decimal(0))
        share, side_role = None, (_OUT if side == "sales" else _IN,)
        for index, source, source_base, taxes in _sources(doc, dcur):
            mark = marks.get(f"{doc_id}:{index}")
            loose = [t for t in taxes if _unclassified(t)]
            if loose and accrual and (mark is None or mark["kind"] == "exclude"):
                row = {"doc_id": doc_id, "ref_id": doc.get("ref_id"), "line_index": index, "source": source,
                       "base": _money(sign * accrual * source_base, dcur), "roles": side_role}
                if mark is None:
                    unclassified.append({**row, "tax": _money(sign * accrual * sum(
                        to_decimal(t.get("amount") or 0) for t in loose), dcur)})
                else:
                    excluded.append({**row, "side": side, "reason": mark["reason"], "tax": _money(sign * accrual * sum(
                        to_decimal(t.get("amount") or 0) for t in loose if charged(t)), dcur)})
            for tax in taxes:
                tags = tax.get("report_tags") or []
                if _unclassified(tax):
                    if not (mark and mark["kind"] == "classify"):
                        continue
                    tags = mark["report_tags"]
                if tax.get("cash_basis"):
                    if share is None:
                        share = await share_due_in(session, company_id, ret.settings, doc_id, doc, (ret.start, ret.end))
                    factor = share
                else:
                    factor = accrual
                if not factor:
                    continue
                base = source_base if tax.get("base") is None else to_decimal(tax["base"])
                placed.append({"doc_id": doc_id, "ref_id": doc.get("ref_id"), "line_index": index,
                               "source": source, "side": side,
                               "tags": sorted(tags), "roles": _posts_to(side, tax, ret.settings),
                               "base": _money(sign * base * factor, dcur),
                               "tax": _money(sign * to_decimal(tax.get("amount") or 0) * factor, dcur)})
        _to_books(doc_id, doc, cur, placed[mine:] + unclassified[loose_rows:] + excluded[out_rows:],
                  moved.get(doc_id) or {})
        if side == "sales":
            missing = _certificates_missing(doc_id, doc, ret)
            for row, value in zip(missing, _converted([row["amount"] for row in missing], doc_id, doc, cur)):
                row["amount"] = to_stored_float(value)
            certificates.extend(missing)
    boxes, in_box = [], set()
    for box in ret.boxes:
        lines: dict[tuple, dict] = {}
        for n, row in enumerate(placed):
            if set(row["tags"]) & set(box.get("tags") or []):
                in_box.add(n)
                key = (row["doc_id"], row["line_index"])
                if key in lines:
                    lines[key]["tax"] = _money(to_decimal(lines[key]["tax"]) + to_decimal(row["tax"]), cur)
                else:
                    lines[key] = {k: row[k] for k in ("doc_id", "ref_id", "line_index", "source", "base", "tax")}
        boxes.append({"box": box["box"], "label": box["label"], "lines": list(lines.values()),
                      "base": _money(sum((to_decimal(r["base"]) for r in lines.values()), Decimal(0)), cur),
                      "tax": _money(sum((to_decimal(r["tax"]) for r in lines.values()), Decimal(0)), cur)})
    reconciliation = _reconciliation(ret, [placed[n] for n in sorted(in_box)], excluded, ledger, settled)
    digest = hashlib.sha256(json.dumps(
        {"type": ret.type, "period": ret.period, "placed": placed, "unclassified": unclassified, "marks": marks},
        sort_keys=True, default=str).encode()).hexdigest()
    for row in (*unclassified, *excluded):
        for key in _INTERNAL:
            row.pop(key, None)
    return {"boxes": boxes, "unclassified": unclassified, "excluded": excluded,
            "certificates_missing": certificates, "reconciliation": reconciliation, "digest": digest}


def _posts_to(side: str, tax: dict, settings: dict) -> tuple[str, ...]:
    """The tax roles a tax's entries move, as auto_je books it: a self-assessed tax both (output
    and input), a charged tax its side's (a code naming its own account only when that account
    serves the role, _tax_line), a withholding tax neither."""
    if self_assessed(tax):
        return (_OUT, _IN)
    if not charged(tax):
        return ()
    role = _OUT if side == "sales" else _IN
    account = tax.get("account")
    if account and not tax.get("cash_basis") and role not in line_roles(settings, {"account": account}):
        return ()
    return (role,)


def _converted(values: list, doc_id: str, doc: dict, cur: str) -> list[Decimal]:
    """``values`` from a document's currency into the company's at its own rate (doc_rate), split
    so the parts add up to the converted whole. A document with no known rate is refused naming
    it: an unknown rate never becomes money."""
    if not values:
        return []
    rate = doc_rate(doc, cur)
    if rate is None:
        refuse(409, "err_rate_missing", ref=doc.get("ref_id") or doc_id, currency=doc.get("currency"), base=cur)
    return split_to_base(values, rate, cur)


def _to_books(doc_id: str, doc: dict, cur: str, rows: list[dict], moved: dict[str, Decimal]) -> None:
    """Put one document's return rows in the company's currency, in place. The tax a row's entries
    move on a tax role (its ``roles``) is its share of what the document's own entries moved on that
    role in the period (``moved``), split by the rows' tax (allocate_pro_rata), so the boxes hold
    the tax as booked, at the posting's rate and rounding; ``posted`` keeps the share per role. A
    role whose rows cannot take the movement (none moved, or rows of both signs) converts them at
    the document's rate instead, and the reconciliation shows the gap. Bases and every other tax
    (withholding) convert at the document's rate (_converted)."""
    if not rows:
        return
    own = [to_decimal(row["tax"]) for row in rows]
    for row, value in zip(rows, _converted([row["base"] for row in rows], doc_id, doc, cur)):
        row["base"], row["posted"] = to_stored_float(value), {}
    plain = [n for n, row in enumerate(rows) if not row["roles"]]
    for n, value in zip(plain, _converted([own[n] for n in plain], doc_id, doc, cur)):
        rows[n]["tax"] = to_stored_float(value)
    for role in (_OUT, _IN):
        group = [n for n, row in enumerate(rows) if role in row["roles"]]
        if not group:
            continue
        weights, amount = [own[n] for n in group], round_money(moved.get(role) or 0, cur)
        if amount and any(weights) and all(w * amount >= 0 for w in weights):
            shares = allocate_pro_rata(amount, [abs(w) for w in weights], cur)
        else:
            shares = _converted(weights, doc_id, doc, cur)
        for n, share in zip(group, shares):
            rows[n]["posted"][role] = to_stored_float(share)
    for row in rows:
        if row["roles"]:
            row["tax"] = row["posted"][row["roles"][0]]


def _certificates_missing(doc_id: str, doc: dict, ret: Return) -> list[dict]:
    """The withholding a customer kept back on a payment in the period with no certificate."""
    return [{"doc_id": doc_id, "ref_id": doc.get("ref_id"), "payment_date": payment.get("payment_date"),
             "code_id": held.get("code_id"), "amount": held.get("amount")}
            for payment in doc.get("payments") or [] if isinstance(payment, dict)
            and payment.get("status") == "active" and ret.start <= str(payment.get("payment_date") or "")[:10] <= ret.end
            for held in payment.get("withheld") or [] if not held.get("certificate_file_id")]


async def _movement(session, company_id, ret: Return,
                    docs: set[str]) -> tuple[dict[str, Decimal], dict[str, dict[str, Decimal]], dict[str, Decimal]]:
    """The tax accounts' movement in the period by role, output as credits and input as debits:
    the whole, each return document's own (its entries' ``record_id``), and what moved with no
    such document to settle the account (output debited, input credited: VAT paid or refunded
    by a journal, a bank line). Movement adding tax with no document is in the whole only."""
    ledger = {_OUT: Decimal(0), _IN: Decimal(0)}
    settled = dict(ledger)
    moved: dict[str, dict[str, Decimal]] = {}
    for _, entry, _day in await journal_rows(session, company_id, days=(ret.start, ret.end)):
        record = entry.get("record_id")
        for line in entry.get("entries") or []:
            net = to_decimal(line.get("debit") or 0) - to_decimal(line.get("credit") or 0)
            roles = line_roles(ret.settings, line)
            for role, signed in ((_OUT, -net), (_IN, net)):
                if role not in roles:
                    continue
                ledger[role] += signed
                if record in docs:
                    mine = moved.setdefault(record, {_OUT: Decimal(0), _IN: Decimal(0)})
                    mine[role] += signed
                elif signed < 0:
                    settled[role] += signed
    return ledger, moved, settled


def _reconciliation(ret: Return, rows: list[dict], excluded: list[dict], ledger: dict[str, Decimal],
                    settled: dict[str, Decimal]) -> dict:
    """By tax account, the tax the boxes' rows and the excluded lines booked on it (their
    ``posted`` shares) and what settled it, beside its movement in the period. The return files
    only while the three add up to the movement (_unreconciled)."""
    def booked(group: list[dict], role: str) -> Decimal:
        return sum((to_decimal(row["posted"].get(role) or 0) for row in group), Decimal(0))

    return {name: {"boxes": _money(booked(rows, role), ret.currency),
                   "excluded": _money(booked(excluded, role), ret.currency),
                   "settled": _money(settled[role], ret.currency),
                   "ledger": _money(ledger[role], ret.currency)}
            for name, role in (("tax_output", _OUT), ("tax_input", _IN))}


def _unreconciled(figures: dict) -> dict | None:
    """The first side (output, then input tax) whose boxes, excluded lines and settlements do not
    add up to its tax account's movement in the period, as the refusal's figures; None when every
    side does."""
    for side in figures["reconciliation"].values():
        placed = sum((to_decimal(side[k]) for k in ("boxes", "excluded", "settled")), Decimal(0))
        if placed != to_decimal(side["ledger"]):
            return {"boxes": to_stored_float(placed), "ledger": side["ledger"]}
    return None


def _refuse_unfileable(figures: dict) -> None:
    """409 while the figures cannot be filed: a line left unclassified, or boxes that do not add
    up to the tax accounts (_unreconciled)."""
    if figures["unclassified"]:
        refuse(409, "err_unclassified", refs=", ".join(dict.fromkeys(
            str(u["ref_id"] or u["doc_id"]) for u in figures["unclassified"])))
    gap = _unreconciled(figures)
    if gap:
        refuse(409, "err_unreconciled", **gap)


def _view(ret: Return, figures: dict | None, today) -> dict:
    """The return as a route answers it: the live figures, else (module not in use) the
    figures last recorded."""
    stored = ret.stored
    base = {"type": ret.type, "period": ret.period, "start": ret.start, "end": ret.end,
            "status": stored.get("status"), "filed": stored.get("filed"),
            "amendments": stored.get("amendments") or [], "module_name": stored.get("module_name"),
            "authority": ret.authority}
    if figures is None:
        boxes = (stored.get("amendments") or [stored.get("filed") or stored])[-1].get("boxes") or []
        return {**base, "fileable": False, "digest": stored.get("digest"), "boxes": boxes, "unclassified": [],
                "excluded": [], "certificates_missing": [], "reconciliation": None, "unreconciled": None}
    gap = _unreconciled(figures)
    fileable = ret.end < today.isoformat() and not figures["unclassified"] and not gap and not ret.submitted
    return {**base, **figures, "fileable": fileable, "unreconciled": gap,
            "boxes": [{k: b[k] for k in ("box", "label", "base", "tax")} for b in figures["boxes"]]}


async def read(session, company, rtype: str, period: str, box: str | None = None) -> dict:
    """The return's figures, or one box's lines when ``box`` names one."""
    ret = await resolve(session, company, rtype, period, live=False)
    today = business_today(ret.settings.get("timezone"))
    figures = await _compute(session, company.id, ret) if ret.boxes else None
    if box is None:
        return _view(ret, figures, today)
    found = next((b for b in (figures or {}).get("boxes") or [] if b["box"] == box), None)
    if found is None:
        refuse(422, "err_box", box=box, type=rtype)
    return {"box": box, "label": found["label"], "lines": found["lines"]}


async def _record(session, company, user_id, ret: Return, event: str, data: dict) -> None:
    today = business_today(ret.settings.get("timezone")).isoformat()
    await emit_event(session, company_id=company.id, entity_id=ret.entity_id, entity_type=ENTITY,
                     event_type=f"{ENTITY}.{event}", actor_id=user_id, location_id=None, source="api",
                     idempotency_key=uuid.uuid4().hex, metadata_={}, data={**data, "date": today})


def _module(rtype: str) -> dict:
    owner = SLOT.module_of("return_mapping", rtype)
    return {"module": owner[0], "module_name": owner[1]} if owner else {"module": None, "module_name": None}


def _figures(figures: dict) -> list[dict]:
    return [{k: b[k] for k in ("box", "label", "base", "tax")} for b in figures["boxes"]]


async def prepare(session, company, user_id, rtype: str, period: str) -> dict:
    """The return's figures, recorded when they differ from the last recorded ones."""
    ret = await resolve(session, company, rtype, period)
    figures = await _compute(session, company.id, ret)
    if figures["digest"] != ret.stored.get("digest"):
        await _record(session, company, user_id, ret, "prepared", {
            "type": rtype, "period": period, "start": ret.start, "end": ret.end, "digest": figures["digest"],
            "boxes": _figures(figures), **_module(rtype)})
        await session.commit()
        ret = await resolve(session, company, rtype, period)
    return _view(ret, figures, business_today(ret.settings.get("timezone")))


def _current(ret: Return, figures: dict, digest: str) -> None:
    """409 "prepare again" unless ``digest`` is both the live digest and the one last recorded."""
    if not (digest == figures["digest"] == ret.stored.get("digest")):
        refuse(409, "err_stale")


async def _overlap(session, company_id, ret: Return) -> str | None:
    """The period of a submitted return of the same type whose dates meet this one's."""
    rows = (await session.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == ENTITY,
        Projection.entity_id.startswith(f"{ENTITY}:{ret.type}:", autoescape=True)))).scalars().all()
    return next((s.get("period") for s in rows if s.get("status") in _SUBMITTED
                 and s.get("start", "") <= ret.end and s.get("end", "") >= ret.start), None)


async def file(session, company, user_id, rtype: str, period: str, digest: str) -> dict:
    """Record the filed figures; the lock date moves to the period end when that is later. When
    the return's module has a ``return`` transport the filing opens a ``return`` operation the
    scheduler sends; its id is answered as ``operation_id`` (None without one)."""
    ret = await resolve(session, company, rtype, period)
    today = business_today(ret.settings.get("timezone"))
    if ret.end >= today.isoformat():
        refuse(409, "err_not_ended", period=period, end=ret.end)
    filed = await _overlap(session, company.id, ret)
    if filed:
        refuse(409, "err_overlap", type=rtype, period=filed)
    figures = await _compute(session, company.id, ret)
    _refuse_unfileable(figures)
    _current(ret, figures, digest)
    module = _module(rtype)
    version = module_version(module["module"]) if module["module"] else ""
    rules = rule_version(module["module"], date.fromisoformat(ret.end)) if module["module"] else None
    await _record(session, company, user_id, ret, "filed", {
        "boxes": _figures(figures), "digest": digest, **module, "module_version": version, "rule_version": rules})
    operation_id = None
    if module["module"] and "return" in keys_of(module["module"], "authority_transport"):
        operation_id = await operations.open_operation(
            session, company.id, document_id=ret.entity_id, kind="return", series=f"return:{rtype}", number=period,
            module=module["module"], module_version=version, actor=str(user_id) if user_id else None)
    lock = (company.settings or {}).get("lock_date")
    if not lock or ret.end > lock:
        write_period_lock(company, ret.end, user_id)
    await session.commit()
    return {**_view(await resolve(session, company, rtype, period), figures, today), "operation_id": operation_id}


def _reason(reason: str | None) -> str:
    text = (reason or "").strip()
    if not text or len(text) > REASON_MAX:
        refuse(422, "err_reason", limit=REASON_MAX)
    return text


async def amend(session, company, user_id, rtype: str, period: str, reason: str | None, digest: str) -> dict:
    """Record new figures beside the filed ones, with the reason; the filed event stays as it is."""
    ret = await resolve(session, company, rtype, period)
    text = _reason(reason)
    if not ret.submitted:
        refuse(409, "err_nothing_filed")
    figures = await _compute(session, company.id, ret)
    _refuse_unfileable(figures)
    _current(ret, figures, digest)
    await _record(session, company, user_id, ret, "amended", {"reason": text, "boxes": _figures(figures),
                                                              "digest": digest})
    await session.commit()
    return _view(await resolve(session, company, rtype, period), figures,
                 business_today(ret.settings.get("timezone")))


async def export(session, company, rtype: str, period: str) -> tuple[bytes, str]:
    """The module's file of the return (bytes and media type); nothing is recorded."""
    ret = await resolve(session, company, rtype, period)
    view = _view(ret, await _compute(session, company.id, ret), business_today(ret.settings.get("timezone")))
    answer = ask("return_exporter", rtype, ret.settings, None, view)
    if answer is None or answer is NOT_CHECKED:
        _module_failed(rtype)
    return answer


async def mark(session, company, user_id, rtype: str, period: str, action: str, doc_id: str, line_index: int,
               digest: str, code_id: str | None = None, reason: str | None = None) -> dict:
    """Classify, exclude or unmark one line of the return (``action``); the document stays as it is."""
    ret = await resolve(session, company, rtype, period)
    row = await session.get(Projection, {"company_id": company.id, "entity_id": doc_id})
    if row is None or row.entity_type != "doc" or row.state.get("doc_type") not in _DOC_TYPES:
        refuse(404, "err_doc")
    doc, key = row.state, f"{doc_id}:{line_index}"
    if ret.submitted:
        refuse(422, "err_filed", type=rtype, period=period)
    figures = await _compute(session, company.id, ret)
    ref = doc.get("ref_id") or doc_id
    if action == "unmark":
        if key not in (ret.stored.get("marks") or {}):
            refuse(422, "err_not_marked", line=line_index + 1, ref=ref)
        data: dict = {}
    else:
        if not any(u["doc_id"] == doc_id and u["line_index"] == line_index for u in figures["unclassified"]):
            refuse(422, "err_line", line=line_index + 1, ref=ref)
        data = {"reason": _reason(reason)} if action == "exclude" else _classified(ret, doc, code_id)
    if digest != figures["digest"]:
        refuse(409, "err_stale")
    event = {"classify": "line_classified", "exclude": "line_excluded", "unmark": "line_unmarked"}[action]
    await _record(session, company, user_id, ret, event, {"doc_id": doc_id, "line_index": line_index, **data})
    await session.commit()
    ret = await resolve(session, company, rtype, period)
    return _view(ret, await _compute(session, company.id, ret), business_today(ret.settings.get("timezone")))


def _classified(ret: Return, doc: dict, code_id: str | None) -> dict:
    """The classify mark of a company code of the document's side: its id and report tags on
    the document's tax day; 422 for another code or one with no version that day."""
    from celerp.localization.taxcodes import NoRateInForce

    code = next((c for c in side_taxes(ret.settings, doc.get("doc_type")) if c.get("id") == code_id), None)
    if code is None:
        refuse(422, "err_code", code=code_id or "")
    day = tax_day(doc, ret.settings.get("timezone"))
    try:
        snapshot = line_tax(code, day, doc_side(doc.get("doc_type")))
    except NoRateInForce:
        refuse(422, "err_no_rate", code=code.get("name") or code_id, date=day.isoformat())
    return {"code_id": code_id, "report_tags": snapshot.get("report_tags") or []}


async def listing(session, company, rtype: str | None, status: str | None, period: str | None) -> dict:
    """The company's return types (with the problems of any module that could not list them)
    and its stored returns, newest period first, filtered by type, status and period."""
    settings = dict(company.settings or {})
    types, problems = [], []
    for key in sorted(SLOT.registry().rules["return_mapping"]):
        answer = ask("return_mapping", key, settings, "types")
        if answer is NOT_CHECKED:
            problem = catalog_refusal("tax_return.err_types_failed", module=module_name("return_mapping", key))
            problems.append(problem["message"])
        elif answer:
            types.extend(t for t in answer if t["type"] == key)
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company.id, Projection.entity_type == ENTITY))).all()
    returns = [{"type": t, "period": p, "status": state.get("status"), "start": state.get("start"),
                "end": state.get("end")} for entity, state in rows for t, p in [_type_period(entity)]
               if state.get("status")]
    known = {t["type"] for t in types} | {r["type"] for r in returns}
    for name, value, allowed in (("type", rtype, known), ("status", status, STATUSES)):
        if value is not None and value not in allowed:
            refuse(422, "err_filter", filter=name, value=value)
    if period is not None and not _period_text(period):
        refuse(422, "err_filter", filter="period", value=period)
    picked = [r for r in returns if (rtype is None or r["type"] == rtype)
              and (status is None or r["status"] == status) and (period is None or r["period"] == period)]
    picked.sort(key=lambda r: (r["start"] or "", r["type"]), reverse=True)
    message = None if types else catalog_refusal("tax_return.no_module")["message"]
    return {"types": types, "returns": picked, "problems": problems, "message": message}


def _period_text(value: str) -> bool:
    return 0 < len(value) <= 40 and all(ch.isalnum() or ch in "-_." for ch in value)
