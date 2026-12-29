# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tax returns: the country compliance module names the return types, their periods and boxes
(``return_mapping``) and writes the file an authority takes (``return_exporter``); core sums the
issued documents' tax snapshots into the boxes by report tag.

Placement: a line's taxes count in the period its document's own issue entries post in and come
off in the one their reversal posts in (the tax day for a document with no issue entry), a credit
note or debit note signed negative; a cash-basis tax counts by the share of it that fell due in the
period (cash_basis.share_due_in). A line whose tax has no code or category is unclassified until the
return classifies it with a company code (its report tags, amounts unchanged) or excludes it;
those marks are the return's own events, so totals, snapshots and journal entries never change.

The tax a row counts is what its document's entries moved on the tax accounts in the period, so
the boxes, the excluded lines and the settlements add up to the accounts' movement; tax moved with
no document to carry it is a line the return classifies or excludes like any other, unless it
left the tax account for the bank, a payable or the other tax account (_compute).

Every figure a return shows comes from one function (``_compute``), and its digest covers what is
filed and where: the period's dates, the module's boxes, each box's figures, the reconciliation,
the placed lines and the marks. Filing or amending is refused when any of them moved since the
return was prepared. Filing records the figures once and moves the lock date to the period end
when that is later; an amendment adds new figures beside the filed ones."""
from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

from celerp.accounting_roles import AccountRole as R, catalog_refusal
from celerp.compliance import operations
from celerp.compliance.answers import SUBMITTED
from celerp.compliance.entries import NOT_CHECKED, ask, keys, module_name, module_version, rule_version, serving
from celerp.events.engine import emit_event, keyed_event, request_fingerprint, write_period_lock
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.projections.handlers.tax_return import (ANSWER_FACTS, HISTORY_EVENTS, dropped_at_restore,
                                                 fold_submission_event, recorded_message)
from celerp.output.doc_print import fmt_money
from celerp.services.account_roles import line_roles
from celerp.services.business_time import business_today
from celerp.services.company_settings import RETURNS_HELD
from celerp.services.cash_basis import share_due_in
from celerp.services.journal_accounts import BALANCE_SHEET_TYPES, chart_access
from celerp.services.ledger_rows import journal_rows
from celerp.services.line_taxes import amounts_holding_line_tax, discounted_line_amounts, line_has_tax, line_tax_definition
from celerp.services.money import (money_net, money_value, money_total, allocate_pro_rata, doc_rate, require_line_amount, round_money, split_to_base,
                                   to_decimal, to_stored_float)
from celerp.services.payments import VOIDED
from celerp.tax_regimes import cash_basis_key, charged, doc_side, doc_sign, line_tax, self_assessed, side_taxes, tax_day, tax_entries, withheld_on_document

ENTITY = "tax_return"
STATUSES = ("prepared", "filed", "amended")
REASON_MAX = 500
_DOC_TYPES = ("invoice", "credit_note", "bill", "debit_note")
_UNISSUED = (None, "draft", "void")
SUBMISSION_KINDS = ("filed", "amended")
_OUT, _IN = R.TAX_OUTPUT.value, R.TAX_INPUT.value
_HELD = R.TAX_WITHHELD_PAYABLE.value  # what a bill withholds: in the boxes, on no tax account they reconcile to
_GAP_PARTS = ("boxes", "excluded", "settled")
_INTERNAL = ("roles", "posted")
# The way out of tax in no box (_compute ``unboxed``), by what put it there: the step that ends
# in filing, then the one a submitted return takes (it is amended, never filed again).
_NO_BOX_STEPS = {
    ("credit", False): "tax_return.no_box_step_credit", ("credit", True): "tax_return.no_box_step_credit_amend",
    ("unmark", False): "tax_return.no_box_step_unmark", ("unmark", True): "tax_return.no_box_step_unmark_amend",
}
BOX_AMOUNTS = ("base", "tax")  # a box's figures
BOX_FIELDS = ("box", "label", *BOX_AMOUNTS)  # one box as a return shows and records it
# What a person states of a submission made elsewhere (``record``), beside its figures: the one
# list the record request (routers.tax_returns.External) and the return page's form both take.
RECORD_FIELDS = ("kind", "submitted_on", "reference", "acknowledgement", "outcome", "amends", "reconciled", "target")


def canonical_reference(text: str) -> str:
    """The one form an identifier the tax authority gave a submission (its reference or
    acknowledgement) is compared in, and held in when a person states it (the record form, an
    operation's answer): as typed, without the invisible formatting characters and the spacing
    around or repeated between its words that a paste from the authority's receipt brings, so one
    id typed two ways, or held as a module gave it, identifies one submission (``_identify``). Letters keep their case and width: an authority's id may tell
    them apart. Empty when nothing but spacing was typed."""
    return " ".join("".join(c for c in text if unicodedata.category(c) != "Cf").split())
# The return's own refusals (``_view`` "refusal") that ``record`` refuses in the same state: while
# one stands nothing can be recorded for the period, so no record is offered.
# What a record request did, by the event its key names: ``new``, a submission it added; else
# (``record_reconciled``) an update of one held, or nothing new.
_RESULTS = {f"{ENTITY}.{kind}": "new" for kind in SUBMISSION_KINDS}
RECORD_REFUSED = ("tax_return.err_period_changed", "tax_return.err_overlap")
_BOX_LINE = ("doc_id", "ref_id", "line_index", "line", "source", "kind", "date", "memo", "entries", "base", "tax")


def refusal(key: str, **params) -> dict:
    """The return refusal ``key`` of the message catalog, with its parameters."""
    return catalog_refusal(f"tax_return.{key}", **params)


def refuse(status: int, key: str, **params):
    raise HTTPException(status_code=status, detail=refusal(key, **params))


def entity_id(rtype: str, period: str) -> str:
    return f"{ENTITY}:{rtype}:{period}"


def _type_period(entity: str) -> tuple[str, str]:
    rtype, period = entity[len(ENTITY) + 1:].rsplit(":", 1)
    return rtype, period


@dataclass(frozen=True)
class Return:
    """One return of a company: its type and period, its dates (the ones it was filed with once
    a filing is stored, else the module's), the module's boxes, the company's settings, what is
    stored for it (an empty dict before any event), where its newest filing stands with the tax
    authority (None when none was sent) and the dates the module's calendar gives the period now
    (``calendar``; the stored ones with no module in use)."""
    type: str
    period: str
    start: str
    end: str
    boxes: list
    settings: dict
    stored: dict
    currency: str
    authority: dict | None
    calendar: tuple[str, str]

    @property
    def entity_id(self) -> str:
        return entity_id(self.type, self.period)

    @property
    def submitted(self) -> bool:
        return _stands(self.stored, self.authority)


def _stands(stored: dict, authority: dict | None) -> bool:
    """Whether a return stands as submitted: filed or amended, unless the tax authority rejected
    the filing itself. A rejected filing was never accepted, so it is filed again, not amended;
    a rejected amendment leaves the accepted return it amends standing."""
    status = stored.get("status")
    return status in SUBMISSION_KINDS and not (status == "filed" and (authority or {}).get("state") == "rejected")


def _module_failed(rtype: str, settings: dict):
    refuse(409, "err_module_failed", module=module_name("return_mapping", rtype, settings), type=rtype)


def periods(settings: dict, rtype: str, today) -> list[dict]:
    """The module's periods of ``rtype``, newest first; 422 when the company has no such type."""
    answer = ask("return_mapping", rtype, settings, "periods", rtype, today)
    if answer is None:
        refuse(422, "err_type", type=rtype)
    if answer is NOT_CHECKED:
        _module_failed(rtype, settings)
    return answer


async def _stored(session, company_id, entity: str) -> dict:
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity})
    return dict(row.state) if row is not None and row.entity_type == ENTITY else {}


def _answer(row) -> dict:
    """Where an operation stands at its newest row: the authority's message and ids."""
    return {"operation": row.operation_id, "state": row.state, "message": row.response or "",
            "ids": json.loads(row.authority_ref or "{}")}


def _acknowledgement(submission: dict) -> str | None:
    """The acknowledgement a person recorded for a stored submission (stated with a submission
    made elsewhere, or added later to one sent from here), as given; None when none was."""
    return ((submission.get("external") or {}).get("acknowledgement")
            or (submission.get("supplement") or {}).get("acknowledgement") or None)


async def _sent(session, company_id, entity: str, stored: dict) -> list[dict]:
    """Every submission of the return the authority was sent, oldest first, where each stands:
    first each ``return`` operation of the company no stored submission names (a rejected filing
    another filing replaced), then each stored submission in its order (filed, then amendments),
    each read once: its operation at its newest state where the company holds it, else the answer
    the return keeps for it (a restored company: ``end_unsent`` carries every unanswered one as an
    operation the company holds, so an operation is never without one), else, for one made
    elsewhere and recorded with no operation, the answer the person stated, else (filed or
    amended by hand, sent by no operation) no answer (``state`` None). A submission whose
    operation the company does not hold and whose answer it never kept stands unanswered
    (``outcome_unknown``). Each carries the stored submission's immutable id (``submission``;
    None for an operation no stored submission names) and, when a person recorded one, its
    ``acknowledgement`` (``_acknowledgement``), which is no id the authority answered with."""
    live = {o.operation_id: _answer(await operations.newest(session, company_id, o.operation_id))
            for o in await operations.for_document(session, company_id, entity) if o.kind == "return"}
    submissions = _submissions(stored)
    named = {s.get("operation_id") for s in submissions}
    sent = [{**answer, "submission": None} for operation, answer in live.items() if operation not in named]
    for s in submissions:
        if s.get("operation_id") in live:
            answer = live[s["operation_id"]]
        elif s.get("operation_id"):
            answer = s.get("authority") or {"operation": s["operation_id"], "state": "outcome_unknown",
                                            "message": "", "ids": {}}
        elif s.get("external"):
            answer = {"operation": None, "state": s["external"]["outcome"], "message": "",
                      "ids": {"reference": s["external"]["reference"]}}
        else:
            answer = {"operation": None, "state": None, "message": "", "ids": {}}
        ack = _acknowledgement(s)
        sent.append({**answer, "submission": s.get("submission"), **({"acknowledgement": ack} if ack else {})})
    return sent


def _accepted(sent: list[dict]) -> dict | None:
    """The return's effective submission (``_sent``), the one an amendment corrects: the newest
    the authority accepted, or filed or amended by hand (sent by no operation, it stands with no
    answer); None while there is none. A rejected or unanswered one never is."""
    return next((s for s in reversed(sent)
                 if s["state"] == "accepted" or (s["operation"] is None and s["state"] is None)), None)


async def _authority(session, company_id, entity: str, stored: dict) -> dict | None:
    """Where the return's newest submission stands with the authority, or None when none was
    sent or the newest was filed or amended by hand (no answer: an older one never shows through it)."""
    newest = next(reversed(await _sent(session, company_id, entity, stored)), None)
    return newest if newest and newest["state"] is not None else None


async def answered(session, company, operation_id: str, actor=None) -> None:
    """Keep the authority's newest answer to a ``return`` operation on the return it submitted,
    so a backup, which carries no operation, still says what the authority accepted."""
    first = await operations.opening(session, company.id, operation_id)
    if first is None or first.kind != "return":
        return
    newest = await operations.newest(session, company.id, operation_id)
    await emit_event(session, company_id=company.id, entity_id=first.document_id, entity_type=ENTITY,
                     event_type="tax_return.answered", actor_id=actor, location_id=None, source="api",
                     idempotency_key=f"{operation_id}:answered:{newest.seq}", metadata_={},
                     data={**_answer(newest), "date": business_today((company.settings or {}).get("timezone")).isoformat()})


async def end_unsent(session, company) -> None:
    """A restored company has sent nothing (its backup carries no statutory operation). A
    submission the authority accepted stays as the return holds its answer; one sent from here
    it rejected comes back as never filed, so it is filed again from the copy, and one a person
    recorded stays, rejected, so its answer can be corrected (``dropped_at_restore``). One it never answered may be
    held by the authority all the same: it is carried as the copy's own operation with no answer
    (``operations.carry_operation``, frozen with the figures the backup holds), which the
    submission names from then on (``tax_return.carried``, with the source company's operation
    where the answer can be looked up, the same one however many copies of copies it passed
    through), so nothing files or amends it again until the answer is recorded."""
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company.id, Projection.entity_type == ENTITY)
        .order_by(Projection.entity_id))).all()
    today = business_today((company.settings or {}).get("timezone")).isoformat()
    for entity, state in rows:
        submissions = [s for s in _submissions(state) if s.get("operation_id")]
        for s in submissions:
            if (s.get("authority") or {}).get("state") in SUBMITTED:
                continue
            operation = await operations.carry_operation(
                session, company.id, document_id=entity, kind="return", series=f"return:{state['type']}",
                number=state["period"], module=state["module"], module_version=state["filed"]["module_version"],
                submission={k: v for k, v in s.items() if k not in ("operation_id", "authority")})
            await emit_event(session, company_id=company.id, entity_id=entity, entity_type=ENTITY,
                             event_type="tax_return.carried", actor_id=None, location_id=None, source="restore",
                             idempotency_key=uuid.uuid4().hex, metadata_={},
                             data={"source": s["operation_id"], "operation": operation, "date": today})
        if any(dropped_at_restore(s) for s in submissions):
            await emit_event(session, company_id=company.id, entity_id=entity, entity_type=ENTITY,
                             event_type="tax_return.restored", actor_id=None, location_id=None, source="restore",
                             idempotency_key=uuid.uuid4().hex, metadata_={}, data={"date": today})


def _cited(sent: dict | None) -> dict | None:
    """An earlier submission as a later one cites it to the module: its operation, where it
    stands with the authority, the ids the authority gave it and, apart from them and only when
    a person recorded one, its ``acknowledgement``, which tells it from another submission with
    the same reference."""
    return sent and {"operation_id": sent["operation"], "state": sent["state"], "authority_ids": sent["ids"],
                     **({"acknowledgement": sent["acknowledgement"]} if "acknowledgement" in sent else {})}


def _module_off(rtype: str, stored: dict) -> dict:
    """The refusal of a return whose module is not in use: it can only be read."""
    return catalog_refusal("tax_return.err_module_off", module=stored.get("module_name") or stored.get("module") or rtype)


async def resolve(session, company, rtype: str, period: str, *, live: bool = True) -> Return:
    """The return of ``rtype`` for ``period``. With ``live`` its module must be in use (409
    naming the stored module otherwise); without, a stored return reads with no module."""
    settings = dict(company.settings or {})
    stored = await _stored(session, company.id, entity_id(rtype, period))
    authority = await _authority(session, company.id, entity_id(rtype, period), stored)
    currency = str(settings.get("currency") or "USD").upper()
    if serving("return_mapping", rtype, settings) is None:
        if not stored:
            refuse(422, "err_type", type=rtype)
        if live:
            raise HTTPException(status_code=409, detail=_module_off(rtype, stored))
        dates = (stored.get("start", ""), stored.get("end", ""))
        return Return(rtype, period, *dates, [], settings, stored, currency, authority, dates)
    row = next((p for p in periods(settings, rtype, business_today(settings.get("timezone")))
                if p["period"] == period), None)
    if row is None:
        refuse(422, "err_period", period=period, type=rtype)
    boxes = ask("return_mapping", rtype, settings, "boxes", rtype)
    if boxes is NOT_CHECKED or boxes is None:
        _module_failed(rtype, settings)
    calendar = (row["start"], row["end"])
    # A statutory filing keeps the period it was filed for, whatever the calendar says later.
    dates = (stored["start"], stored["end"]) if stored.get("filed") else calendar
    return Return(rtype, period, *dates, boxes, settings, stored, currency, authority, calendar)


def _period_changed(ret: Return) -> dict | None:
    """The refusal of a submission of a return filed for other dates than the module's calendar
    gives its period now (the filing keeps them; nothing is submitted against the new ones), else None."""
    if ret.calendar == (ret.start, ret.end):
        return None
    return catalog_refusal("tax_return.err_period_changed", type=ret.type, period=ret.period, start=ret.start,
                           end=ret.end, now_start=ret.calendar[0], now_end=ret.calendar[1])


async def _docs(session, company_id) -> dict[str, dict]:
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string().in_(_DOC_TYPES)))).all()
    return dict(sorted(rows))


def _issued(doc: dict) -> bool:
    """Whether a document's taxes are listed where its entries post: issued, or voided out of a
    locked period (its issue entries stay listed where they post, its reversal comes off where it
    posts, ``reversed_on``)."""
    return doc.get("status") not in _UNISSUED or (doc.get("status") == "void" and bool(doc.get("reversed_on")))


def _in_flight(doc: dict, ret: Return) -> bool:
    """Whether a governed document was sent to the tax authority on a tax day of the period and
    the books do not stand as the authority's answer leaves it: the authority has not answered its
    issue, or accepted it and its posting was refused, so its taxes join the period's once it
    posts; or it cancelled the document and the void in the books was refused, so its taxes leave
    the period's once it is voided."""
    facts = doc.get("legal_facts")
    if not facts or (doc.get("finalized") and not facts.get("void_refused")):
        return False
    day = tax_day({**doc, **(doc.get("statutory_issue") or {})}, ret.settings.get("timezone")).isoformat()
    return ret.start <= day <= ret.end


def _as_carried(doc: dict, restated, ret: Return) -> dict:
    """The document at the rate it carried in the period. A credit note the legacy settlement
    brought to its invoice's rate keeps the rate it replaced in every period that ends before the
    day its rate true-up entry is dated on (auto_je.rate_restatements): a quarter filed before the
    settlement keeps its figures, and from that day the note is read at its rate now (_rerated
    lists what that changes for the weight listed earlier)."""
    if restated is None or ret.end >= restated.day:
        return doc
    return {**doc, "conversion_rate": restated.rate}


def _rerated(doc_id: str, doc: dict, restated, ret: Return, marks: dict, cur: str,
             left: dict[str, Decimal]) -> list[dict]:
    """The legacy settlement's re-rate of a credit note (auto_je.rate_restatements) in a period
    that reads the note at its rate now, as rows of the note's own lines named by its rate
    true-up entry (kind "rate"): in the period that entry is dated in, the base difference (base
    at the new rate less base at the replaced rate) for the issue weight the earlier periods
    listed at the replaced rate, with no tax of its own, as the true-up moves none; and in any
    such period, the tax that issue entries posted at the replaced rate moved there beyond the
    note's rows at the new rate (a void and restore after the re-rate: the reversal at the
    posted rate, the re-issue at the new rate), taken off ``left`` so it never becomes an
    adjustment listing the same difference again. So the filed periods and the open one list
    together what one unfiled period holding the same entries lists."""
    if restated is None or ret.end < restated.day:
        return []
    listed = sum(weight for day, weight in restated.carried if day < ret.start) if ret.start <= restated.day else 0
    here = sum(weight for day, weight in restated.carried if ret.start <= day <= ret.end)
    if not listed and not here:
        return []
    rows = _rows(doc_id, doc, ret, marks, Decimal(1), {})[0]
    was = {**doc, "conversion_rate": restated.rate}

    def delta(key: str) -> list[Decimal]:
        values = [row[key] for row in rows]
        return [new - old for new, old in zip(_converted(values, doc_id, doc, cur), _converted(values, doc_id, was, cur))]

    base, tax = delta("base"), delta("tax")
    posted: list[dict] = [{} for _ in rows]
    for role in (_OUT, _IN):
        on = [n for n, row in enumerate(rows) if role in row["roles"] and tax[n]]
        due = round_money(-here * money_total(tax[n] for n in on), cur)
        take = (due if abs(due) <= abs(left[role]) else left[role]) if due * left[role] > 0 else Decimal(0)
        if take:
            for n, share in zip(on, allocate_pro_rata(take, [abs(tax[n]) for n in on], cur)):
                posted[n][role] = to_stored_float(share)
            left[role] = money_net(left[role], take)
    out = []
    for n, row in enumerate(rows):
        value = _money(listed * base[n], cur)
        taken = next((posted[n][role] for role in row["roles"] if role in posted[n]), 0.0)
        if value or taken:
            out.append({**row, "kind": "rate", "date": restated.day, "entries": [restated.entry],
                        "base": value, "tax": taken, "posted": posted[n]})
    return out


def _unclassified(tax: dict) -> bool:
    return not tax.get("code_id") or not tax.get("category")


def _money(value: Decimal, currency: str) -> float:
    return to_stored_float(round_money(value, currency))


def _line_ids(doc_id: str, doc: dict) -> list[str]:
    """Each line's stable name: its own line id (document_lines; an older line without one, the
    id fill_line_ids derives for it). A mark is kept under it, never the line's position, so it
    decides the line it was made on through any later edit of the document (reorder, insert,
    remove, reissue) or stops applying when that line is gone. The shipping and the document
    taxes, one each per document, are named by their source (_sources)."""
    from celerp.services.document_lines import fill_line_ids

    held = {"line_items": doc.get("line_items") or []}
    fill_line_ids(held, doc_id)
    return [line["line_id"] for line in held["line_items"] if isinstance(line, dict)]


def _sources(doc: dict, dcur: str) -> list[tuple[int, str, Decimal, list[dict]]]:
    """Every tax a document charges as (position, source, base, taxes), from the tax lists its
    entry books (doc_tax_lists): each line at its index, then the shipping and the document
    taxes at the two positions after the last line. A tax holding no base of its own applies to
    its line's amount less its share of the header discount, to the shipping, or (a document tax)
    to the lines' discounted total. A tax charged from a bare rate, a line's (line_tax_definition)
    or the header's where nothing else is taxed (document_money), is a tax with no code there, so
    it is listed to classify and never spread over the other lines' boxes."""
    from celerp.tax_regimes import doc_tax_lists, rate_tax

    lines = [line for line in doc.get("line_items") or [] if isinstance(line, dict)]
    for line in lines:
        require_line_amount(line, dcur)
    amounts = discounted_line_amounts(lines, doc.get("discount_amount") or 0, dcur)
    names = ["line"] * len(lines) + ["shipping", "document"]
    bases = [*amounts, to_decimal(doc.get("shipping") or 0), money_total(amounts)]
    held = [tax_entries(taxes) for taxes in doc_tax_lists(doc)]
    if doc.get("prices_include_tax"):
        bases[:len(lines)] = amounts_holding_line_tax(lines, amounts, held[-1])
    rates = [*(line_tax_definition(line)[1] for line in lines), 0, 0]
    if not held[-1] and not any(line_has_tax(line) for line in lines):
        rates[-1] = to_decimal(doc.get("tax_rate") or 0)
    for n, rate in enumerate(rates):
        if rate:
            amount = rate_tax(bases[n], rate, dcur, bool(doc.get("prices_include_tax")))
            held[n] = [{"rate": to_stored_float(rate), "amount": to_stored_float(amount)}]
            if doc.get("prices_include_tax"):
                bases[n] = money_net(bases[n], amount)
    return [(n, *source) for n, source in enumerate(zip(names, bases, held))]


async def _compute(session, company_id, ret: Return) -> dict:
    """The return's figures as the books stand: placed tax rows, box totals, unclassified and
    excluded lines, missing withholding certificates, the reconciliation to the tax accounts
    and the digest of them all with the period's dates and the module's box definitions;
    ``overlap``, the period of a submitted return of the type whose dates meet this one's.

    The tax figures come from the posted tax lines of the period (_movement), never beside them:
    what a return document's entries moved on a tax role is spread over its rows there
    (_to_books), and what is left (goods returned later, a correction) becomes rows of its own
    lines (_adjustments); what moved with no document is a line the user classifies or excludes
    (_entry_rows), except tax taken off the account against anything but income or expense (paid
    from the bank, moved to a payable, offset with the other tax account), which settles it. So
    boxes, excluded lines and settlements add up to the movement, and the rows in no box hold
    what they fall short by (_unboxed)."""
    from celerp.services.auto_je import issue_postings, opening_held_ids, rate_restatements, tax_roles
    tz, cur = ret.settings.get("timezone"), ret.currency
    marks = ret.stored.get("marks") or {}
    out: tuple[list, list, list] = ([], [], [])
    placed, unclassified, excluded = out
    certificates, in_flight, unposted = [], [], []
    settled = {_OUT: Decimal(0), _IN: Decimal(0)}
    ledger, records = await _movement(session, company_id, ret)
    docs = await _docs(session, company_id)
    held = await opening_held_ids(session, company_id)
    postings = await issue_postings(session, company_id)
    restated = await rate_restatements(session, company_id)
    for doc_id, doc in docs.items():
        doc = _as_carried(doc, restated.get(doc_id), ret)
        # A document the opening balances hold was issued before these books: none of its tax is here.
        record, issued = records.pop(doc_id, None), _issued(doc) and doc_id not in held
        if _in_flight(doc, ret):
            in_flight.append(str(doc["legal_facts"].get("number") or doc.get("ref_id") or doc_id))
        # Tax withheld at a payment belongs to the payment's day, whenever its document was issued.
        placed.extend(await _payment_rows(session, company_id, doc_id, doc, ret))
        if doc_side(doc.get("doc_type")) == "sales":
            missing = _certificates_missing(doc_id, doc, ret)
            for row, value in zip(missing, _converted([row["amount"] for row in missing], doc_id, doc, cur)):
                row["amount"] = to_stored_float(value)
            certificates.extend(missing)
        if not issued and record is None:
            continue
        accrual, share = Decimal(0), {}
        if issued:
            # Listed where its own issue entries post and come off where their reversals post, so a
            # document restored after its period was locked is listed in the open period with its
            # entries, taxed lines or not. One no issue entry stands behind (books kept without
            # entries) is placed on its tax day and comes off on the day its void reversal is dated.
            days = postings.get(doc_id)
            if days is None:
                days = [(tax_day(doc, tz).isoformat(), 1), (str(doc.get("reversed_on") or ""), -1)]
            accrual = Decimal(sum(weight for day, weight in days if ret.start <= day <= ret.end))
        if any(t.get("cash_basis") for *_, taxes in _sources(doc, _doc_currency(doc, cur)) for t in taxes):
            share = await share_due_in(session, company_id, ret.settings, doc_id, doc, (ret.start, ret.end))
        rows = _rows(doc_id, doc, ret, marks, accrual, share if issued else {})
        # Movement taking the document's tax back is the lines' it names, or the user's to place
        # (_adjustments); the rest is the document's own, spread over its rows.
        moved = {role: money_net(amount, money_total(record["lines"][role].values()))
                 for role, amount in record["moved"].items()} if record else {}
        left = _to_books(doc_id, doc, cur, [row for group in rows for row in group], moved)
        if issued:
            rows[0].extend(_rerated(doc_id, doc, restated.get(doc_id), ret, marks, cur, left))
        # A tax stated only on the document (a synced invoice's) is in no row, so it is read from the
        # roles its entry books. Its entry posted without it when the invoice was issued before the
        # tax was known.
        stated = accrual and doc_id in postings and any(
            role in (_OUT, _IN) for tax in tax_roles(doc) for role in tax.books)
        if (record is None or not record["moved"]) and (stated or any(left.values())):
            # Tax on a role in the period with no entry behind it: its rows would not reconcile, so
            # none is placed and the filing names the document (_unfileable).
            unposted.append(str(doc.get("ref_id") or doc_id))
        else:
            for group, mine in zip(out, rows):
                group.extend(mine)
            if record is not None and (any(left.values()) or any(record["lines"].values())):
                # Leftover movement on the side's tax role belongs to the lines whose tax goes there
                # untagged: never a cash-basis code's, whose every line on the account it is due on
                # names it and is placed by its share (share_due_in).
                _adjustments(doc_id, doc, cur, _rows(doc_id, doc, ret, marks, Decimal(1), dict.fromkeys(share, Decimal(0))),
                             left, record, marks, out)
    for key, record in records.items():
        for role in (r for r in (_OUT, _IN) if r in record["moved"]):
            amount = round_money(record["moved"][role], cur)
            line = max(amount, round_money(record["written_off"][role], cur)) if amount < 0 else amount
            settled[role] = money_total((settled[role], amount - line))
            if line:
                _entry_rows(key, record["memo"] or key, 0, None, {role: line}, record, marks, out, kind="entry")
    for row in placed:
        if _HELD in row["roles"]:  # its boxes reconcile to no tax account
            row["roles"], row["posted"] = (), {}
    boxes, in_box = [], set()
    for box in ret.boxes:
        lines: dict[tuple, dict] = {}
        for n, row in enumerate(placed):
            if set(row["tags"]) & set(box.get("tags") or []):
                in_box.add(n)
                key = (row["doc_id"], row["line_index"], "entries" in row, row.get("kind"))
                if key in lines:
                    lines[key]["tax"] = _money(to_decimal(lines[key]["tax"]) + to_decimal(row["tax"]), cur)
                else:
                    lines[key] = {k: row[k] for k in _BOX_LINE if k in row}
        boxes.append({"box": box["box"], "label": box["label"], "lines": list(lines.values()),
                      "base": _money(money_total(to_decimal(r["base"]) for r in lines.values()), cur),
                      "tax": _money(money_total(to_decimal(r["tax"]) for r in lines.values()), cur)})
    reconciliation = _reconciliation(ret, [placed[n] for n in sorted(in_box)], excluded, ledger, settled)
    unboxed = _unboxed([row for n, row in enumerate(placed) if n not in in_box], reconciliation, docs, tz)
    digest = hashlib.sha256(json.dumps(
        {"type": ret.type, "period": ret.period, "start": ret.start, "end": ret.end, "definitions": ret.boxes,
         "boxes": boxes, "reconciliation": reconciliation, "placed": placed, "unclassified": unclassified,
         "marks": marks},
        sort_keys=True, default=str).encode()).hexdigest()
    for row in (*unclassified, *excluded):
        for key in _INTERNAL:
            row.pop(key, None)
    return {"boxes": boxes, "unclassified": unclassified, "excluded": excluded, "unboxed": unboxed,
            "certificates_missing": certificates, "in_flight": in_flight, "unposted": unposted,
            "reconciliation": reconciliation,
            "digest": digest, "overlap": await _overlap(session, company_id, ret)}


def _unboxed(rows: list[dict], reconciliation: dict, docs: dict[str, dict], tz: str | None) -> list[dict]:
    """The rows holding the tax the boxes fall short of the tax accounts by, each with what it
    holds on each tax account (``held``; ``tax`` shows one account's, never both added) and its
    way out (``step``: a code the user classified the line with comes off by unmarking it, a
    document's own code by a credit note). With nothing left unclassified the rows of an account
    hold exactly its gap in ``reconciliation``; an account with no gap has none.

    ``rows`` are the placed rows in no box. Rows of one cause (the report tags that reach no box
    and their step) net by record: a record taking tax off again (a credit note) takes it off the
    record it names (original_doc_id), then off the same contact's record holding that much,
    then off the oldest. So a record credited in full is not listed, and one credited in part is
    listed with what it still holds.

    A supply that books no tax (zero-rated, exempt) cannot show in a tax account's gap, so a
    return is complete in its bases by the same rule: a row whose report tags reach no box and
    whose entries move no tax is listed with the base it holds (_base_only), netted as above."""
    listed: dict[tuple, dict] = {}
    measures = [(role, lambda row, role=role: row["posted"].get(role)) for role in (_OUT, _IN)
                if _gap(reconciliation[role])]
    for role, amount_of in (*measures, (None, lambda row: row["base"] if _base_only(row) else 0)):
        causes: dict[tuple, dict[str, list[dict]]] = {}
        for row in rows:
            if amount_of(row):
                step = "unmark" if row.get("classified") else "credit"
                causes.setdefault((tuple(row["tags"]), step), {}).setdefault(row["doc_id"], []).append(row)
        for (_, step), records in causes.items():
            net = {key: money_total(to_decimal(amount_of(row)) for row in mine)
                   for key, mine in records.items()}
            sign = (money_total(net.values()) > 0) - (money_total(net.values()) < 0)
            oldest = sorted(records, key=lambda key: (
                tax_day(docs[key], tz).isoformat() if key in docs else records[key][0]["date"],
                str(records[key][0]["ref_id"]), key))
            holds = {key: net[key] * sign for key in oldest if net[key] * sign > 0}
            for key in oldest:
                take, doc = -net[key] * sign, docs.get(key) or {}
                if take <= 0:
                    continue
                take = _take(holds, str(doc.get("original_doc_id") or ""), take)
                same = next((k for k in holds if holds[k] == take
                             and docs.get(k, {}).get("contact_id") == doc.get("contact_id")), "")
                for target in (same, *holds):
                    take = _take(holds, target, take)
            for key, left in holds.items():
                mine = [row for row in records[key] if to_decimal(amount_of(row)) * sign > 0]
                gone = money_total(to_decimal(amount_of(row)) for row in mine) * sign - left
                for row in mine:
                    amount = to_decimal(amount_of(row)) * sign
                    cut = min(gone, amount)
                    gone = money_net(gone, cut)
                    if amount == cut:
                        continue
                    line = listed.setdefault((key, row["line_index"], "entries" in row, step), {
                        **{k: row[k] for k in _BOX_LINE if k in row}, "step": step, "held": {}})
                    if role is None:
                        line["base"] = to_stored_float((amount - cut) * sign)
                    else:
                        line["held"][role] = to_stored_float(
                            to_decimal(line["held"].get(role) or 0) + (amount - cut) * sign)
    return [{**line, "tax": next(iter(line["held"].values()), 0.0)} for line in listed.values()]


def _base_only(row: dict) -> bool:
    """Whether a placed row reports a base and no booked tax: it names report tags and its
    entries move the tax accounts it posts to by nothing."""
    return bool(row["tags"] and row["roles"]) and not any(to_decimal(v) for v in row["posted"].values())


def _take(holds: dict[str, Decimal], key: str, amount: Decimal) -> Decimal:
    """Take up to ``amount`` off what ``key`` holds, in place; what could not be taken."""
    part = min(amount, holds.get(key) or Decimal(0))
    if part:
        holds[key] -= part
    return amount - part


def _doc_currency(doc: dict, cur: str) -> str:
    return str(doc.get("currency") or cur).upper()


def _rows(doc_id: str, doc: dict, ret: Return, marks: dict, accrual: Decimal,
          share: dict[tuple[str | None, str | None], Decimal]) -> tuple[list[dict], list[dict], list[dict]]:
    """One document's return rows in its own currency, as (placed, unclassified, excluded): each
    tax at ``accrual`` (the weight of its issue entries in the period: +1 for each posting in it,
    -1 for each reversal in it, the tax day for a document with no issue entry; a credit or debit
    note signed negative), a cash-basis tax at its code's ``share`` (the share of it due in the period) when its
    issue held it pending, else at ``accrual``; a row is dropped only at a factor of 0; a tax with no
    code or category unclassified unless the line is marked. A tax withheld at payment is in no row
    here: the document only names it, and the payment that withholds it lists it (_payment_rows)."""
    placed, unclassified, excluded = [], [], []
    side, sign = doc_side(doc.get("doc_type")), doc_sign(doc.get("doc_type"))
    dcur, side_role = _doc_currency(doc, ret.currency), (_OUT if side == "sales" else _IN,)
    ids = _line_ids(doc_id, doc)
    for index, source, source_base, taxes in _sources(doc, dcur):
        line = ids[index] if index < len(ids) else source
        mark = marks.get(f"{doc_id}:{line}")
        loose = [t for t in taxes if _unclassified(t)]
        if loose and accrual and (mark is None or mark["kind"] == "exclude"):
            row = {"doc_id": doc_id, "ref_id": doc.get("ref_id"), "line_index": index, "line": line,
                   "source": source, "base": _money(sign * accrual * source_base, dcur), "roles": side_role}
            if mark is None:
                unclassified.append({**row, "tax": _money(sign * accrual * money_total(
                    t.get("amount") or 0 for t in loose), dcur)})
            else:
                excluded.append({**row, "side": side, "reason": mark["reason"], "tax": _money(sign * accrual * money_total(
                    t.get("amount") or 0 for t in loose if charged(t)), dcur)})
        for tax in taxes:
            if tax.get("withholding_point") == "payment":
                continue
            tags, marked = tax.get("report_tags") or [], {}
            if _unclassified(tax):
                if not (mark and mark["kind"] == "classify"):
                    continue
                tags, marked = mark["report_tags"], {"classified": True}
            factor = share.get(cash_basis_key(tax), accrual) if tax.get("cash_basis") else accrual
            if not factor:
                continue
            base = source_base if tax.get("base") is None else to_decimal(tax["base"])
            placed.append({"doc_id": doc_id, "ref_id": doc.get("ref_id"), "line_index": index, "line": line,
                           "source": source, "side": side,
                           "tags": sorted(tags), "roles": _posts_to(side, tax, ret.settings),
                           "base": _money(sign * base * factor, dcur),
                           "tax": _money(sign * to_decimal(tax.get("amount") or 0) * factor, dcur), **marked})
    return placed, unclassified, excluded


def _posts_to(side: str, tax: dict, settings: dict) -> tuple[str, ...]:
    """The tax roles a tax's entries move, as auto_je books it: a self-assessed tax those
    self_assessed_books gives its side (both on a purchase, none on a sale), a charged tax its side's (a code naming its own account only when that account
    serves the role, _tax_line), a tax a bill withholds the withheld tax payable, the withholding of a sale none
    (its goods come back on a credit note, a document with rows of its own)."""
    if self_assessed(tax):
        from celerp.services.auto_je import self_assessed_books
        books = {role.value for role in self_assessed_books(side == "purchase")}
        return tuple(role for role in (_OUT, _IN) if role in books)
    if withheld_on_document(tax):
        return (_HELD,) if side == "purchase" else ()
    if not charged(tax):
        return ()
    role = _OUT if side == "sales" else _IN
    account = tax.get("account")
    if account and role not in line_roles(settings, {"account": account}):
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


def _to_books(doc_id: str, doc: dict, cur: str, rows: list[dict], moved: dict[str, Decimal]) -> dict[str, Decimal]:
    """Put one document's return rows in the company's currency, in place, and return what its
    entries moved on each tax role in the period beyond them. The tax a row's entries move on a
    tax role (its ``roles``) is its share of what the document's own entries moved on that role
    in the period (``moved``), split by the rows' tax (allocate_pro_rata), so the boxes hold the
    tax as booked, at the posting's rate and rounding; ``posted`` keeps the share per role. Rows
    that cannot take the movement (none moved, or rows of both signs) convert at the document's
    rate and the difference is left over. Bases and every other tax (withholding) convert at the
    document's rate (_converted)."""
    left = {role: round_money(moved.get(role) or 0, cur) for role in (_OUT, _IN)}
    own = [to_decimal(row["tax"]) for row in rows]
    for row, value in zip(rows, _converted([row["base"] for row in rows], doc_id, doc, cur)):
        row["base"], row["posted"] = to_stored_float(value), {}
    plain = [n for n, row in enumerate(rows) if not {_OUT, _IN} & set(row["roles"])]
    for n, value in zip(plain, _converted([own[n] for n in plain], doc_id, doc, cur)):
        rows[n]["tax"] = to_stored_float(value)
    for role in (_OUT, _IN):
        group = [n for n, row in enumerate(rows) if role in row["roles"]]
        if not group:
            continue
        weights, amount = [own[n] for n in group], left[role]
        if amount and any(weights) and all(w * amount >= 0 for w in weights):
            shares = allocate_pro_rata(amount, [abs(w) for w in weights], cur)
        else:
            shares = _converted(weights, doc_id, doc, cur)
        for n, share in zip(group, shares):
            rows[n]["posted"][role] = to_stored_float(share)
        left[role] = money_net(left[role], money_total(shares))
    for row in rows:
        if row["posted"]:
            row["tax"] = row["posted"][row["roles"][0]]
    return left


def _adjustments(doc_id: str, doc: dict, cur: str, lines: tuple[list[dict], list[dict], list[dict]],
                 left: dict[str, Decimal], record: dict, marks: dict, out: tuple[list, list, list]) -> None:
    """What a document's entries moved on a tax role in the period beyond its rows there (goods
    returned to the supplier of an earlier bill, a correction dated later), as rows of the
    document's own tax ``lines`` (its whole rows, kept in their own list), one row per line for
    both roles, each base the same share of the line's base as its tax. Movement whose entry lines
    name the document line it takes tax back from (_movement ``lines``) belongs to that line's rows
    on the role (by their tax, for a line with several codes there), never to another line's. The
    rest (``left``, and what entries taking tax back moved naming no line) is spread over the lines posting to the role by their tax only when they all
    place alike (the same list and report tags), so the spread moves nothing between boxes. The withheld
    tax a return to the supplier takes back is a share of what the whole bill withheld (BillOwed.kept), so
    it is spread over every code that withheld, whatever their boxes. What
    no row can carry is an entry row (_entry_rows), which the user classifies or excludes."""
    flat = [(k, row) for k, rows in enumerate(lines) for row in rows]
    tax = _converted([row["tax"] for _, row in flat], doc_id, doc, cur)
    base = _converted([row["base"] for _, row in flat], doc_id, doc, cur)
    made: dict[int, dict] = {}
    rest: dict[str, Decimal] = {}

    def give(role: str, amount: Decimal, takers: list[int]) -> None:
        if not takers:
            rest[role] = money_total((rest.get(role, Decimal(0)), amount))
            return
        for n, part in zip(takers, allocate_pro_rata(amount, [abs(tax[n]) for n in takers], cur)):
            posted = made.setdefault(n, {**flat[n][1], "date": record["day"], "memo": record["memo"],
                                         "entries": record["entries"], "posted": {}})["posted"]
            posted[role] = to_stored_float(money_total((posted.get(role, 0), part)))

    for role in (_OUT, _IN, _HELD):
        on = [n for n, (_, row) in enumerate(flat) if role in row["roles"] and tax[n]]
        for line, amount in sorted((n, v) for n, v in record["lines"][role].items() if n is not None):
            if amount := round_money(amount, cur):
                give(role, amount, [n for n in on if flat[n][1]["source"] == "line" and flat[n][1]["line_index"] == line])
        if amount := round_money(money_total((left.get(role, Decimal(0)), record["lines"][role].get(None, Decimal(0)))), cur):
            alike = role == _HELD or len({(flat[n][0], tuple(flat[n][1].get("tags") or ())) for n in on}) == 1
            give(role, amount, on if alike else [])
    rest.pop(_HELD, None)  # on no tax account: with no code left to place it there is nothing to reconcile
    for n, row in sorted(made.items()):
        row["tax"] = next(row["posted"][role] for role in row["roles"] if role in row["posted"])
        row["base"] = to_stored_float(round_money(base[n] * to_decimal(row["tax"]) / tax[n], cur))
        out[flat[n][0]].append(row)
    if rest:
        _entry_rows(doc_id, doc.get("ref_id") or doc_id, len(_sources(doc, _doc_currency(doc, cur))),
                    doc_side(doc.get("doc_type")), rest, record, marks, out)


def _entry_rows(key: str, ref: str, offset: int, side: str | None, amounts: dict[str, Decimal], record: dict,
                marks: dict, out: tuple[list, list, list], kind: str | None = None) -> None:
    """Tax a record's entries moved on a role with no line of a document to carry it, one row per
    role at ``offset`` (output, then input), in the list its mark puts it: unclassified until the
    user classifies it (placed under the code's report tags) or excludes it. A mark names the row
    by its role ("entry:<role>"), never its position, which moves with the document's lines. ``side`` is the
    document's, else the role's (output tax a sale's, input tax a purchase's)."""
    placed, unclassified, excluded = out
    for role, amount in amounts.items():
        index, line = offset + (0 if role == _OUT else 1), f"entry:{role}"
        row = {"doc_id": key, "ref_id": ref, "line_index": index, "line": line, "source": "entry",
               "side": side or ("sales" if role == _OUT else "purchase"), "date": record["day"],
               "memo": record["memo"], "entries": record["entries"], "base": 0.0,
               "tax": to_stored_float(amount), "roles": (role,), "posted": {role: to_stored_float(amount)}}
        if kind:
            row["kind"] = kind
        mark = marks.get(f"{key}:{line}")
        if mark is None:
            unclassified.append(row)
        elif mark["kind"] == "exclude":
            excluded.append({**row, "reason": mark["reason"]})
        else:
            placed.append({**row, "tags": sorted(mark["report_tags"]), "classified": True})


async def _payment_rows(session, company_id, doc_id: str, doc: dict, ret: Return) -> list[dict]:
    """The tax withheld on the document's payments (doc_money.payment_withheld) as placed rows in
    the company's currency, one per code of a payment under the report tags the payment keeps:
    listed on the payment's day, and taken off on the day its void posts. They post to no output
    or input tax account. The tax is what the payment's entry booked, shared by its codes; the
    bases, and the tax of a payment with no entry, convert at the document's rate."""
    from celerp.services.auto_je import payment_void_days, payment_withheld_booked
    rows, offset = [], len(_sources(doc, _doc_currency(doc, ret.currency))) + 2  # after the entry rows (_entry_rows)
    for payment in doc.get("payments") or []:
        if not isinstance(payment, dict) or not payment.get("withheld") or payment.get("status") not in ("active", VOIDED):
            continue
        paid = str(payment.get("payment_date") or "")[:10]
        weight = int(ret.start <= paid <= ret.end)
        if payment["status"] == VOIDED:
            days = await payment_void_days(session, company_id, doc_id, payment["index"]) or [paid]
            weight -= sum(ret.start <= day <= ret.end for day in days)
        if not weight:
            continue
        amounts = [to_decimal(held.get("amount") or 0) for held in payment["withheld"]]
        booked = await payment_withheld_booked(session, company_id, doc_id, payment["index"], ret.settings)
        taxes = allocate_pro_rata(booked, amounts, ret.currency) if booked else _converted(amounts, doc_id, doc, ret.currency)
        for held, tax in zip(payment["withheld"], taxes, strict=True):
            index = offset + len(rows)
            base, tax = weight * _converted([held.get("base") or 0], doc_id, doc, ret.currency)[0], weight * tax
            rows.append({"doc_id": doc_id, "ref_id": doc.get("ref_id"), "line_index": index,
                         "line": f"payment:{payment['index']}", "source": "payment", "kind": "payment",
                         "side": doc_side(doc.get("doc_type")), "tags": sorted(held.get("report_tags") or []),
                         "roles": (), "posted": {}, "base": to_stored_float(base), "tax": to_stored_float(tax)})
    return rows


def _certificates_missing(doc_id: str, doc: dict, ret: Return) -> list[dict]:
    """The withholding a customer kept back on a payment in the period with no certificate."""
    return [{"doc_id": doc_id, "ref_id": doc.get("ref_id"), "payment_date": payment.get("payment_date"),
             "code_id": held.get("code_id"), "amount": held.get("amount")}
            for payment in doc.get("payments") or [] if isinstance(payment, dict)
            and payment.get("status") == "active" and ret.start <= str(payment.get("payment_date") or "")[:10] <= ret.end
            for held in payment.get("withheld") or [] if not held.get("certificate_file_id")]


async def _movement(session, company_id, ret: Return) -> tuple[dict[str, Decimal], dict[str, dict]]:
    """The tax accounts' movement in the period by role, output as credits and input as debits:
    the whole, and each record's (its entries' ``record_id``, else the entry's own id) with its
    entries, its last day and its first entry's memo, read in date order so the figures repeat.
    ``written_off`` is the part of what an entry took off a tax role that its income and expense
    lines (the chart's account types) took up: tax written off, never tax paid or offset. ``lines``
    is the part of ``moved`` that entries taking the document's tax back (takes_back_tax) moved, by
    role and the document line each of their lines names (DOC_LINE): it belongs to that line's box
    alone; under None, what names no line, which is never the document's own tax (_adjustments).
    The withheld tax payable (_HELD) is in ``lines`` alone, for what those entries took back."""
    from celerp.services.auto_je import DOC_LINE, takes_back_tax
    ledger = {_OUT: Decimal(0), _IN: Decimal(0)}
    records: dict[str, dict] = {}
    chart = chart_access()
    result = {row["code"] for row in await chart.list_accounts(session, company_id)
              if row["account_type"] not in BALANCE_SHEET_TYPES} if chart else set()
    for entity, entry, day in sorted(await journal_rows(session, company_id, days=(ret.start, ret.end)),
                                     key=lambda found: (found[2], found[0])):
        moved, named, to_result = {}, {}, Decimal(0)
        back = takes_back_tax(str(entry.get("record_id") or ""), entity)
        for line in entry.get("entries") or []:
            net = to_decimal(line.get("debit") or 0) - to_decimal(line.get("credit") or 0)
            roles = line_roles(ret.settings, line)
            for role, signed in ((_OUT, -net), (_IN, net)):
                if role in roles:
                    moved[role] = money_total((moved.get(role, Decimal(0)), signed))
                    if back or line.get(DOC_LINE) is not None:
                        n = None if line.get(DOC_LINE) is None else int(line[DOC_LINE])
                        by = named.setdefault(role, {})
                        by[n] = money_total((by.get(n, Decimal(0)), signed))
            if back and _HELD in roles:
                named.setdefault(_HELD, {})[None] = money_total((named.get(_HELD, {}).get(None, Decimal(0)), -net))
            if line.get("account") in result:
                to_result = money_total((to_result, net))
        if not moved and not named:
            continue
        record = records.setdefault(str(entry.get("record_id") or entity), {
            "moved": {}, "written_off": {_OUT: Decimal(0), _IN: Decimal(0)},
            "lines": {_OUT: {}, _IN: {}, _HELD: {}}, "entries": [], "day": day, "memo": entry.get("memo")})
        for role, by in named.items():
            for n, amount in by.items():
                record["lines"][role][n] = money_total((record["lines"][role].get(n, Decimal(0)), amount))
        if entity not in record["entries"]:
            record["entries"].append(entity)
        record["day"] = max(record["day"], day)
        # Output tax comes off by a debit, so income or expense takes it up by a credit; input tax the reverse.
        for role, taken_up in ((_OUT, to_result), (_IN, -to_result)):
            if role in moved:
                ledger[role] = money_total((ledger[role], moved[role]))
                record["moved"][role] = money_total((record["moved"].get(role, Decimal(0)), moved[role]))
                record["written_off"][role] += min(Decimal(0), max(moved[role], taken_up))
    return ledger, records


def _reconciliation(ret: Return, rows: list[dict], excluded: list[dict], ledger: dict[str, Decimal],
                    settled: dict[str, Decimal]) -> dict:
    """By tax account, the tax the boxes' rows and the excluded lines booked on it (their
    ``posted`` shares) and what settled it, beside its movement in the period. The return files
    only while the three add up to the movement (_unreconciled)."""
    def booked(group: list[dict], role: str) -> Decimal:
        return money_total(to_decimal(row["posted"].get(role) or 0) for row in group)

    return {name: {"boxes": _money(booked(rows, role), ret.currency),
                   "excluded": _money(booked(excluded, role), ret.currency),
                   "settled": _money(settled[role], ret.currency),
                   "ledger": _money(ledger[role], ret.currency)}
            for name, role in (("tax_output", _OUT), ("tax_input", _IN))}


def _gap(side: dict) -> Decimal:
    """What one tax account of the reconciliation moved beyond its boxes, excluded lines and settlements."""
    return to_decimal(side["ledger"]) - money_total(to_decimal(side[k]) for k in _GAP_PARTS)


def _unreconciled(figures: dict) -> dict | None:
    """The first side (output, then input tax) whose boxes, excluded lines and settlements do not
    add up to its tax account's movement in the period, as the refusal's figures; None when every
    side does."""
    for side in figures["reconciliation"].values():
        if _gap(side):
            return {"boxes": to_stored_float(to_decimal(side["ledger"]) - _gap(side)), "ledger": side["ledger"]}
    return None


def _no_box(ret: Return, refs: list[str], step: str) -> dict:
    """The refusal naming records whose tax reaches no box, with the step that takes it off."""
    return catalog_refusal("tax_return.err_no_box", refs=", ".join(dict.fromkeys(refs)),
                           step=catalog_refusal(_NO_BOX_STEPS[step, ret.submitted], start=ret.start, end=ret.end,
                                                place=catalog_refusal("page.period_lock")))


def _unfileable(ret: Return, figures: dict) -> dict | None:
    """Why the figures cannot be submitted, as the refusal's detail; None when they can. The one
    evaluation a filing and an amendment read (``_filing_refused``): an invoice of the period sent to the
    tax authority whose answer the books do not follow yet (``_in_flight``: the figures would change
    once they do, and the filing would lock its day), a line left unclassified, an issued document whose tax
    never reached the books (``unposted``: its rows are not placed), boxes that do not add up to
    the tax accounts (_unreconciled) or a line that reaches no box (_unboxed), naming each record
    whose tax reaches no box and its way out."""
    if figures["in_flight"]:
        return catalog_refusal("tax_return.err_in_flight", refs=", ".join(figures["in_flight"]))
    if figures["unclassified"]:
        return catalog_refusal("tax_return.err_unclassified", refs=", ".join(dict.fromkeys(
            str(u["ref_id"] or u["doc_id"]) for u in figures["unclassified"])))
    if figures["unposted"]:
        return catalog_refusal("tax_return.err_unposted", refs=", ".join(figures["unposted"]))
    gap = _unreconciled(figures)
    steps: dict[str, list[str]] = {}
    for row in figures["unboxed"]:
        steps.setdefault(row["step"], []).append(str(row["ref_id"] or row["doc_id"]))
    details = [_no_box(ret, refs, step) for step, refs in steps.items()]
    if gap:
        details.insert(0, catalog_refusal("tax_return.err_unreconciled",
                                          **{k: fmt_money(v, ret.currency) for k, v in gap.items()}))
    if not details:
        return None
    detail = details[0]
    if details[1:]:
        detail["also"] = details[1:]
    return detail


async def _filing_refused(session, company_id, ret: Return, figures: dict, today, action: str) -> dict | None:
    """Why the return cannot be filed (``action`` "file") or amended ("amend"), as the refusal's
    detail; None when it can. The one evaluation its readiness (``_view``), its filing and its
    amendment read. Both: the module's calendar now gives the period other dates than it was
    filed with (``_period_changed``). A filing: the period has not ended, the return stands as
    submitted, or a submitted return of the type covers its dates (``overlap``: it is amended
    there, never filed again). An amendment: the authority
    has not answered the newest submission. Both: the figures cannot be submitted
    (``_unfileable``), or what the return's module would send could not be sent
    (``operations.submission_refusal``: its return transport not running, no readable credential).
    A period of a company written from a copy is filed and amended the same way, with the person's
    confirmation of the authority's records (``_confirmed``), which answers none of these."""
    if changed := _period_changed(ret):
        return changed
    if action == "file" and ret.end >= today.isoformat():
        return catalog_refusal("tax_return.err_not_ended", period=ret.period, end=ret.end)
    if action == "file" and (refused := _standing_refusal(ret, figures["overlap"])):
        return refused
    if refused := _unfileable(ret, figures):
        return refused
    if action == "amend" and ret.authority and ret.authority["state"] in operations.OPEN_STATES:
        return catalog_refusal("tax_return.err_unanswered")
    module = _module(ret)["module"]
    return await operations.submission_refusal(session, company_id, module, "return") if module else None


def _submissions(stored: dict) -> list[dict]:
    """The return's stored submissions, oldest first: the filing, then its amendments."""
    return [s for s in (stored.get("filed") or {}, *(stored.get("amendments") or [])) if s]


def _taxpayer(ret: Return) -> list:
    """The company's tax identities that can have been in force in the return's period: every
    row valid from a day no later than its end (``tax_ids``, as the localization stores them)."""
    rows = [r for r in ret.settings.get("tax_ids") or [] if isinstance(r, dict)]
    return sorted([r.get("scheme"), r.get("number"), r.get("valid_from")] for r in rows
                  if str(r.get("valid_from") or "") <= ret.end)


async def _recovery(session, company_id, ret: Return) -> dict | None:
    """What a person confirms before filing or amending a period of a company written from a
    copy (``RETURNS_HELD``), else None: every period whose current or stored dates end before
    the business day of the write, when the authority may hold a submission the copy does not.
    The day of the write and the day the copy was made (None when unknown), the submissions
    the return holds, the id of the one an amendment corrects (``accepted``, ``_accepted``), and
    the fingerprint a request names: of the company, the taxpayer identities of the period, the
    return and its dates (filed, stored and the calendar's now), the write, the module, every
    submission by its id with where it stands and the authority's ids, and each correction of
    what was recorded about one (``record_reconciled`` with facts; a receipt changes nothing). Only the system's stamp decides; no setting
    the company edits afterwards removes it, and a change to any of these makes it another."""
    marker = ret.settings.get(RETURNS_HELD)
    if not marker or min(ret.end, ret.stored.get("end") or ret.end) >= marker["before"]:
        return None
    sent = await _sent(session, company_id, ret.entity_id, ret.stored)
    history = [{k: s.get(k) for k in ("submission", "operation_id", "restored_from", "date", "external")}
               for s in _submissions(ret.stored)]
    corrected = [k for k, data in (await session.execute(select(LedgerEntry.idempotency_key, LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == ret.entity_id,
        LedgerEntry.event_type == f"{ENTITY}.record_reconciled").order_by(LedgerEntry.id))).all() if data["facts"]]
    scope = {"owner": str(company_id), "taxpayer": _taxpayer(ret), "type": ret.type,
             "return": ret.entity_id, "dates": sorted({ret.calendar, (ret.start, ret.end),
                                                     (ret.stored.get("start") or ret.start, ret.stored.get("end") or ret.end)}),
             "generation": marker.get("generation"), "module": _module(ret)["module"] or ret.stored.get("module"),
             "sent": [[s["operation"], s["state"], s["ids"]] for s in sent], "history": history,
             **({"corrections": corrected} if corrected else {})}
    return {"day": marker["before"], "made": marker.get("made"), "generation": marker.get("generation"),
            "submissions": sent, "accepted": (_accepted(sent) or {}).get("submission"),
            "fingerprint": request_fingerprint(scope)}


async def _reviewed(session, company_id, ret: Return, given: str | None, key: str) -> dict | None:
    """The recovered period (``_recovery``) a request was made in, named by the fingerprint
    ``given`` the person reviewed; None for any other period. 409 (``key``) when what stands now
    is another (another submission, answer, taxpayer identity, write from a copy, return or
    dates), with it to review."""
    recovery = await _recovery(session, company_id, ret)
    if recovery is not None and given != recovery["fingerprint"]:
        raise HTTPException(status_code=409, detail={
            **refusal(key, period=ret.period, day=recovery["made"] or recovery["day"]),
            "recovery": recovery})
    return recovery


async def _confirmed(session, company_id, ret: Return, reconciled: str | None) -> dict | None:
    """The confirmation a filing or amendment of a recovered period (``_reviewed``) records:
    that the authority's records match the ones shown; None for any other period. 409 when the
    person gave none (``err_reconcile``) or one of records that have changed since
    (``err_reconcile_stale``)."""
    recovery = await _reviewed(session, company_id, ret, reconciled,
                               "err_reconcile" if reconciled is None else "err_reconcile_stale")
    return recovery and {"fingerprint": recovery["fingerprint"], "generation": recovery["generation"],
                         "at": datetime.now(timezone.utc).isoformat()}


def _refuse_unfileable(detail: dict | None) -> None:
    """409 with the detail of ``_filing_refused``, when there is one."""
    if detail is not None:
        raise HTTPException(status_code=409, detail=detail)


def _submission(stored: dict) -> dict:
    """The newest submission of a return's stored state: its last amendment, else the filing;
    empty while nothing is filed."""
    return (_submissions(stored) or [{}])[-1]


def _marks(ret: Return) -> list[str]:
    """The keys of the marks in force, as a submission records the ones its figures used."""
    return sorted(ret.stored.get("marks") or {})


async def _view(session, company_id, ret: Return, figures: dict | None, today) -> dict:
    """The return as a route answers it: the live figures, else (module not in use) the
    figures last recorded. ``fileable`` (before it stands as submitted) and ``amendable`` (after)
    are true exactly when that action would go through; ``refusal`` is why it would not
    (``_filing_refused``, or ``_module_off``). ``restored_from`` names the source company's
    operation of a newest submission a restored copy carries with no answer (``end_unsent``).
    ``recovery`` is what a filing or amendment confirms (``_recovery``), None when it asks none."""
    stored = ret.stored
    base = {"type": ret.type, "period": ret.period, "start": ret.start, "end": ret.end,
            "status": stored.get("status"), "submitted": ret.submitted, "filed": stored.get("filed"),
            "amendments": stored.get("amendments") or [], "module_name": stored.get("module_name"),
            "authority": ret.authority, "restored_from": _submission(stored).get("restored_from"),
            "recovery": await _recovery(session, company_id, ret)}
    if figures is None:
        refused = _module_off(ret.type, stored)
        shown = {"digest": stored.get("digest"), "boxes": (_submission(stored) or stored).get("boxes") or [],
                 "unclassified": [], "excluded": [], "unboxed": [], "certificates_missing": [], "in_flight": [],
                 "unposted": [], "reconciliation": None, "unreconciled": None, "overlap": None}
    else:
        refused = await _filing_refused(session, company_id, ret, figures, today, "amend" if ret.submitted else "file")
        shown = {**figures, "unreconciled": _unreconciled(figures), "boxes": _figures(figures)}
    return {**base, **shown, "fileable": not ret.submitted and refused is None,
            "amendable": ret.submitted and refused is None, "refusal": refused}


async def read(session, company, rtype: str, period: str, box: str | None = None) -> dict:
    """The return's figures, or one box's lines when ``box`` names one."""
    ret = await resolve(session, company, rtype, period, live=False)
    today = business_today(ret.settings.get("timezone"))
    figures = await _compute(session, company.id, ret) if ret.boxes else None
    if box is None:
        return await _view(session, company.id, ret, figures, today)
    found = next((b for b in (figures or {}).get("boxes") or [] if b["box"] == box), None)
    if found is None:
        refuse(422, "err_box", box=box, type=rtype)
    return {"box": box, "label": found["label"], "lines": found["lines"]}


async def _record(session, company, user_id, ret: Return, event: str, data: dict, *, key: str | None = None,
                  request: dict | None = None) -> None:
    """Record ``event`` on the return, dated the company's business day unless ``data`` gives
    its ``date``; under ``key`` bound to ``request`` when the event has an identity a repeat
    resolves to (``keyed_event``)."""
    await emit_event(session, company_id=company.id, entity_id=ret.entity_id, entity_type=ENTITY,
                     event_type=f"{ENTITY}.{event}", actor_id=user_id, location_id=None, source="api",
                     idempotency_key=key or uuid.uuid4().hex,
                     metadata_={"request": request_fingerprint(request)} if request else {},
                     data={"date": _today(ret), **data})


def _today(ret: Return) -> str:
    """The company's business day, the date a return's events carry."""
    return business_today(ret.settings.get("timezone")).isoformat()


def _module(ret: Return) -> dict:
    """The module that answers the company for the return's type, by name and display name."""
    return {"module": serving("return_mapping", ret.type, ret.settings),
            "module_name": module_name("return_mapping", ret.type, ret.settings)}


def _figures(figures: dict) -> list[dict]:
    """The boxes as a return shows and records them: each box's summary, without its lines."""
    return [{k: b[k] for k in BOX_FIELDS} for b in figures["boxes"]]


async def prepare(session, company, user_id, rtype: str, period: str) -> dict:
    """The return's figures, recorded when they differ from the last recorded ones."""
    ret = await resolve(session, company, rtype, period)
    figures = await _compute(session, company.id, ret)
    if figures["digest"] != ret.stored.get("digest"):
        await _record(session, company, user_id, ret, "prepared", {
            "type": rtype, "period": period, "start": ret.start, "end": ret.end, "digest": figures["digest"],
            "boxes": _figures(figures), **_module(ret)})
        await session.commit()
        ret = await resolve(session, company, rtype, period)
    return await _view(session, company.id, ret, figures, business_today(ret.settings.get("timezone")))


def _current(ret: Return, figures: dict, digest: str) -> None:
    """409 "prepare again" unless ``digest`` is both the live digest and the one last recorded."""
    if not (digest == figures["digest"] == ret.stored.get("digest")):
        refuse(409, "err_stale")


def _standing_refusal(ret: Return, overlap: str | None) -> dict | None:
    """Why a write cannot make ``ret`` stand as submitted (``_stands``), as the refusal's detail;
    None when it can: a return of its type stands over the dates it was filed with (``overlap``,
    ``_overlap``), or ``ret`` itself stands (a second submission standing in one return). The one
    decision of every write that turns a return from not standing to standing (a filing, one
    recorded as made elsewhere, a rejected filing's answer corrected to accepted); never asked
    of a write that keeps a return standing or takes it out of standing."""
    if ret.submitted or overlap:
        return catalog_refusal("tax_return.err_overlap", type=ret.type, period=ret.period if ret.submitted else overlap)
    return None


async def _overlap(session, company_id, ret: Return) -> str | None:
    """The period of a return of the same type that stands as submitted (``_stands``) and whose
    dates meet this one's."""
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == ENTITY,
        Projection.entity_id.startswith(f"{ENTITY}:{ret.type}:", autoescape=True)))).all()
    for entity, s in rows:
        if (s.get("start", "") <= ret.end and s.get("end", "") >= ret.start
                and _stands(s, await _authority(session, company_id, entity, s))):
            return s.get("period")
    return None


async def _submit(session, company, user_id, ret: Return, event: str, data: dict, boxes: list[dict],
                  digest: str | None, *, key: str, request: dict, confirmed: dict | None = None,
                  external: dict | None = None) -> str | None:
    """Record a submission (the filing or an amendment) with its boxes and, for figures calculated
    here (named by their ``digest``), the marks in force (None for ones stated as submitted elsewhere).
    When the return's module has a ``return`` transport the submission opens the ``return``
    operation, which freezes these figures and is what the scheduler sends; its id is recorded on the event and
    answered (None without a transport). The operation says whether it amends (``amendment``:
    a filing, also one filed again after a rejection, does not) and cites the return's earlier
    submissions (``_cited``; None where there is none): ``previous``, the newest, and
    ``accepted``, the effective one an amendment amends (``_accepted``). The event carries its
    key as the submission's immutable id (``submission``), whatever later restores it. The
    person's confirmation of a recovered period (``_confirmed``) is kept on the event, never sent.
    One made with the authority elsewhere (``external``, ``record``) sends nothing: its operation
    opens at the answer the person states (``operations.record_operation``)."""
    module, operation_id = _module(ret)["module"], None
    # A new original establishes the return it files: its type, period and dates.
    period = {"type": ret.type, "period": ret.period, "start": ret.start, "end": ret.end} if event == "filed" else {}
    submitted = {"date": _today(ret), **data, **period, "boxes": boxes, "digest": digest,
                 "marks": _marks(ret) if digest else None}
    if module and operations.awaits_transport(module, "return") and external:
        operation_id = await operations.record_operation(
            session, company.id, document_id=ret.entity_id, kind="return", series=f"return:{ret.type}",
            number=ret.period, module=module, module_version=module_version(module),
            actor=str(user_id) if user_id else None, state=external["outcome"], reference=external["reference"])
    elif module and operations.awaits_transport(module, "return"):
        earlier = await _sent(session, company.id, ret.entity_id, ret.stored)
        operation_id = await operations.open_operation(
            session, company.id, document_id=ret.entity_id, kind="return", series=f"return:{ret.type}",
            number=ret.period, module=module, module_version=module_version(module),
            actor=str(user_id) if user_id else None,
            submission={**submitted, "type": ret.type, "period": ret.period, "amendment": event == "amended",
                        "previous": _cited(next(reversed(earlier), None)),
                        "accepted": _cited(_accepted(earlier))})
    await _record(session, company, user_id, ret, event, {
        **submitted, "submission": key, "operation_id": operation_id, **({"reconciled": confirmed} if confirmed else {}),
        **({"external": external} if external else {})}, key=key, request=request)
    return operation_id


async def _submitted(session, company, ret: Return, event: str, idempotency_key: str, request: dict):
    """The identity of one submission request and the answer to it when it was already made:
    the event key and bound request ``_submit`` records it under, the event it wrote and the
    return as it stands with the operation first opened (both None for a request not made before). The key names one
    filing or amendment forever (``keyed_event``): sent again, however late and whatever was
    submitted or answered since, it is that submission; with another request it is refused."""
    identity = {"key": f"{ENTITY}:submission:{idempotency_key}",
                "request": {**request, "return": ret.entity_id, "event": event}}
    stored = await keyed_event(session, company.id, identity["key"], identity["request"])
    if stored is None:
        return identity, None, None
    figures = await _compute(session, company.id, ret) if ret.boxes else None
    return identity, stored, {**await _view(session, company.id, ret, figures, business_today(ret.settings.get("timezone"))),
                      "operation_id": await _own_operation(session, company.id, ret, stored.data.get("operation_id"))}


async def _own_operation(session, company_id, ret: Return, operation_id: str | None) -> str | None:
    """The company's own ``return`` operation of this return that carries the submission first
    opened as ``operation_id``: that one where the company holds it, whether or not the return
    still shows it (a filing the authority rejected and the return filed again since), else the
    one a restore carried it as (``tax_return.carried`` keeps the first id as ``restored_from``).
    None where the company holds no ``return`` operation of this return for it (a restored copy
    of a submission the authority answered, or one it rejected)."""
    if operation_id is None:
        return None
    first = await operations.opening(session, company_id, operation_id)
    if first is None:
        for s in _submissions(ret.stored):
            if s.get("restored_from") == operation_id:
                first = await operations.opening(session, company_id, s.get("operation_id"))
                break
    return first.operation_id if first and (first.document_id, first.kind) == (ret.entity_id, "return") else None


def _filing(ret: Return) -> dict:
    """What a filing records of the module that answers it: its names, version and the rules of the period."""
    module = _module(ret)
    return {**module, "module_version": module_version(module["module"]) if module["module"] else "",
            "rule_version": rule_version(module["module"], date.fromisoformat(ret.end)) if module["module"] else None}


def _lock_through(company, ret: Return, user_id) -> None:
    """Move the company's lock date to the period end when that is later; never back."""
    lock = (company.settings or {}).get("lock_date")
    if not lock or ret.end > lock:
        write_period_lock(company, ret.end, user_id)


def _request(request: dict, reconciled: str | None) -> dict:
    """A submission's request as its key is bound to it: with the confirmation only when given,
    so a request that gives none is bound as it always was."""
    return {**request, **({"reconciled": reconciled} if reconciled is not None else {})}


async def file(session, company, user_id, rtype: str, period: str, digest: str, idempotency_key: str,
               reconciled: str | None = None) -> dict:
    """Record the filed figures (``_submit``, whose operation id is answered as ``operation_id``);
    the lock date moves to the period end when that is later. The filing is the one its
    ``idempotency_key`` names (``_submitted``). A filing the tax authority rejected is filed
    again the same way, under a new key, as a new filing. A recovered period files with the
    person's confirmation ``reconciled`` (``_confirmed``) and every check any filing passes."""
    ret = await resolve(session, company, rtype, period)
    identity, _, answer = await _submitted(session, company, ret, "filed", idempotency_key,
                                        _request({"digest": digest}, reconciled))
    if answer is not None:
        return answer
    confirmed = await _confirmed(session, company.id, ret, reconciled)
    today = business_today(ret.settings.get("timezone"))
    figures = await _compute(session, company.id, ret)
    _refuse_unfileable(await _filing_refused(session, company.id, ret, figures, today, "file"))
    _current(ret, figures, digest)
    operation_id = await _submit(session, company, user_id, ret, "filed", _filing(ret), _figures(figures), digest,
                                 **identity, confirmed=confirmed)
    _lock_through(company, ret, user_id)
    await session.commit()
    return {**await _view(session, company.id, await resolve(session, company, rtype, period), figures, today),
            "operation_id": operation_id}


def _reason(reason: str | None) -> str:
    text = (reason or "").strip()
    if not text or len(text) > REASON_MAX:
        refuse(422, "err_reason", limit=REASON_MAX)
    return text


async def amend(session, company, user_id, rtype: str, period: str, reason: str | None, digest: str,
                idempotency_key: str, reconciled: str | None = None) -> dict:
    """Record new figures beside the filed ones, with the reason (``_submit``, whose operation id
    is answered as ``operation_id``); the filed event stays as it is. The amendment is the one
    its ``idempotency_key`` names (``_submitted``); one the authority rejected is sent again
    under a new key, as a new amendment. A new amendment is refused (409) while the authority
    has not answered the return's newest submission, and a return whose filing the authority
    rejected has nothing to amend (409): it is filed again. A recovered period is amended with
    the person's confirmation ``reconciled`` (``_confirmed``)."""
    ret = await resolve(session, company, rtype, period)
    text = _reason(reason)
    identity, _, answer = await _submitted(session, company, ret, "amended", idempotency_key,
                                        _request({"digest": digest, "reason": text}, reconciled))
    if answer is not None:
        return answer
    if not ret.submitted:
        refuse(409, "err_nothing_filed")
    confirmed = await _confirmed(session, company.id, ret, reconciled)
    figures = await _compute(session, company.id, ret)
    today = business_today(ret.settings.get("timezone"))
    _current(ret, figures, digest)
    _refuse_unfileable(await _filing_refused(session, company.id, ret, figures, today, "amend"))
    operation_id = await _submit(session, company, user_id, ret, "amended", {"reason": text}, _figures(figures), digest,
                                 **identity, confirmed=confirmed)
    await session.commit()
    return {**await _view(session, company.id, await resolve(session, company, rtype, period), figures, today),
            "operation_id": operation_id}


def _boxes_given(boxes: list[dict], currency: str) -> list[dict]:
    """Boxes as a person typed them from a submission made elsewhere, kept as they were
    submitted (the box and label of the time, whatever the module calls them now), each amount
    read at the currency's minor unit (``money_value``: 422 for one finer, not finite or too
    large); 422 for a box given twice."""
    given = [b["box"] for b in boxes]
    if twice := next((box for i, box in enumerate(given) if box in given[:i]), None):
        refuse(422, "err_record_box_twice", box=twice)
    return [{"box": b["box"], "label": b["label"], "base": _money(money_value(b["base"], currency, zero_ok=True), currency),
             "tax": _money(money_value(b["tax"], currency, zero_ok=True), currency)} for b in boxes]


async def _every_submission(session, company_id, ret: Return) -> list[dict]:
    """Every submission the return was ever given, oldest first, read from its events (also one
    no longer stored: a rejected filing another replaced, or a restore dropped), each with what
    became known of it folded as the projection folds it (``fold_submission_event``) and read
    with the answer ``_sent`` reads: its operation at its newest state where the company holds
    it, else the answer the return keeps (none for one never answered). Each carries its
    immutable id, kind and predecessor, how it was made
    (``recorded`` elsewhere and stated here, ``electronic``: sent by an operation, or ``hand``:
    filed here with nothing sent), its operation, the references it is known by (the one stated,
    and each id the authority answered it with) and its acknowledgement, both in their canonical
    form (``canonical_reference``, as a person's statement of them is compared; what is stored
    stays as given), its day, figures and outcome, which of those it holds only as a person stated
    them (``stated``: every one on a recorded submission; on one made here its supplement, the
    acknowledgement and a reference the authority never answered with), whether the return still holds it (``stored``), whether its operation still waits for an
    answer (``unresolved``) and how many corrections it carries (``revision``)."""
    rows = (await session.execute(select(LedgerEntry.event_type, LedgerEntry.idempotency_key, LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == ret.entity_id,
        LedgerEntry.event_type.in_([f"{ENTITY}.{e}" for e in (*SUBMISSION_KINDS, *HISTORY_EVENTS)]))
        .order_by(LedgerEntry.id))).all()
    held = {}
    for event, key, data in rows:
        kind = event.removeprefix(f"{ENTITY}.")
        if kind in SUBMISSION_KINDS:
            held[data.get("submission") or key] = {**deepcopy(data), "submission": data.get("submission") or key,
                                                   "kind": kind}
        else:
            fold_submission_event(list(held.values()), kind, data)
    stored = {s.get("submission") for s in _submissions(ret.stored)}
    sent = await _sent(session, company_id, ret.entity_id, ret.stored)
    live = {s["submission"]: s for s in sent if s["submission"]}
    unnamed = {s["operation"]: s for s in sent if not s["submission"]}
    found = []
    for sid, s in held.items():
        external, supplement = s.get("external") or {}, s.get("supplement") or {}
        answer = live.get(sid) if sid in stored else unnamed.get(s.get("operation_id"), s.get("authority"))
        ids = {k: str(v) for k, v in ((answer or {}).get("ids") or {}).items()}
        provenance = "recorded" if external else "electronic" if s.get("operation_id") else "hand"
        state = (answer or {}).get("state")
        found.append({
            "submission": sid, "kind": s["kind"], "amends": external.get("amends"), "provenance": provenance,
            "operation_id": s.get("operation_id"), "day": s.get("date"), "boxes": s.get("boxes") or [],
            "reference": external.get("reference") or supplement.get("reference") or ids.get("reference"),
            "references": sorted({canonical_reference(r) for r in (external.get("reference"), supplement.get("reference"),
                                                                   *ids.values()) if r} - {""}),
            "acknowledgement": canonical_reference(_acknowledgement(s) or "") or None,
            "outcome": external.get("outcome") if provenance == "recorded" and not s.get("operation_id") else state,
            "stated": _FACTS if provenance == "recorded" else {"acknowledgement", *(() if ids else ("reference",))},
            "stored": sid in stored, "unresolved": provenance != "recorded" and state in operations.OPEN_STATES,
            "revision": len(s.get("corrections") or [])})
    return found


def _canonical(boxes: list[dict]) -> dict:
    """Figures by box identity, as held: the order and labels they are shown with are not what
    was submitted. Both sides were read once already (``_boxes_given`` or ``_figures``, at the
    return's own currency), so they are compared as stored, never read again as typed."""
    return {b["box"]: (to_decimal(b["base"]), to_decimal(b["tax"])) for b in boxes}


_FACTS = frozenset({"reference", "acknowledgement", "submitted_on", "outcome", "boxes"})


def _changes(held: dict, stated: dict) -> tuple[dict, set]:
    """What ``stated`` says of the submission ``held`` (``_every_submission``) that it does not
    already hold, and which of it replaces a fact held (the rest only adds: a reference or
    acknowledgement where none is known, or the answer to an operation still waiting for one).
    An acknowledgement left out keeps the one held. A submission filed by hand here stands with
    no answer, as an accepted one does."""
    changes = {}
    if stated["reference"] not in held["references"]:
        changes["reference"] = stated["reference"]
    if stated.get("acknowledgement") and stated["acknowledgement"] != held["acknowledgement"]:
        changes["acknowledgement"] = stated["acknowledgement"]
    if stated["submitted_on"] != held["day"]:
        changes["submitted_on"] = stated["submitted_on"]
    if stated["outcome"] != (held["outcome"] or ("accepted" if held["provenance"] == "hand" else None)):
        changes["outcome"] = stated["outcome"]
    if _canonical(stated["boxes"]) != _canonical(held["boxes"]):
        changes["boxes"] = stated["boxes"]
    adds = {"reference": not held["references"], "acknowledgement": not held["acknowledgement"],
            "outcome": held["unresolved"]}
    return changes, {k for k in changes if not adds.get(k)}


def _held(found: list[dict]) -> dict:
    """409 detail naming the submissions ``found`` as the person reads them."""
    return {"held": [{k: h[k] for k in ("submission", "kind", "reference", "acknowledgement", "day", "outcome",
                                        "provenance", "stored")} for h in found]}


def _identify(candidates: list[dict], stated: dict, target: str | None) -> tuple[dict | None, bool]:
    """The submission ``stated`` is about (``_every_submission``), None for another one, and
    whether the person named it (``target``: its id, or ``new`` for another submission). Every
    mode compares the held submissions alike, on every identifier stated, the reference and the
    acknowledgement; naming resolves uncertainty and never takes another submission's identity.
    A named id must be one the return was ever given (409 ``err_record_target``), and is refused
    (409 ``err_record_ambiguous``, naming both) when another submission holds the acknowledgement
    it would end with (the one stated, else the one it keeps): references are shared, an
    acknowledgement is one submission's own. With no acknowledgement to tell them apart, a change
    that would leave it holding another submission's reference and every fact that one holds (its
    date, figures and outcome) is refused the same way; an unchanged record against it is not a
    change. Otherwise the one with both identifiers is it; an
    acknowledgement held by a submission the reference does not name (held under another
    reference, or beside the one the reference names) is refused naming each. Else distinctness
    is positive evidence only: a submission is set aside only by an identifier it holds that
    conflicts (another acknowledgement, or another reference), and every other one is plausible,
    one that holds no identifier at all included (filed here by hand, or sent and rejected:
    absence is no evidence). The one plausible match whose facts agree with what is stated is
    it, looked for among the plausible ones sharing an identifier when any do, so a positive
    match is never passed over for one that only lacks identifiers; else another submission
    when every one is set aside, or the person named it another and no plausible match agrees
    (an acknowledgement stated that the match lacks makes it another: the person says so);
    anything else (several plausible matches, one whose facts differ, or an operation still
    waiting for its answer that this may be) is refused naming them, so the person says which.
    The request's kind is no evidence. Never the newest by default."""
    ack = stated.get("acknowledgement")
    if target and target != "new":
        named = next((c for c in candidates if c["submission"] == target), None)
        if named is None:
            refuse(409, "err_record_target")
        final = ack or named["acknowledgement"]
        changed = bool(_changes(named, stated)[0])
        taken = [c for c in candidates if c["submission"] != target and (
            (final and c["acknowledgement"] == final)
            or (not final and changed and stated["reference"] in c["references"] and not _changes(c, stated)[1]))]
        if taken:
            raise HTTPException(status_code=409, detail={
                **refusal("err_record_ambiguous", reference=stated["reference"]), **_held([named, *taken])})
        return named, True
    by_reference = [c for c in candidates if stated["reference"] in c["references"]]
    by_ack = [c for c in candidates if ack and c["acknowledgement"] == ack]
    exact = [c for c in by_reference if c in by_ack]
    if len(exact) == 1:
        return exact[0], False
    if any(c not in by_reference and (by_reference or c["references"]) for c in by_ack):
        found = [c for c in candidates if c in by_reference or c in by_ack]
    else:
        plausible = [c for c in candidates if not (ack and c["acknowledgement"] and c["acknowledgement"] != ack)
                     and not (c["references"] and c not in by_reference)]
        matched = [c for c in plausible if c in by_reference or c in by_ack]
        agreeing = [c for c in matched or plausible if not _changes(c, stated)[1]
                    and not (target == "new" and ack and c["acknowledgement"] != ack)]
        if len(agreeing) == 1:
            return agreeing[0], False
        found = agreeing if target == "new" else plausible or [c for c in candidates if c["unresolved"]]
    if not found:
        return None, False
    raise HTTPException(status_code=409, detail={**refusal("err_record_ambiguous", reference=stated["reference"]),
                                                 **_held(found)})


def _figures_stated(ret: Return, entry: dict, figures: dict) -> tuple[list[dict], str | None]:
    """The figures a record states and their digest, in exactly one way: the boxes as submitted
    elsewhere (``_boxes_given``; no digest: what produced them then is not known), or the
    figures shown confirmed by their ``digest``, which must be the one calculated now (409
    ``err_stale`` otherwise). 422 for both or neither."""
    if entry.get("boxes") is not None and entry.get("figures_confirmed"):
        refuse(422, "err_record_figures_both")
    if entry.get("boxes"):
        return _boxes_given(entry["boxes"], ret.currency), None
    if not entry.get("figures_confirmed") or not entry.get("digest") or entry.get("boxes") is not None:
        refuse(422, "err_record_figures")
    if entry["digest"] != figures["digest"]:
        refuse(409, "err_stale")
    return _figures(figures), figures["digest"]


async def _reconcile(session, company, user_id, role: str, ret: Return, held: dict, stated: dict, named: bool,
                     identity: dict, figures: dict) -> str:
    """Record information about the submission ``held`` (``_identify``) the return already
    holds, as one ``record_reconciled`` event under the request's key, which names it: ``facts``
    empty when nothing is new (a receipt, so the same key always answers it), else the new facts.
    Its id, kind, predecessor and the new-submission rules do not apply: it is no submission.
    A submission made here keeps its frozen figures, its day and the authority's answer (409
    ``err_record_contradicts`` for information that replaces a fact it does not hold as a person
    stated it, ``stated``); it takes the ids the authority never gave it, and a person's later
    statement of them, beside the answer its operation already has (a supplement, never that
    operation's answer), and the answer to its operation still waiting for one only as that answer
    is recorded (``scheduler.record_outcome``: the operation's answer recorded by a person, with
    that permission, ``operations.answer_refusal``); a rejected filing stated accepted makes the
    return stand again, refused (409 ``err_overlap``, ``_standing_refusal``) while another return
    of its type stands over the dates it was filed with; an operation that opened at the answer a
    person stated (``operations.record_operation``) takes their correction only here, beside the
    lineage and lock below. A fact a person stated, replaced (on a recorded submission, or a
    supplement), needs the person to have named it after the warning (409 ``err_record_existing``). An
    answer changed on a submission the return no longer holds, or on one a later submission
    follows, would change what the later ones correct (409 ``err_record_lineage``). A recorded
    submission's operation takes the corrected statement as its newest answer; one whose
    operation a restore left behind (portable backups carry none) is corrected on the answer the
    return keeps for it, with no operation written or required; an original
    that becomes accepted locks the books as a filing does. Answers ``unchanged`` or ``updated``."""
    from celerp.compliance import scheduler
    from celerp.services.permissions import admit_permission

    changes, replaces = _changes(held, stated)
    if replaces - held["stated"]:
        raise HTTPException(status_code=409, detail={**refusal("err_record_contradicts", reference=stated["reference"]),
                                                     **_held([held])})
    if replaces and not named:
        raise HTTPException(status_code=409, detail={**refusal("err_record_existing"), **_held([held])})
    submissions = _submissions(ret.stored)
    if "outcome" in changes and (not held["stored"] or submissions[-1].get("submission") != held["submission"]):
        refuse(409, "err_record_lineage", reference=stated["reference"])
    if "submitted_on" in changes:
        at = [s.get("submission") for s in submissions].index(held["submission"]) if held["stored"] else None
        after = submissions[at - 1].get("date") if at else ""
        before = submissions[at + 1].get("date") if at is not None and at + 1 < len(submissions) else _today(ret)
        if not (after or "") <= stated["submitted_on"] <= min(before, _today(ret)):
            refuse(422, "err_record_day", earliest=after or "--", today=min(before, _today(ret)))
    if held["kind"] == "filed" and changes.get("outcome") == "accepted" and not ret.submitted:
        _refuse_unfileable(_standing_refusal(ret, figures["overlap"]))
    answer = {k: stated[k] for k in ANSWER_FACTS if k in changes} \
        if held["provenance"] == "recorded" or held["unresolved"] else {}
    first =held["operation_id"] and answer and await operations.opening(session, company.id, held["operation_id"])
    if held["operation_id"] and answer and first is None and (
            held["provenance"] != "recorded" or held["outcome"] not in SUBMITTED):
        refuse(409, "err_unanswered")
    if first:
        newest = await operations.newest(session, company.id, held["operation_id"])
        corrected = first.state in SUBMITTED and newest.state in SUBMITTED
        if not corrected and (refused := operations.answer_refusal(newest)):
            raise HTTPException(status_code=409, detail=catalog_refusal("tax_return.err_unanswered")
                                if newest.state in operations.OPEN_STATES else refused)
        if held["provenance"] != "recorded":
            await admit_permission(session, company.id, role, scheduler.OUTCOME_PERMISSION)
        if await scheduler.record_outcome(
                session, held["operation_id"], company.id, stated["outcome"], actor=user_id,
                authority_ids={**json.loads(newest.authority_ref or "{}"), "reference": stated["reference"]},
                message=recorded_message(stated["outcome"], stated["reference"]) or None):
            await session.rollback()
            raise HTTPException(status_code=503, detail=catalog_refusal("compliance.outcome_failed"))
    facts = {k: v for k, v in changes.items() if held["provenance"] == "recorded" or k in ("reference", "acknowledgement")}
    if "boxes" in facts:
        calculated = _figures(figures)
        facts["calculated"] = None if facts["boxes"] == calculated else calculated
    await _record(session, company, user_id, ret, "record_reconciled", {
        "submission": held["submission"], "facts": facts, "recorded_on": _today(ret),
        "recorded_by": str(user_id) if user_id else None}, **identity)
    if held["kind"] == "filed" and changes.get("outcome") == "accepted":
        _lock_through(company, ret, user_id)
    return "updated" if changes else "unchanged"


async def record(session, company, user_id, rtype: str, period: str, key: str, entry: dict, role: str) -> dict:
    """Record a filing or an amendment (``entry["kind"]``) a recovered company (``_recovery``)
    made with the tax authority outside this company, as the person states it: the day it was
    submitted, the authority's reference (and acknowledgement) and answer, and its figures
    (``_figures_stated``, with the ones calculated now beside stated ones that differ). Recording
    converges: in this order, the request its ``key`` names answers as it first did
    (``_submitted``); a request made in another context than the one that stands now is refused
    (409 ``err_record_stale``: the ``reconciled`` fingerprint the person reviewed), as one for a
    period that is not recovered (``err_record_unaffected``); the submission it is about is
    identified (``_identify``); information about one the return already holds updates it
    (``_reconcile``: ``unchanged`` or ``updated``, never another submission and never sent);
    another submission is the return's ordinary ``filed`` or ``amended`` event (``new``),
    dated the day it was submitted and marked ``external`` with who recorded it and when, so it
    stands in its place as any submission does. Nothing is sent: a module with a return transport
    gets an operation that opens at the stated answer (``operations.record_operation``), and the
    answer is kept on the return (``answered``); no journal entry is made. An accepted filing
    locks the books as a filing does. Another submission is refused (409) while the authority
    has not answered the newest submission, for a filing of a period that stands as submitted or
    overlaps one, for an amendment of nothing or of another submission than the effective one
    (``amends``: ``_accepted``, bound by the fingerprint), for a period filed for other dates
    (``_period_changed``), (422) for a day before the newest submission or after today."""
    ret = await resolve(session, company, rtype, period)
    kind = entry["kind"]
    identity, stored, answer = await _submitted(session, company, ret, f"recorded_{kind}", key, entry)
    if answer is not None:
        return {**answer, "result": _RESULTS.get(stored.event_type) or ("updated" if stored.data["facts"] else "unchanged")}
    recovery = await _reviewed(session, company.id, ret, entry["reconciled"], "err_record_stale")
    if recovery is None:
        refuse(409, "err_record_unaffected", period=period)
    figures = await _compute(session, company.id, ret)
    boxes, digest = _figures_stated(ret, entry, figures)
    stated = {**{k: entry.get(k) for k in ("reference", "acknowledgement", "outcome")},
              "submitted_on": entry["submitted_on"], "boxes": boxes}
    held, named = _identify(await _every_submission(session, company.id, ret), stated, entry.get("target"))
    calculated = _figures(figures)
    operation_id = None
    if held is not None:
        result = await _reconcile(session, company, user_id, role, ret, held, stated, named, identity, figures)
    else:
        result = _RESULTS[f"{ENTITY}.{kind}"]
        if ret.authority and ret.authority["state"] in operations.OPEN_STATES:
            raise HTTPException(status_code=409, detail=catalog_refusal("tax_return.err_unanswered"))
        if kind == "filed":
            _refuse_unfileable(_standing_refusal(ret, figures["overlap"]))
        if kind == "amended" and not ret.submitted:
            refuse(409, "err_nothing_filed")
        if kind == "amended" and (recovery["accepted"] is None or entry.get("amends") != recovery["accepted"]):
            refuse(409, "err_record_amends")
        _refuse_unfileable(_period_changed(ret))
        today = _today(ret)
        after = max((s.get("date") or "" for s in _submissions(ret.stored)), default="")
        if not after <= entry["submitted_on"] <= today:
            refuse(422, "err_record_day", earliest=after or "--", today=today)
        external = {"submitted_on": entry["submitted_on"], "reference": entry["reference"], "outcome": entry["outcome"],
                    "recorded_on": today, "recorded_by": str(user_id) if user_id else None,
                    **({"acknowledgement": entry["acknowledgement"]} if entry.get("acknowledgement") else {}),
                    **({"amends": entry["amends"]} if kind == "amended" else {})}
        operation_id = await _submit(
            session, company, user_id, ret, kind,
            {**(_filing(ret) if kind == "filed" else {}), "date": entry["submitted_on"],
             **({} if boxes == calculated else {"calculated": calculated})},
            boxes, digest, **identity, external=external)
        if operation_id:
            await answered(session, company, operation_id, user_id)
        if kind == "filed" and entry["outcome"] == "accepted":
            _lock_through(company, ret, user_id)
    await session.commit()
    ret = await resolve(session, company, rtype, period)
    return {**await _view(session, company.id, ret, {**figures, "overlap": await _overlap(session, company.id, ret)},
                          business_today(ret.settings.get("timezone"))), "operation_id": operation_id, "result": result}


async def export(session, company, rtype: str, period: str) -> tuple[bytes, str]:
    """The module's file of the return (bytes and media type); nothing is recorded."""
    ret = await resolve(session, company, rtype, period)
    view = await _view(session, company.id, ret, await _compute(session, company.id, ret),
                       business_today(ret.settings.get("timezone")))
    answer = ask("return_exporter", rtype, ret.settings, None, view)
    if answer is None or answer is NOT_CHECKED:
        _module_failed(rtype, ret.settings)
    return answer


async def mark(session, company, user_id, rtype: str, period: str, action: str, doc_id: str, line_index: int,
               digest: str, code_id: str | None = None, reason: str | None = None) -> dict:
    """Classify, exclude or unmark one line of the return (``action``); the document stays as it is.
    A line of tax a journal moved with no document (an entry row) is marked by its record id.
    A marked line is unmarked before it is marked again (422 naming the step). A submitted
    return is marked the same way: its submissions keep the figures and marks they recorded,
    and an amendment then records the new ones."""
    ret = await resolve(session, company, rtype, period)
    figures = await _compute(session, company.id, ret)
    found = await session.get(Projection, {"company_id": company.id, "entity_id": doc_id})
    doc = found.state if found is not None and found.entity_type == "doc" and found.state.get(
        "doc_type") in _DOC_TYPES else None
    listed = (*figures["unclassified"], *figures["excluded"], *figures["unboxed"],
              *(row for box in figures["boxes"] for row in box["lines"]))
    at = [row for row in listed if row["doc_id"] == doc_id and row["line_index"] == line_index]
    named = next((row["line"] for row in at), None)
    key = f"{doc_id}:{named}"
    line = next((u for u in figures["unclassified"] if u["doc_id"] == doc_id and u["line_index"] == line_index), None)
    marked = named is not None and key in (ret.stored.get("marks") or {})
    if doc is None and line is None and not marked:
        refuse(404, "err_doc")
    ref = (doc or {}).get("ref_id") or next((row["ref_id"] for row in at if row["ref_id"]), doc_id)
    if action == "unmark":
        if not marked and any(row in figures["unboxed"] for row in at):
            raise HTTPException(status_code=422, detail=_no_box(ret, [str(ref)], "credit"))
        if not marked:
            refuse(422, "err_not_marked", line=line_index + 1, ref=ref)
        data: dict = {}
    else:
        if marked:
            refuse(422, "err_marked", line=line_index + 1, ref=ref)
        if line is None:
            refuse(422, "err_line", line=line_index + 1, ref=ref)
        data = {"reason": _reason(reason)} if action == "exclude" else _classified(ret, doc or {
            "doc_type": "invoice" if line["side"] == "sales" else "bill", "issue_date": line["date"]}, code_id)
    if digest != figures["digest"]:
        refuse(409, "err_stale")
    event = {"classify": "line_classified", "exclude": "line_excluded", "unmark": "line_unmarked"}[action]
    await _record(session, company, user_id, ret, event, {"doc_id": doc_id, "line": named, **data})
    await session.commit()
    ret = await resolve(session, company, rtype, period)
    return await _view(session, company.id, ret, await _compute(session, company.id, ret),
                       business_today(ret.settings.get("timezone")))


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
    for key in keys("return_mapping"):
        answer = ask("return_mapping", key, settings, "types")
        if answer is NOT_CHECKED:
            problem = catalog_refusal("tax_return.err_types_failed", module=module_name("return_mapping", key, settings))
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
