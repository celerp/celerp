# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""The document batch import, shared by the batch route and the migration sink.

Nothing here commits: the caller owns the transaction.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.events.engine import emit_event, find_event_by_idempotency
from celerp.importers.results import ImportOutcome, OutcomeStatus, record_refused, row_refusal
from celerp.models.company import Company
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.journal_accounts import hold_fund_ledger, require_line_destinations
from celerp.services.locations import require_ship_from
from celerp.services.money import to_decimal
from celerp.services.peer_lines import LINE_KEYS, ImportFundChoices, check_import_fund_choices
from celerp_docs.doc_money import build_written_taxes, money_from_lines, refuse_negative_taxes, refuse_unset_line_tax
from celerp_docs.doc_projections import UNISSUED_STATUSES
from celerp_docs.routes import (
    IMPORTED,
    RECORD_NOW,
    DocImportRecord,
    DocPatch,
    _assert_doc_import_permissions,
    _doc_import_fields_changed,
    _get_doc,
    _import_auto_je,
    _import_metadata,
    _lock_imported_contact,
    _require_doc_rate_http,
    check_imported_snapshot,
    free_import_numbers,
    held_issued_in,
    import_treatment,
    imported_booked_now,
    imported_opening_snapshot,
    imported_settlement_free,
    import_digest,
    invoices_credited,
    refuse_malformed_input,
    refuse_reused_import_key,
    schedule_fields_refusal,
    settle_imported_credit,
    write_doc_patch,
    write_fund_choices,
)

DOC_CREATED = "doc.created"


async def import_doc_records(
    session: AsyncSession,
    company_id: uuid.UUID,
    user,
    role: str,
    settings: dict,
    records: Sequence[DocImportRecord],
    *,
    origin: str,
    upsert: bool = False,
    post_ledger: bool = True,
    fund_choices: ImportFundChoices | None = None,
) -> ImportOutcome:
    """Create imported documents once per per-company idempotency key and entity.

    With `upsert`, a replayed key refreshes the document's editable fields through
    the normal document patch. A record whose status needs a lifecycle permission the
    caller lacks is refused by name before it is written, and the others go on. Without `post_ledger`, an issued document is written
    without its normal accounting entry, for a caller that posts the entry the
    source books carry instead. A document the batch creates takes the funds the import
    screen chose for it and its lines (``fund_choices``) before it posts; one it updates or
    skips keeps the choices it has.
    """
    outcome = ImportOutcome()
    keys = [r.idempotency_key for r in records]
    existing_keys = set((await session.execute(
        select(LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.idempotency_key.in_(keys),
        )
    )).scalars().all())

    create_entity_ids = [r.entity_id for r in records if r.event_type == DOC_CREATED]
    existing_entities: set[str] = set()
    if create_entity_ids:
        existing_entities = set((await session.execute(
            select(Projection.entity_id).where(
                Projection.company_id == company_id,
                Projection.entity_id.in_(create_entity_ids),
            )
        )).scalars().all())

    # An issued document posts its entry, which holds the fund ledger; the ledger ranks
    # before the document rows the import writes, so it is taken first.
    await hold_fund_ledger(session, company_id)
    fund_choices = await check_import_fund_choices(
        session, company_id, fund_choices,
        {r.entity_id: len(li) if isinstance(li := r.data.get("line_items"), list) else 0 for r in records})
    company = await session.get(Company, company_id)
    base_currency = company.settings.get("currency", "USD") if company else "USD"
    credited = {str(r.data.get("original_doc_id")) for r in records} | await invoices_credited(
        session, company_id, create_entity_ids)
    for rec in records:
        if rec.event_type != DOC_CREATED:
            outcome.add(rec.entity_id, "rejected", record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            continue
        try:
            _assert_doc_import_permissions(settings, role, rec.data)
        except HTTPException as exc:
            outcome.add(rec.entity_id, "rejected", row_refusal(rec.entity_id, exc))
            continue

        # A row names an existing document either by the key an earlier import gave it or,
        # for one made in the app, by its id; with upsert on, either is updated.
        if rec.idempotency_key in existing_keys:
            replay = await find_event_by_idempotency(session, company_id, rec.idempotency_key)
            if replay is None:
                outcome.add(rec.entity_id, "rejected", record_refused(rec.entity_id, "key_reused"))
                continue
            # With upsert off the row must be the record its key first imported; with it on,
            # only the record itself, whose contents the update then replaces.
            try:
                if not upsert:
                    refuse_reused_import_key(replay, event_type=DOC_CREATED, entity_id=rec.entity_id,
                                             data=rec.data, batch=True)
                elif (replay.event_type, replay.entity_id) != (DOC_CREATED, rec.entity_id):
                    refuse_reused_import_key(replay, event_type=DOC_CREATED, entity_id=rec.entity_id,
                                             data=rec.data)
            except HTTPException as exc:
                outcome.add(rec.entity_id, "rejected", row_refusal(rec.entity_id, exc))
                continue
            if not upsert:
                outcome.add(rec.entity_id, "skipped")
                continue
        elif rec.entity_id in existing_entities:
            if not upsert:
                outcome.add(rec.entity_id, "skipped")
                continue
        upserting = rec.idempotency_key in existing_keys or rec.entity_id in existing_entities
        # A row is one unit: the document and its accounting entry are written together
        # in one savepoint, so a row refused part way leaves nothing behind and the rows
        # around it are unaffected.
        try:
            async with session.begin_nested():
                if upserting:
                    status = await _upsert_doc(session, company_id, user, role, settings, rec, origin=origin)
                else:
                    entry = await create_imported_doc(
                        session, company_id, user, role, settings, rec, base_currency, post_ledger=post_ledger,
                        origin=origin, funds=fund_choices.of(rec.entity_id), credited=rec.entity_id in credited,
                    )
                    status = "skipped" if getattr(entry, "was_deduped", False) else "created"
        except Exception as exc:
            outcome.add(rec.entity_id, "failed", row_refusal(rec.entity_id, exc),
                        fix=getattr(exc, "fix", None))
            continue
        existing_keys.add(rec.idempotency_key)
        existing_entities.add(rec.entity_id)
        outcome.add(rec.entity_id, status)
    return outcome


async def _upsert_doc(session, company_id, user, role, settings, rec: DocImportRecord, *, origin: str) -> OutcomeStatus:
    """Refresh an imported document's editable fields through the normal document edit."""
    row = await _get_doc(session, company_id, rec.entity_id)
    fields_changed = _doc_import_fields_changed(row.state, rec.data)
    if not fields_changed:
        return "skipped"
    canonical_patch = json.dumps(fields_changed, sort_keys=True, separators=(",", ":"), default=str)
    upsert_idem = (
        f"{rec.idempotency_key}:upsert:"
        f"{hashlib.sha256(canonical_patch.encode()).hexdigest()}"
    )
    result = await write_doc_patch(
        session, company_id, role, settings, user, rec.entity_id,
        DocPatch(fields_changed=fields_changed, idempotency_key=upsert_idem, expected_version=row.version),
        origin=origin,
    )
    return "skipped" if result.get("event_id") is None else "updated"


async def create_imported_doc(
    session, company_id, user, role: str, settings: dict, rec: DocImportRecord, base_currency: str, *,
    post_ledger: bool, origin: str, funds: tuple[str | None, dict[str, str]] = (None, {}),
    credited: bool = True,
):
    """Write one imported document and, when it is issued into live books, what its import
    treatment books for it (import_treatment): nothing when the opening balances hold it,
    otherwise the entries the app posts for it (_import_auto_je). ``funds``: the document's
    fund and its lines' own (by line number), chosen on the import screen and written before
    anything posts. ``credited`` False: no credit note names the document, so none is looked for
    (invoices_credited). Shared by the single and batch imports; returns the doc.created entry."""
    from celerp.services import auto_je

    if (refused := schedule_fields_refusal(rec.data)) is not None:
        raise HTTPException(status_code=422, detail=refused)
    await _lock_imported_contact(session, company_id, "doc", rec.data)
    numbered = await free_import_numbers(session, company_id, rec.entity_id, rec.data,
                                         doc_type=rec.data.get("doc_type"))
    if auto_je.imported_issue_kind(rec.data) is not None:
        _require_doc_rate_http(rec.data, base_currency)
    refuse_malformed_input(rec.data)
    # Checked as creating the document checks them; the file's own taxes and amounts are what is stored.
    build_written_taxes(copy.deepcopy(rec.data), settings)
    await check_imported_snapshot(session, company_id, rec.entity_id, rec.data, base_currency, credited=credited)
    await require_ship_from(session, company_id, rec.data.get("from_location_id"))
    priced = numbered
    if str(rec.data.get("status") or "draft") not in UNISSUED_STATUSES:
        refuse_unset_line_tax(rec.data.get("line_items"))
        auto_je.refuse_unissuable_taxes(settings, rec.data.get("doc_type"), rec.data)
    elif rec.data.get("total") in (None, ""):
        # A draft the file gives no totals for is worth what its lines are, as in the app.
        priced = money_from_lines(numbered, numbered.get("currency") or base_currency)
    refuse_negative_taxes(priced)
    # Decided from the document as the file gives it, so the choice outlasts a hold.
    treatment = import_treatment(rec.entity_id, priced, post_ledger=post_ledger)

    for held in (False, True):
        data = imported_settlement_free(priced)
        received: list[dict] = []
        if post_ledger:
            kind = auto_je.imported_issue_kind(data)
            if kind == "bill":
                await require_line_destinations(session, company_id, data.get("line_items"))
            if treatment == RECORD_NOW and kind in ("purchase_order", "bill"):
                data, received = imported_booked_now(data)
            else:
                data = await imported_opening_snapshot(session, company_id, data)
        try:
            entry = await emit_event(
                session,
                origin=origin,
                company_id=company_id,
                entity_id=rec.entity_id,
                entity_type="doc",
                event_type=DOC_CREATED,
                data=data,
                actor_id=user.id,
                location_id=None,
                source=rec.source,
                idempotency_key=rec.idempotency_key,
                metadata_=_import_metadata(rec.source_ts, data, post_ledger=post_ledger,
                                           request=import_digest(rec.entity_id, rec.data), treatment=treatment),
            )
            break
        except HTTPException as refused:
            # The event engine's refusal decides what a tax authority obligation governs, so the
            # import holds no second rule of it.
            key = refused.detail.get("message_key") if isinstance(refused.detail, dict) else None
            if held or key != "compliance.issue_unchecked":
                raise
            # Issued before it was imported, of a type a tax authority obligation governs: held
            # with its number and date, which only finalize_document's answer issues, and that
            # is when it is booked as its treatment says (complete_finalize). A held document
            # holds no payment, so one the file says was paid is refused.
            if to_decimal(priced.get("amount_paid") or 0) != 0 or priced.get("payments"):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "doc_import.settlement_held",
                    number=str(priced.get("doc_number") or priced.get("ref_id")
                               or rec.entity_id.removeprefix("doc:")))) from None
            priced = held_issued_in(priced, IMPORTED)
    if getattr(entry, "was_deduped", False):
        return entry
    data = await _chosen_funds(session, company_id, user, rec, data, *funds)
    if credited or data.get("doc_type") == "credit_note":
        await settle_imported_credit(session, company_id, user.id, entry.entity_id, data)
    if treatment == RECORD_NOW:
        await _import_auto_je(session, company_id, user, role, settings, entry.entity_id, data, received,
                              key=rec.idempotency_key, base_currency=base_currency)
    return entry


async def _chosen_funds(session, company_id, user, rec: DocImportRecord, data: dict, document: str | None,
                        lines: dict[str, str]) -> dict:
    """``data`` (the document just created) with the funds chosen for it and its lines
    written as the importing user's choice."""
    if document is None and not lines:
        return data
    state = (await _get_doc(session, company_id, rec.entity_id)).state or {}
    ids = [li.get("line_id") for li in state.get("line_items") or [] if isinstance(li, dict)]
    entry = await write_fund_choices(
        session, company_id, rec.entity_id, state, actor_id=user.id, idempotency_key=f"{rec.idempotency_key}:funds",
        lines={ids[int(n) - 1]: value for n, value in lines.items()},
        **({"document": document} if document is not None else {}))
    if entry is None:
        return data
    written = entry.data["fields_changed"]
    chosen = {**data, **{key: change["new"] for key, change in written.items() if key != "line_items"}}
    if "line_items" in written:
        chosen["line_items"] = [{**line, **{key: new.get(key) for key in LINE_KEYS}}
                                for line, new in zip(data["line_items"], written["line_items"]["new"])]
    return chosen
