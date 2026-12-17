# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""A governed issue sent to the tax authority (celerp.compliance.operations). ``open_issue``
opens its operation in the issue transaction (T1); ``apply_outcome`` (lifecycle slot
``statutory_outcome``) writes the authority's answer onto the document and, once accepted,
posts it through ``complete_finalize`` (T2). A posting the books refuse keeps the acceptance
and names what to clear; Finalize then runs only ``post_accepted``."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import bindparam, select
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import KeyedRefusal, catalog_refusal
from celerp.compliance import credentials, entries, operations
from celerp.compliance.guard import posting_accepted, submission
from celerp.events.engine import emit_event
from celerp.models.company import Company
from celerp.models.compliance import StatutoryOperationRow as Row
from celerp.models.projections import Projection
from celerp.services.company_lock import locked_company


# The states in which a void operation's cancellation is done: the authority cancelled it, the
# module has no cancellation call, or an admin recorded the authority's acceptance.
VOID_DONE = ("cancelled", "voided", "accepted")

# The delivery states shown on the document once the authority answers, or does not in time.
DELIVERY_SHOWN = ("accepted", "rejected", "outcome_unknown")

# The ``sent_via`` of a Send through the e-invoice network (an access point, PA or ASP).
EINVOICE = "einvoice"


class _ChainRefused(Exception):
    pass


def _actor(actor) -> uuid.UUID | None:
    return uuid.UUID(str(actor)) if actor else None


async def _record(session: AsyncSession, company_id, entity_id: str, facts: dict | None, actor, *,
                  issue: dict | None = None, void_number: str | None = None, message: str | None = None) -> None:
    await emit_event(session, company_id=company_id, entity_id=entity_id, entity_type="doc",
                     event_type="doc.statutory", actor_id=_actor(actor), location_id=None, source="statutory",
                     idempotency_key=str(uuid.uuid4()), metadata_={},
                     data={"legal_facts": facts, "issue": issue, "void_number": void_number, "message": message})


async def _open_chained(session: AsyncSession, company: Company, entity_id: str, kind: str, series: str,
                        facts: dict, actor, submission: dict) -> str:
    """Open an operation of ``kind`` on the document carrying ``submission``, chained (and
    signed through the credential) by the module's ``record_chain`` when it has one; a chain
    the module cannot produce refuses it."""
    module, settings = facts["module"], company.settings or {}
    chain = entries.keys_of(module, "record_chain")
    handle = await credentials.readable_handle(session, company.id, module)
    await credentials.load(session, company.id, module)
    with credentials.scope(company.id, module):
        def chained(method: str, *args) -> bytes:
            answer = entries.ask("record_chain", chain[0], settings, method, *args, module=module)
            if not isinstance(answer, bytes):
                raise _ChainRefused
            return answer

        by = {"hash_input": lambda record: chained("hash_input", record),
              "sign": lambda record_hash: chained("sign", record_hash, handle)} if chain else {}
        try:
            return await operations.open_operation(
                session, company.id, document_id=entity_id, kind=kind, series=series, number=facts["number"],
                module=module, module_version=facts["module_version"], actor=str(actor) if actor else None,
                submission=submission, **by)
        except _ChainRefused:
            raise HTTPException(status_code=409, detail=catalog_refusal(
                "compliance.issue_record_chain", module=module)) from None


async def _issue_of(session: AsyncSession, company_id, operation_id: str | None) -> Row:
    """The row that opened ``operation_id`` in the company, refused (409) when the company
    holds no such operation."""
    issue = await operations.opening(session, company_id, operation_id)
    if issue is None:
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.err_operation_not_found"))
    return issue


async def open_issue(session: AsyncSession, company: Company, entity_id: str, state: dict, facts: dict,
                     finalize_data: dict, series: str, actor) -> str | None:
    """Open the issue's operation, freezing on it the numbered document (``state`` with what
    ``finalize_data`` sets) as it is submitted; a document that cannot be serialized is refused.
    With an ``invoice`` transport the document holds its legal facts as ``issuing`` and the
    operation id is returned; without one the operation is accepted at once, ``finalize_data``
    carries it and None is returned."""
    import celerp_docs.routes as doc_routes  # noqa: PLC0415 (routes imports this module)

    issue = {k: v for k, v in finalize_data.items() if k != "legal_facts"}
    numbered, _ = await doc_routes._prepared_doc(session, company.id, {**state, **issue, "entity_id": entity_id})
    try:
        submitted = submission(company.settings or {}, numbered, facts, entity_id)
    except KeyedRefusal as e:
        raise HTTPException(status_code=409, detail=e.detail) from None
    operation = await _open_chained(session, company, entity_id, "invoice", series, facts, actor, submitted)
    if operations.awaits_transport(facts["module"], "invoice"):
        await _record(session, company.id, entity_id, {**facts, "issuing": operation, "operation": operation}, actor,
                      issue=issue)
        return operation
    await operations.append_state(session, company.id, operation, "accepted", actor=str(actor) if actor else None)
    finalize_data["legal_facts"] = {**facts, "operation": operation}
    return None


async def open_void(session: AsyncSession, company_id, entity_id: str, facts: dict, reason: str | None,
                    actor) -> tuple[str, bool]:
    """Open the void of an issued governed document under the company lock, in the series of
    its issue: ``(operation_id, cancelling)``. When the module's ``void`` transport has a
    ``cancel`` call the operation waits as ``cancel_pending`` and the document stays issued
    until the authority cancels it; otherwise the operation is ``voided`` at once and the
    caller voids the document with it. A cancellation already sent, or cancelled and not yet
    in the books, is returned as it is."""
    company = await locked_company(session, company_id)
    voids = [o for o in await operations.for_document(session, company_id, entity_id) if o.kind == "void"]
    if voids:
        newest = await operations.newest(session, company_id, voids[-1].operation_id)
        if newest.state in operations.OPEN_STATES:
            raise HTTPException(status_code=409, detail=catalog_refusal("compliance.void_cancel_pending"))
        if newest.state in VOID_DONE:
            return newest.operation_id, False
    issue = await _issue_of(session, company_id, facts["operation"])
    operation = await _open_chained(session, company, entity_id, "void", issue.series, facts, actor, {
        **operations.submission_of(issue), **facts, "cancel_reason": reason})
    by = str(actor) if actor else None
    if operations.awaits_transport(facts["module"], "void"):
        await operations.append_state(session, company_id, operation, "cancel_pending", actor=by)
        await _record(session, company_id, entity_id, {**facts, "cancelling": operation, "cancel_reason": reason,
                                                       "cancel_refused": None}, actor)
        return operation, True
    await operations.append_state(session, company_id, operation, "voided", actor=by)
    return operation, False


async def open_delivery(session: AsyncSession, company_id, entity_id: str, facts: dict, actor) -> str | None:
    """Open a ``delivery`` operation for an issued governed document sent through the e-invoice
    network (``EINVOICE``), under the company lock, when its module has a ``delivery``
    transport; its id, or None without one. The scheduler sends it; the document's legal facts
    keep the delivery and where it stands. A document issued before the company was restored
    from a backup names no operation, so there is nothing to deliver: refused (409)."""
    module = facts["module"]
    if not operations.awaits_transport(module, "delivery"):
        return None
    if not facts.get("operation"):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.restored_not_sent"))
    await locked_company(session, company_id)
    issue = await _issue_of(session, company_id, facts["operation"])
    operation_id = await operations.open_operation(
        session, company_id, document_id=entity_id, kind="delivery", series=f"delivery:{module}",
        number=facts["number"], module=module, module_version=facts["module_version"],
        actor=str(actor) if actor else None, submission={**operations.submission_of(issue), **facts})
    await _record(session, company_id, entity_id,
                  {**facts, "delivery": {"operation": operation_id, "state": "pending"}}, actor)
    return operation_id


async def post_accepted(session: AsyncSession, company_id, entity_id: str, actor) -> dict:
    """Post the issue the tax authority accepted of the company's document ``entity_id`` under
    the caller's company lock: lots and stock checked again, then ``complete_finalize`` with the
    number and facts frozen at issue, which the document itself holds. Nothing is sent, so a
    restored copy, whose facts name no operation, posts it the same way; an operation the facts
    do name is the company's own, or the posting is refused (409). A refusal raises its
    HTTPException."""
    import celerp_docs.routes as doc_routes  # noqa: PLC0415 (routes imports this module)

    row = await doc_routes._get_doc(session, company_id, entity_id, for_update=True)
    state = dict(row.state)
    if operation_id := state["legal_facts"].get("operation"):
        await _issue_of(session, company_id, operation_id)
    if state.get("doc_type") == "invoice":
        company = await session.get(Company, uuid.UUID(str(company_id)))
        await doc_routes._refuse_unsellable_lots(session, company_id, entity_id, state)
        await doc_routes._refuse_unfillable_invoice_lines(session, company_id, entity_id, state,
                                                          company.settings or {})
    facts = {k: v for k, v in state["legal_facts"].items() if k != "posting_refused"}
    with posting_accepted():
        return await doc_routes.complete_finalize(
            session, company_id, entity_id, _actor(actor),
            {**(state.get("statutory_issue") or {}), "legal_facts": facts})


async def _apply_void(session: AsyncSession, first: Row, newest: Row, facts: dict) -> dict | None:
    """A void operation's answer onto its document: cancelled, the document is voided with the
    operation; refused, it stays issued showing the authority's message; no answer, marked."""
    import celerp_docs.routes as doc_routes  # noqa: PLC0415 (routes imports this module)

    company_id, entity_id, actor = first.company_id, first.document_id, first.actor
    if facts.get("cancelling") != first.operation_id:
        return None
    if newest.state == "outcome_unknown" and not facts.get("outcome_unknown"):
        await _record(session, company_id, entity_id, {**facts, "outcome_unknown": True}, actor)
        return None
    if newest.state not in (*VOID_DONE, "rejected"):
        return None
    settled = {k: v for k, v in facts.items() if k not in ("cancelling", "cancel_reason", "outcome_unknown",
                                                          "restored_from")}
    if newest.state == "rejected":
        await _record(session, company_id, entity_id, {**settled, "cancel_refused": newest.response or ""}, actor)
        return None
    settled["cancelled"] = first.operation_id
    await _record(session, company_id, entity_id, settled, actor)
    try:
        async with session.begin_nested():
            return await doc_routes.void_document(
                entity_id, doc_routes.DocVoidBody(reason=facts.get("cancel_reason"),
                                                  idempotency_key=f"void-{first.operation_id}"),
                company_id, SimpleNamespace(id=_actor(actor)), session, commit=False,
                statutory_operation_id=first.operation_id)
    except HTTPException as exc:
        from ui.i18n import refusal_text  # noqa: PLC0415
        await _record(session, company_id, entity_id,
                      {**settled, "void_refused": refusal_text(exc.detail) or str(exc.detail)}, actor)
    return None


async def _apply_delivery(session: AsyncSession, first: Row, newest: Row, facts: dict) -> None:
    """A delivery operation's answer onto its document: the state and the authority's message
    kept with the delivery, while it is the document's newest one."""
    delivery = facts.get("delivery") or {}
    if delivery.get("operation") != first.operation_id or newest.state not in DELIVERY_SHOWN:
        return
    answer = {"operation": first.operation_id, "state": newest.state, "message": newest.response or ""}
    if delivery != answer:
        await _record(session, first.company_id, first.document_id, {**facts, "delivery": answer}, first.actor)


async def _apply(session: AsyncSession, company_id, operation_id: str) -> dict | None:
    first = await operations.opening(session, company_id, operation_id)
    if first is None or first.kind not in ("invoice", "void", "delivery"):
        return None
    newest = await operations.newest(session, company_id, operation_id)
    company_id, entity_id, actor, number = first.company_id, first.document_id, first.actor, first.number
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    facts = dict((row.state.get("legal_facts") if row is not None else None) or {})
    if first.kind == "void":
        return await _apply_void(session, first, newest, facts)
    if first.kind == "delivery":
        return await _apply_delivery(session, first, newest, facts)
    if facts.get("operation") != operation_id:
        return None
    if newest.state == "rejected" and facts.get("issuing"):
        await _record(session, company_id, entity_id, None, actor, void_number=number, message=newest.response)
    elif newest.state == "outcome_unknown" and facts.get("issuing") and not facts.get("outcome_unknown"):
        await _record(session, company_id, entity_id, {**facts, "outcome_unknown": True}, actor)
    elif newest.state == "accepted" and not row.state.get("finalized"):
        if facts.get("issuing"):
            facts = {k: v for k, v in facts.items() if k not in ("issuing", "outcome_unknown", "restored_from")}
            facts["authority"] = json.loads(newest.authority_ref or "{}")
            await _record(session, company_id, entity_id, facts, actor)
        try:
            async with session.begin_nested():
                return await post_accepted(session, company_id, entity_id, actor)
        except HTTPException as exc:
            from ui.i18n import refusal_text  # noqa: PLC0415
            await _record(session, company_id, entity_id,
                          {**facts, "posting_refused": refusal_text(exc.detail) or str(exc.detail)}, actor)
    return None


async def apply_outcome(operation_id: str, company_id, session: AsyncSession | None = None, **_) -> dict | None:
    """The ``statutory_outcome`` hook: the newest state of the company's operation written onto its document
    (rejected: legal facts cleared, number void, message kept; no answer yet: marked; accepted:
    authority ids kept, then posted; a void cancelled: the document voided, its cancellation
    refused: kept issued with the message; a delivery: its state and message kept). Idempotent. Without ``session`` it takes its own, locks
    the company and commits."""
    if session is not None:
        return await _apply(session, company_id, operation_id)
    from celerp.compliance import scheduler  # noqa: PLC0415

    async with scheduler.get_session_ctx() as own:
        await locked_company(own, company_id)
        result = await _apply(own, company_id, operation_id)
        await own.commit()
        return result


_SENT_FACTS = ("operation", "issuing", "cancelling", "outcome_unknown", "delivery", "restored_from")
# The delivery states in which the authority has not answered.
_DELIVERY_OPEN = ("pending", "sent", "outcome_unknown")


async def end_unsent(*, session: AsyncSession, company_id) -> None:
    """on_company_restored: a restored company has sent nothing (its backup carries no
    statutory operation), and what its backup left with no answer may be held by the
    authority all the same. Each such operation (an issue, a cancellation, a delivery) is
    carried as the copy's own operation with no answer (``operations.carry_operation``):
    the document keeps its number and frozen issue, names the carried operation, so nothing
    sends, numbers or cancels it again, and names the source company's operation
    (``restored_from``) where the answer can be looked up, the same one however many copies
    of copies it passed through; the answer recorded for it is applied as any other
    (``apply_outcome``). A copy holds such an operation only as its own carried one, with no
    top-level ``operation``, so every holder is selected. An invoice the authority accepted keeps its
    number, facts and frozen issue without its issue's operation, and Finalize posts one not
    yet posted from its frozen issue, sending nothing."""
    from celerp.compliance.obligation import doc_branch  # noqa: PLC0415
    from celerp_docs.sequences import series_key  # noqa: PLC0415

    settings = (await session.get(Company, uuid.UUID(str(company_id)))).settings or {}
    rows = (await session.scalars(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        sql("((projections.state::jsonb -> 'legal_facts') ?| array['operation', 'issuing', 'cancelling'] "
            "OR projections.state::jsonb -> 'legal_facts' -> 'delivery' ->> 'state' IN :open)")
        .bindparams(bindparam("open", list(_DELIVERY_OPEN), expanding=True)))
        .order_by(Projection.entity_id))).all()
    for row in rows:
        facts = row.state["legal_facts"]
        kept = {k: v for k, v in facts.items() if k not in _SENT_FACTS}
        series = series_key(settings, row.state.get("doc_type") or "invoice", doc_branch(settings, row.state))

        async def carry(kind: str, series: str) -> str:
            return await operations.carry_operation(
                session, company_id, document_id=row.entity_id, kind=kind, series=series, number=facts["number"],
                module=facts["module"], module_version=facts["module_version"],
                submission=row.state.get("statutory_issue"))

        if facts.get("issuing"):
            operation = await carry("invoice", series)
            kept |= {"issuing": operation, "operation": operation, "outcome_unknown": True,
                     "restored_from": facts.get("restored_from") or facts["issuing"]}
        elif facts.get("cancelling"):
            kept |= {"cancelling": await carry("void", series), "outcome_unknown": True,
                     "restored_from": facts.get("restored_from") or facts["cancelling"]}
        delivery = facts.get("delivery") or {}
        if delivery.get("state") in _DELIVERY_OPEN:
            kept["delivery"] = {"operation": await carry("delivery", f"delivery:{facts['module']}"),
                                "state": "outcome_unknown", "restored_from": delivery.get("restored_from") or delivery["operation"]}
        await _record(session, company_id, row.entity_id, kept, None)


def badge(doc: dict):
    """The doc_detail_badges slot: where a governed document stands with the tax authority."""
    from fasthtml.common import Span
    from ui.i18n import t

    facts = doc.get("legal_facts") or {}
    if facts.get("restored_from"):
        text, cls = t("compliance.restored_unanswered", operation=facts["restored_from"]), "badge badge--amber"
    elif facts.get("outcome_unknown"):
        text, cls = t("compliance.doc_no_answer"), "badge badge--amber"
    elif facts.get("issuing"):
        text, cls = t("compliance.issue_sending"), "badge badge--amber"
    elif facts.get("cancelling"):
        text, cls = t("compliance.doc_cancelling"), "badge badge--amber"
    elif facts.get("void_refused"):
        text, cls = t("compliance.doc_void_refused", detail=facts["void_refused"]), "badge badge--amber"
    elif facts.get("cancel_refused") is not None:
        text, cls = t("compliance.doc_cancel_refused", message=facts["cancel_refused"]), "badge badge--amber"
    elif facts.get("cancelled"):
        text, cls = t("compliance.doc_cancelled"), "badge badge--active"
    elif facts.get("posting_refused"):
        text, cls = t("compliance.doc_not_posted", detail=facts["posting_refused"]), "badge badge--amber"
    elif facts.get("authority"):
        text, cls = t("compliance.doc_accepted", ids=", ".join(facts["authority"].values())), "badge badge--active"
    elif facts.get("reported_in"):
        from ui.i18n import refusal_text  # noqa: PLC0415
        from celerp_docs.routes import issued_elsewhere_message  # noqa: PLC0415 (statutory imports routes)
        text, cls = (refusal_text(issued_elsewhere_message("compliance.doc_reported_in", facts["reported_in"])),
                     "badge badge--active")
    elif doc.get("statutory_message"):
        text, cls = t("compliance.doc_rejected", message=doc["statutory_message"],
                      number=(doc.get("void_numbers") or [""])[-1]), "badge badge--amber"
    else:
        return None
    return Span(text, cls=cls)


def delivery_badge(doc: dict):
    """The doc_detail_badges slot: where the document's e-invoice network delivery stands."""
    from fasthtml.common import Span
    from ui.i18n import t

    delivery = (doc.get("legal_facts") or {}).get("delivery")
    if not delivery:
        return None
    state = delivery["state"]
    if state == "accepted":
        return Span(t("compliance.delivery_accepted"), cls="badge badge--active")
    if state == "rejected":
        return Span(t("compliance.delivery_refused", message=delivery["message"]), cls="badge badge--amber")
    if delivery.get("restored_from"):
        return Span(t("compliance.restored_unanswered", operation=delivery["restored_from"]), cls="badge badge--amber")
    if state == "outcome_unknown":
        return Span(t("compliance.op_no_answer"), cls="badge badge--amber")
    return Span(t("compliance.issue_sending"), cls="badge badge--amber")
