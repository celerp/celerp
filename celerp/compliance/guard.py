# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The checks that hold a governed issue (a document under a tax authority obligation)
before a number is claimed, the legal facts the issue freezes, and the write guard that keeps
an issued governed document as it was issued."""
from __future__ import annotations

import base64
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import KeyedRefusal, catalog_refusal, refusal_fix
from celerp.compliance import entries, gate, obligation, operations, records
from celerp.localization import applied_pack
from celerp.localization.identity import printed_identity
from celerp.localization.pack_fields import pack_fields
from celerp.localization.taxcodes import list_fingerprint
from celerp.models.company import Company, Location
from celerp.output.document_context import primary_address
from celerp.services.collection import ATTEMPT_EVENT
from celerp.services.lot_origin import PAYMENT_TRIGGER
from celerp.services.money import document_line_amount
from celerp.services.periods import financial_year
from celerp.tax_regimes import doc_tax_lists, outdated_tax_holders, side_taxes, tax_entries, tax_holder_name

# Events an issued governed document still takes: what happens to it after issue (payment,
# sending, collection, files, notes, fulfilment and returns, the cost it books) and the
# statutory record itself. An update passes only as one of the two records below.
ISSUED_PASS_PREFIXES = (PAYMENT_TRIGGER, "doc.file_", "doc.note_")
ISSUED_PASS = frozenset({
    "doc.sent", ATTEMPT_EVENT, "doc.cogs_backfill", "doc.statutory", "doc.pushed", "doc.linked", "doc.fund_changed",
    "doc.fulfilled", "doc.partially_fulfilled", "doc.fulfillment_reversed", "doc.partially_reverted",
    "doc.lines_invoiced",
    "doc.lines_returned", "doc.items_returned", "doc.return_received", "doc.return_undone",
})
_POSTING: ContextVar[bool] = ContextVar("statutory_posting", default=False)
# The keys of a line naming the lot it ships from. A shipment of part of a lot points the
# line at the part carved off, which keeps the lot's SKU.
_LOT_KEYS = frozenset({"entity_id", "item_id"})


# What a credit note settles on a document and the status that makes it: what the document is
# still owed, never what was issued.
_SETTLEMENT_KEYS = frozenset({"amount_outstanding", "credited", "released", "status"})


def _only_settlement_changes(data: dict | None) -> bool:
    """Whether an update records only what a credit note settles or gives back, leaving the
    document standing (never a draft or a void)."""
    changed = (data or {}).get("fields_changed") or {}
    status = (changed.get("status") or {}).get("new")
    return bool(changed) and set(changed) <= _SETTLEMENT_KEYS and status not in ("draft", "void")


def _only_lots_change(state: dict, data: dict | None) -> bool:
    """Whether an update of ``state`` changes nothing but the lot its lines ship from, read
    against the stored lines, never against what the event says they were."""
    changed = (data or {}).get("fields_changed") or {}
    if set(changed) != {"line_items"}:
        return False
    old, new = state.get("line_items") or [], changed["line_items"].get("new") or []

    def issued(li: dict) -> dict:
        return {k: v for k, v in li.items() if k not in _LOT_KEYS}

    return bool(old) and len(old) == len(new) and all(issued(a) == issued(b) for a, b in zip(old, new))


async def refuse_unchecked_issue(session: AsyncSession, company_id, state: dict | None, data: dict | None,
                                 after: Callable[[], dict]) -> None:
    """Refuse (409) an event that would leave a document of a governed type issued without the
    check before issuing: only an issue that froze its legal facts (``pre_issue_refusal``, then
    ``legal_facts``) takes one out of draft or void, whichever path writes the event to
    ``state`` (None for a document being created). ``after`` answers the state the event leaves."""
    from celerp.localization.identity import document_day
    from celerp_docs.doc_projections import UNISSUED_STATUSES

    data = data or {}
    if ((state or data).get("doc_type") not in obligation.GOVERNED_TYPES or data.get("legal_facts")
            or (state is not None and (state.get("legal_facts")
                                       or state.get("status", "draft") not in UNISSUED_STATUSES))):
        return
    company = await session.get(Company, uuid.UUID(str(company_id)))
    settings = (company.settings or {}) if company is not None else {}
    if obligation.named(settings) is None:
        return
    left = after()
    if left.get("status", "draft") not in UNISSUED_STATUSES and obligation.governs(
            settings, left.get("doc_type"), document_day(left.get("issue_date"), settings)):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.issue_unchecked"))


def mismatched_modules() -> list[str]:
    """The modules whose ``tax_compliance`` entries are unread because the pack admission
    refuses them (``celerp.modules.pack_admission``), sorted."""
    from celerp.compliance.entries import SLOT

    return list(SLOT.registry().refused)


def _reasoned(detail: dict, reason: str) -> dict:
    """``detail`` naming the guard ``reason`` and the page that resolves it (its ``fix``)."""
    return {**detail, "params": {**detail["params"], "reason": reason,
                                 "next_step": (detail.get("fix") or {}).get("href")}}


def _refuse(key: str, /, reason: str, **params) -> dict:
    return _reasoned(catalog_refusal(key, **params), reason)


async def version_refusal(session: AsyncSession, company_id, module: str, version: str) -> dict | None:
    """The running package of ``module`` (``version`` and its files' content) refused unless
    it is the approved baseline, or a later version cleared for this taxpayer, and this
    taxpayer authorized it. Only records naming the running contents count
    (records.of_package), so a package stored again under the approved version, or files
    changed in place, need a new approval. An approval naming no contents never matches."""
    base = await records.approved(session, company_id)
    if base is None or base["module"] != module:
        return _refuse("compliance.issue_not_approved", "approved_version", module=module)
    digest = records.running_digest(module)
    found = records.of_package(await records.rows(session, company_id, module), version, digest)
    if version == base["module_version"]:
        if not digest or base["body"].get("module_digest") != digest:
            return _refuse("compliance.issue_approved_package", "approved_package", module=module, version=version)
    elif not records.cleared(found, version):
        return _refuse("compliance.issue_approved_version", "approved_version", module=module, version=version,
                       approved=base["module_version"])
    if not records.has_authorization(found, version):
        return _refuse("compliance.issue_authorization", "authorization", module=module, version=version)
    return None


def _snapshot_refusal(settings: dict, state: dict, day: date, entity_id: str) -> dict | None:
    codes = {row["id"]: row for row in side_taxes(settings, state.get("doc_type")) if row.get("id")}
    lines = [tax_holder_name(state, holder, catalog_refusal) for holder in outdated_tax_holders(state, codes, day)]
    if not lines:
        return None
    return _refuse("compliance.issue_snapshot", "snapshot", date=day, lines=lines, doc_id=entity_id)


def _document_fields(settings: dict, state: dict) -> dict:
    """The pack's legal fields of the document set on it."""
    keys = {row["key"] for row in pack_fields(settings, "document")}
    return {k: v for k, v in (state.get("attributes") or {}).items() if k in keys and v not in (None, "")}


# What a governed issue freezes of the document itself, whatever file its module sends: the
# document's dates, currency, discount, shipping, taxes and totals, and of each line what it
# bills (never what it cost).
_CONTENT_KEYS = ("currency", "issue_date", "due_date", "discount_amount", "shipping", "shipping_taxes", "doc_taxes",
                 "subtotal", "tax", "total")
_LINE_KEYS = ("description", "name", "sku", "quantity", "unit", "unit_price")


def _contents(state: dict) -> dict:
    """The document's own figures as stored: ``_CONTENT_KEYS`` and, per line, ``_LINE_KEYS`` with
    its amount (document_line_amount) and its taxes. Every tax holder (line, shipping, document)
    reads through ``tax_entries``, so a shape an older write left behind comes out as no taxes
    here too, the same as it already does on a page or printout, rather than reaching a module
    without an ``invoice_serializer`` raw."""
    currency = state.get("currency") or "USD"
    lines = [li for li in state.get("line_items") or [] if isinstance(li, dict)]
    return {**{k: state.get(k) for k in _CONTENT_KEYS},
            "shipping_taxes": tax_entries(state.get("shipping_taxes")),
            "doc_taxes": tax_entries(state.get("doc_taxes")), "line_items": [
        {**{k: li.get(k) for k in _LINE_KEYS}, "amount": str(document_line_amount(li, currency) or 0),
         "taxes": tax_entries(li.get("taxes"))} for li in lines]}


def invoice_files(settings: dict, state: dict, module: str, entity_id: str) -> dict:
    """The files of the document as it is submitted: ``invoice``, the complete EN 16931
    UBL file (number, dates, currency, lines, taxes and totals), and ``serialized``, each file an
    ``invoice_serializer`` of the module makes of it (base64 by profile). A module declaring an
    ``invoice_serializer`` sends files made of the EN 16931 one, so with it the document is
    refused (KeyedRefusal) when EN 16931 cannot state it (exported) or a serializer could not
    make its file (X10). A module declaring none is not held to that format: a document EN 16931
    cannot state has no ``invoice`` and is not refused. The pre-issue check runs it on the draft;
    the issue runs it on the numbered document and freezes the files on its operation
    (``submission``)."""
    from celerp.exchange import ubl
    from celerp.exchange.en16931 import Unexportable, exported

    profiles = entries.keys_of(module, "invoice_serializer")
    try:
        xml = ubl.write(exported(state, entity_id))
    except Unexportable as exc:
        if profiles:
            raise KeyedRefusal.of(_reasoned(exc.detail, exc.key.removeprefix("err_"))) from None
        return {"invoice": None, "serialized": {}}
    serialized = {}
    for profile in profiles:
        answer = entries.ask("invoice_serializer", profile, settings, None, {"xml": xml, "format": "ubl"}, module=module)
        if answer is entries.NOT_CHECKED:
            raise KeyedRefusal.of(_refuse("compliance.issue_serializer", "serializer", module=module, profile=profile))
        if answer is not None:
            serialized[profile] = base64.b64encode(answer).decode()
    return {"invoice": xml.decode(), "serialized": serialized}


def submission(settings: dict, state: dict, facts: dict, entity_id: str) -> dict:
    """The submission of a governed issue: what its operation freezes and every transport call
    carries, the legal facts with the number and type of the numbered document ``state``, its
    own figures (``contents``) and its ``invoice_files``, whose refusal it raises."""
    return {**facts, "ref_id": state.get("ref_id"), "doc_type": state.get("doc_type"),
            "contents": _contents(state), **invoice_files(settings, state, facts["module"], entity_id)}


def _module_refusal(settings: dict, state: dict, module: str, entity_id: str, sent: bool) -> dict | None:
    """``legal_fields`` refused when the module could not check the document (X7) or names a
    field it does not accept, then the refusal of the document's ``invoice_files`` when it is ``sent``."""
    country = (settings.get("localization") or {}).get("country") or ""
    answer = entries.ask("legal_fields", country, settings, None, "document", _document_fields(settings, state))
    if answer is entries.NOT_CHECKED:
        return _refuse("compliance.issue_not_checked", "legal_fields", module=module)
    if answer:
        return _refuse("compliance.issue_legal_fields", "legal_fields", module=module, doc_id=entity_id,
                       problems="; ".join(f"{k}: {m}" for k, m in sorted(answer.items())))
    try:
        if sent:
            invoice_files(settings, state, module, entity_id)
    except KeyedRefusal as e:
        return e.detail
    return None


async def pre_issue_refusal(session: AsyncSession, company: Company, entity_id: str, state: dict, day: date,
                            later: Sequence[tuple[str, Callable[[], object]]] = (),
                            branch_numbered: bool = False, sent: bool = True) -> dict | None:
    """The refusal holding the governed issue of ``state`` on ``day`` (its tax point), each
    naming its reason and next step, in order: the obligation's module running, the branch
    permit valid that day, the module's running package approved, or cleared, and authorized
    (version_refusal), the start-up fixture check passed, a credential the scheduler can read when the module
    sends to the authority, every tax the document holds (each line, the shipping and the document taxes) in
    force that day, the module's legal fields and the files the document is submitted as, then
    every refusal the posting could still meet (period lock, the pack's calendar, ``later``
    checks raising HTTPException) and a branch when the document's counter is
    ``branch_numbered``. A document already reported elsewhere is not ``sent``, so no file is asked
    of it. None when the document is not governed or every check passes."""
    from celerp.events.engine import _check_period_lock

    settings = company.settings or {}
    ob = obligation.governs(settings, state.get("doc_type"), day)
    if ob is None:
        return None
    module = ob["module"]
    version = entries.module_version(module)
    if not version:
        return _refuse("compliance.issue_obligation", "obligation", module=module)
    branch_id = obligation.doc_branch(settings, state)
    branch = next((b for b in obligation.branches(settings) if b["branch_id"] == branch_id), None)
    if branch is not None:
        permit = branch["permit"]
        if day < date.fromisoformat(permit["from"]) or (permit["to"] and day > date.fromisoformat(permit["to"])):
            return _refuse("compliance.issue_permit", "permit", permit=permit["reference"], date=day)
    if refused := await version_refusal(session, company.id, module, version):
        return refused
    if gate.STARTUP:
        return _refuse("compliance.issue_startup_check", "startup_check", failures=", ".join(gate.STARTUP))
    if refused := await operations.submission_refusal(session, company.id, module):
        return _reasoned(refused, refused["message_key"].removeprefix("compliance.issue_"))
    if refused := _snapshot_refusal(settings, state, day, entity_id):
        return refused
    if refused := _module_refusal(settings, state, module, entity_id, sent):
        return refused
    try:
        await _check_period_lock(session, company.id, {"issue_date": day.isoformat()})
    except HTTPException as e:
        return _reasoned(e.detail, "period_locked")
    try:
        financial_year(day, settings, applied_pack(settings))
    except KeyedRefusal as e:
        return _reasoned(e.detail, "calendar")
    for reason, check in later:
        try:
            check()
        except HTTPException as e:
            # A posting refusal with no page of its own is fixed on the document.
            fix = e.detail.get("fix") or refusal_fix("compliance.issue_snapshot", {"doc_id": entity_id})
            return _reasoned({**e.detail, "fix": fix}, reason)
    if branch_numbered and branch_id is None:
        name = await session.scalar(select(Location.name).where(
            Location.company_id == company.id, Location.id == state.get("from_location_id"))) or ""
        return _refuse("compliance.issue_branch_missing", "branch_missing", location=name)
    return None


async def legal_facts(session: AsyncSession, company: Company, state: dict, contact: dict, day: date,
                      language: str, number: str) -> dict:
    """What a governed issue freezes: issuer and buyer with the identity printed that day,
    their addresses and subdivisions, the language, the digest of every tax the document holds
    (each line, the shipping and the document taxes), the legal field values, the branch and its permit, the module, its version and the rule
    version in force that day, and the number."""
    settings = company.settings or {}
    ob = obligation.in_force(settings, day)
    branch_id = obligation.doc_branch(settings, state)
    branch = next((b for b in obligation.branches(settings) if b["branch_id"] == branch_id), None)
    issued_from = await session.scalar(select(Location.address).where(
        Location.company_id == company.id, Location.id == state.get("from_location_id"))) if state.get(
        "from_location_id") else None
    issued_from = issued_from or await session.scalar(select(Location.address).where(
        Location.company_id == company.id, Location.is_default)) or {}
    billing = primary_address(contact, "billing")
    return {
        "issuer": {"name": company.name, "tax_id": printed_identity(settings.get("tax_ids"), settings, day)},
        "buyer": {"name": contact.get("name") or state.get("contact_name") or "",
                  "tax_id": printed_identity(contact.get("tax_ids"), settings, day)},
        "addresses": {"issuer": issued_from, "buyer": billing},
        "subdivision": {"issuer": issued_from.get("subdivision"), "buyer": billing.get("subdivision")},
        "language": language,
        "snapshot_digest": list_fingerprint([taxes or [] for taxes in doc_tax_lists(state)]),
        "fields": _document_fields(settings, state),
        "branch": {k: v for k, v in branch.items() if k != "permit"} if branch else None,
        "permit": branch["permit"] if branch else None,
        "module": ob["module"],
        "module_version": entries.module_version(ob["module"]),
        "rule_version": entries.rule_version(ob["module"], day),
        "number": number,
    }


@contextmanager
def posting_accepted():
    """The scope in which an accepted governed document's posting (``complete_finalize``) writes
    to it: the issue the tax authority accepted is completed, not changed."""
    token = _POSTING.set(True)
    try:
        yield
    finally:
        _POSTING.reset(token)


def refuse_issued_change(state: dict | None, event_type: str, data: dict | None = None) -> None:
    """Refuse a change to a governed document while it is being sent (409, every event but
    the statutory record) or once issued (409, all but the events ``ISSUED_PASS`` names, an
    update that only moves a line to another lot or only records what a credit note settles,
    and a void the statutory operation records). The posting of an accepted issue passes."""
    facts = (state or {}).get("legal_facts")
    if not facts or event_type == "doc.statutory" or _POSTING.get():
        return
    if facts.get("issuing"):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.issue_sending"))
    if event_type in ISSUED_PASS or event_type.startswith(ISSUED_PASS_PREFIXES):
        return
    if event_type == "doc.voided" and (data or {}).get("statutory_operation_id"):
        return
    if event_type == "doc.updated" and (_only_lots_change(state, data) or _only_settlement_changes(data)):
        return
    raise HTTPException(status_code=409, detail=catalog_refusal("compliance.issue_issued"))
