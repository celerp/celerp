# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Migration sink for operational documents and their settlements.

Documents are written by the same import service as the document batch route and
settlements by the same payment service as the record-payment route. An issued
document posts the entry its source books carry, on the accounts its lines name,
in place of Celerp's default posting. An issued document arrives unpaid; its paid
state comes from the settlements imported after it, from the credit and debit notes
applied to it, and from the amount its source books record as paid before they
started, which settles it on its own control account since the starting balances
already carry that money. A debit note has no Celerp document: its entry posts on the
bill it notes as a journal fallback, applied to the bill as a payment. A sold line
that carries its cost of sales posts it too, from inventory.

A migration's stock arrives as inventory positions and adjustments, never through a
document. A bill records each receipt of its goods as a receipt onto the item's lot, and
an invoice each delivery as a sold lot fulfilled on its line, so the document actions
that return, undo or reverse goods work on them as on any other. A document with no
receipt or delivery moved no goods and can still receive or fulfil them.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

from fastapi import HTTPException

from celerp.accounting_roles import AccountRole, catalog_refusal
from celerp.importers.results import RecordOutcome, row_refusal
from celerp.tax_regimes import tax_name_key, taxes_on
from celerp.importers.schema import (
    CIFDocument,
    CIFSettlement,
    CIFSourceRecord,
    DocumentType,
    ReconciliationExpectations,
    ReconciliationMeasure,
    SettlementType,
)
from celerp.importers.sinks import DestinationMeasurement, SinkBatchResult, SinkContext
from celerp.models.company import Company
from celerp.models.projections import Projection
from celerp.services.account_roles import current_settings, source_control
from celerp.services.business_time import business_today
from celerp.services.doc_balance import outstanding_balance
from celerp.services.migration_core_sink import (
    acting_member,
    deterministic_id,
    import_prepared,
    mapped_targets,
    run_targets,
    sink_result,
)
from celerp.services.money import money_total, money_value, round_money, split_to_base, to_decimal, to_float, to_stored_float
from celerp_docs import import_service
from celerp_docs.doc_money import refuse_negative_taxes
from celerp_docs.import_service import DOC_CREATED
from celerp_docs.routes import (
    DocImportRecord,
    apply_credit_note,
    apply_doc_payment,
    record_historical_delivery,
    record_historical_receipt,
)

DOC = "doc"
JOURNAL = "journal_entry"
SETTLEMENT = "settlement"
ITEM = "item"
CONTACT = "contact"
ACCOUNT = "account"
TAX = "tax"
# The role whose source control account an imported document's balance sits on.
_PARTY_ROLE = {"invoice": AccountRole.RECEIVABLE, "credit_note": AccountRole.RECEIVABLE,
               "bill": AccountRole.PAYABLE, "debit_note": AccountRole.PAYABLE}

# Celerp status of an imported document, by type and source status. Issued sales
# and purchase documents arrive unpaid; orders and quotes carry no money.
_STATUS = {
    DocumentType.INVOICE: {"draft": "draft", "awaiting_payment": "final", "paid": "final", "void": "void"},
    DocumentType.CREDIT_NOTE: {"draft": "draft", "awaiting_payment": "final", "paid": "final", "void": "void"},
    DocumentType.BILL: {"draft": "draft", "awaiting_payment": "awaiting_payment", "paid": "awaiting_payment", "void": "void"},
    DocumentType.PURCHASE_ORDER: {"draft": "draft", "awaiting_payment": "sent", "paid": "sent", "void": "void"},
    DocumentType.QUOTATION: {"draft": "draft", "awaiting_payment": "sent", "paid": "sent", "void": "void"},
}
# Sign of a line's net and tax on the ledger, debit positive, for documents that post.
_LINE_SIGN = {DocumentType.INVOICE: -1, DocumentType.CREDIT_NOTE: 1, DocumentType.BILL: 1, DocumentType.DEBIT_NOTE: -1}
_SETTLES = {SettlementType.RECEIPT: DocumentType.INVOICE, SettlementType.PAYMENT: DocumentType.BILL}
_SETTLEMENT_KIND = {DocumentType.INVOICE.value: SettlementType.RECEIPT.value, DocumentType.BILL.value: SettlementType.PAYMENT.value}
# Source status a Celerp status reconciles against.
_SOURCE_STATUS = {"paid": "paid", "draft": "draft", "void": "void"}
_DOC_MEASURES = {
    ReconciliationMeasure.DOCUMENT_COUNT,
    ReconciliationMeasure.DOCUMENT_TOTAL,
    ReconciliationMeasure.DOCUMENT_STATUS,
    ReconciliationMeasure.DOCUMENT_RESIDUAL,
    ReconciliationMeasure.SETTLEMENT_ALLOCATION,
}


class DocsMigrationSink:
    key = "celerp-docs"
    groups = frozenset({"documents", "settlements"})
    batch_size = 500

    async def import_batch(self, context: SinkContext, records: Sequence[CIFSourceRecord]) -> SinkBatchResult:
        if all(isinstance(r, CIFSettlement) for r in records):
            return sink_result(records, await _import_settlements(context, records), SETTLEMENT)
        return sink_result(records, await _import_documents(context, records), DOC)

    async def reconcile(
        self, context: SinkContext, expectations: ReconciliationExpectations
    ) -> list[DestinationMeasurement]:
        """Count, total and status per document type, what each document still owes, and
        settlement allocations per kind, over the documents this run imported."""
        wanted = [e for e in expectations.expectations if e.measure in _DOC_MEASURES]
        if not wanted:
            return []
        counts: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        statuses: dict[str, Decimal] = defaultdict(Decimal)
        allocated: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        owed: dict[str, Decimal | None] = {}
        for doc_id, source_id in (await run_targets(context, DOC)).items():
            row = await context.session.get(Projection, (context.company_id, doc_id))
            if row is None:
                continue
            state = row.state or {}
            doc_type, currency = str(state.get("doc_type") or ""), str(state.get("currency") or "")
            counts[(doc_type, currency)] += 1
            totals[(doc_type, currency)] = money_total((totals[(doc_type, currency)], to_decimal(state.get("total") or 0)))
            status = str(state.get("status") or "")
            statuses[f"{doc_type}:{_SOURCE_STATUS.get(status, 'awaiting_payment')}"] += 1
            owed[source_id] = outstanding_balance(state)
            for payment in state.get("payments", []):
                if payment.get("method") == "migration" and payment.get("status") == "active":
                    kind = _SETTLEMENT_KIND.get(doc_type, doc_type)
                    allocated[(kind, str(payment.get("currency") or currency))] = money_total((allocated[(kind, str(payment.get("currency") or currency))], to_decimal(payment["amount"])))
        out = []
        for e in wanted:
            if e.measure == ReconciliationMeasure.DOCUMENT_COUNT:
                actual = counts.get((e.key, e.currency or ""), Decimal(0))
            elif e.measure == ReconciliationMeasure.DOCUMENT_TOTAL:
                actual = totals.get((e.key, e.currency or ""), Decimal(0))
            elif e.measure == ReconciliationMeasure.DOCUMENT_STATUS:
                actual = statuses.get(e.key, Decimal(0))
            elif e.measure == ReconciliationMeasure.DOCUMENT_RESIDUAL:
                if (balance := owed.get(e.key, Decimal(0))) is None:
                    continue    # a balance that is not a number stays unmeasured, never counted as 0
                actual = round_money(balance, e.currency)
            else:
                actual = allocated.get((e.key, e.currency or ""), Decimal(0))
            out.append(DestinationMeasurement(e.measure, e.key, e.currency, actual))
        return out


async def _tax_codes(context: SinkContext, docs: Sequence[CIFDocument]) -> tuple[dict[str, dict], dt.date]:
    """Source tax code -> the company's stored tax list row this run imported it as (by name), and
    the company's business today, the day a document with no issue date charges on."""
    names = await mapped_targets(context, TAX, [x.tax_code_external_id for d in docs for li in d.line_items
                                                for x in li.taxes])
    company = await context.session.get(Company, context.company_id)
    settings = company.settings or {}
    rows = {tax_name_key(t["name"]): t for t in settings.get("taxes") or []}
    return ({code: rows[tax_name_key(name)] for code, name in names.items() if tax_name_key(name) in rows},
            business_today(settings.get("timezone")))


async def _base_currency(context: SinkContext) -> str:
    company = await context.session.get(Company, context.company_id)
    return str((company.settings or {}).get("currency") or "USD").upper()


def _money(amount: Decimal, currency: str) -> float:
    """An imported amount as stored: refused by name when it is finer than ``currency``'s minor
    unit or past what the books hold (money_value), never rounded into another figure."""
    return to_stored_float(money_value(amount, currency, zero_ok=True))


# ── Documents ─────────────────────────────────────────────────────────────────

async def _import_documents(context: SinkContext, records: Sequence[CIFSourceRecord]) -> list[RecordOutcome]:
    """Write the batch's documents, post their entries, then apply its notes."""
    member = await acting_member(context)
    base = await _base_currency(context)
    docs = [r for r in records if isinstance(r, CIFDocument)]
    contacts = await mapped_targets(context, CONTACT, [d.contact_external_id for d in docs])
    items = await mapped_targets(context, ITEM, [li.item_external_id for d in docs for li in d.line_items])
    accounts = await mapped_targets(context, ACCOUNT, [
        *(a for d in docs for li in d.line_items for a in (li.account_external_id,
                                                           *(x.tax_account_external_id for x in li.taxes))),
        *(a for d in docs for a in d.metadata.get("withheld") or {}),
        *(a for d in docs for a in (d.metadata.get("cost_of_sales") or {}).values()),
    ])
    taxes, today = await _tax_codes(context, docs)
    names = {}
    for contact_id in contacts.values():
        row = await context.session.get(Projection, (context.company_id, contact_id))
        names[contact_id] = (row.state or {}).get("name") if row else None
    # A line names its item's SKU and name as a line raised in Celerp does: receiving and
    # returning goods find the lot by them.
    identities = {}
    for item_id in items.values():
        row = await context.session.get(Projection, (context.company_id, item_id))
        state = (row.state or {}) if row else {}
        identities[item_id] = {k: state[k] for k in ("sku", "name") if state.get(k)}
    prepared = [
        "" if isinstance(r, CIFDocument) and r.doc_type == DocumentType.DEBIT_NOTE
        else _doc_record(context, r, base, contacts, items, identities, accounts, taxes, today, names)
        for r in records
    ]

    async def write(ready: list[DocImportRecord]):
        return await import_service.import_doc_records(
            context.session, context.company_id, member.user, member.role, member.settings, ready,
            origin="migration", post_ledger=False,
        )

    outcomes = await import_prepared([p for p in prepared if p != ""], write)
    written = iter(outcomes)
    outcomes = [None if p == "" else next(written) for p in prepared]
    imported = {r.source_external_id: o.entity_id for r, o in zip(records, outcomes)
                if o is not None and o.status in ("created", "skipped")}
    imported = {**await mapped_targets(context, DOC, [k for d in docs for k in d.metadata.get("applications") or {}]),
                **imported}
    result = []
    for record, outcome in zip(records, outcomes):
        if outcome is None:
            outcome = await _import_debit_note(context, record, base, contacts, accounts, imported)
        elif outcome.status in ("created", "skipped"):
            outcome = await _post_document(context, record, base, contacts, accounts, items, imported, outcome)
        result.append(outcome)
    return result


def _doc_record(
    context: SinkContext,
    record: CIFSourceRecord,
    base: str,
    contacts: dict[str, str],
    items: dict[str, str],
    identities: dict[str, dict],
    accounts: dict[str, str],
    taxes: dict[str, dict],
    today: dt.date,
    names: dict[str, str | None],
) -> DocImportRecord | dict:
    """The document import record for one source document, or why there is none.

    Lines take the normal Celerp shape: quantity, the source unit price, a percentage
    discount, the line's tax by code and its rate on the document's issue date (``today``
    without one), and the line total, which is exact."""
    if not isinstance(record, CIFDocument):
        return catalog_refusal("migration.record.wrong_group", record_type=type(record).__name__)
    label = catalog_refusal("migration.label.document", ref=record.ref or record.source_external_id)
    statuses = _STATUS.get(record.doc_type)
    if statuses is None:
        return catalog_refusal("migration.record.kind_not_importable", label=label, kind=record.doc_type.value)
    problem = _posting_problem(record, label, contacts, accounts)
    if problem is not None:
        return problem
    currency = _currency(record, base)
    if currency != base and record.exchange_rate is None:
        return catalog_refusal("migration.record.no_exchange_rate", label=label, currency=currency)
    contact_id = contacts.get(record.contact_external_id) if record.contact_external_id else None
    day = record.issue_date or today
    lines = []
    for line in record.line_items:
        item_id = None
        if line.item_external_id:
            item_id = items.get(line.item_external_id)
            if item_id is None:
                return catalog_refusal("migration.record.item_not_imported", label=label, item=line.item_external_id)
        line_taxes = []
        for tax in line.taxes:
            if tax.tax_code_external_id is None:
                continue
            if tax.tax_code_external_id not in taxes:
                return catalog_refusal("migration.record.tax_code_not_imported", label=label,
                                       tax_code=tax.tax_code_external_id)
            row = taxes[tax.tax_code_external_id]
            charged = taxes_on([row], day)
            if not charged:
                return catalog_refusal("settings.no_rate_in_force", name=row["name"], date=day.isoformat())
            line_taxes.append({"code": row["name"], "rate": charged[0]["rate"], "amount": _money(tax.amount, currency)})
        lines.append({k: v for k, v in {
            **identities.get(item_id, {}),
            "item_id": item_id,
            "description": line.description,
            "account_code": accounts.get(line.account_external_id) if line.account_external_id else None,
            "quantity": float(line.quantity),
            "unit_price": to_stored_float(line.unit_price),
            "discount_pct": to_stored_float(line.discount_percent) if line.discount_percent else None,
            "taxes": line_taxes or None,
            "line_total": _money(line.total_price, currency),
            "tracking": line.tracking or None,
        }.items() if v is not None})
    tax = record.tax_total or Decimal(0)
    status = statuses[record.status]
    data = {
        "doc_type": record.doc_type.value,
        "status": status,
        **_conversion(context, record),
        "valid_until": record.metadata.get("valid_until"),
        "contact_id": contact_id,
        "contact_name": names.get(contact_id) if contact_id else None,
        "contact_billing_address": record.metadata.get("billing_address"),
        "ref_id": record.ref,
        "doc_number": record.ref,
        "issue_date": record.issue_date.isoformat() if record.issue_date else None,
        "due_date": record.payment_due_date.isoformat() if record.payment_due_date else None,
        "currency": currency,
        "conversion_rate": float(record.exchange_rate) if currency != base else None,
        "line_items": lines,
        "subtotal": _money(record.total - tax, currency),
        "tax": _money(tax, currency),
        "total": _money(record.total, currency),
        # An issued bill with stock lines whose source keeps no record of their receipt: whether
        # the goods came in is not known. Issuing a bill is no evidence they did, and asking to
        # receive them could count stock the imported opening balances already hold.
        "receipt_unknown": True if (
            record.doc_type == DocumentType.BILL and status not in ("draft", "void")
            and not record.metadata.get("receipts") and any(li.get("item_id") for li in lines)) else None,
    }
    try:
        refuse_negative_taxes(data)
    except HTTPException as refused:
        return refused.detail
    return DocImportRecord(
        entity_id=f"doc:{deterministic_id(context, record.source_type, record.source_external_id)}",
        event_type=DOC_CREATED,
        data={k: v for k, v in data.items() if v is not None},
        source="migration",
        idempotency_key=context.idempotency_key(record, "created"),
    )


def _conversion(context: SinkContext, record: CIFDocument) -> dict:
    """The links Celerp's own conversions write: a quotation or order converted, naming the
    record it became, and an invoice or bill naming the quotation or order it came from."""
    out: dict = {}
    became = record.metadata.get("converted_to")
    if became:
        target = deterministic_id(context, became["source_type"], became["external_id"])
        out.update(status="converted", converted_to=f"doc:{target}", converted_to_type=became["doc_type"])
    came = record.metadata.get("converted_from")
    if came and record.doc_type == DocumentType.INVOICE:
        out["source_quotation_id"] = f"doc:{deterministic_id(context, came['source_type'], came['external_id'])}"
    elif came and record.doc_type == DocumentType.BILL:
        out["source_po_ref"] = came["ref"] or ""
    return out


def _currency(record: CIFDocument | CIFSettlement, base: str) -> str:
    return (record.currency or base).upper()


def _rate(record: CIFDocument | CIFSettlement, base: str) -> float | None:
    """The rate a foreign record converts at, passed on so Celerp books the same base amounts."""
    return float(record.exchange_rate) if _currency(record, base) != base else None


def _posts(record: CIFDocument) -> bool:
    return record.doc_type in _LINE_SIGN and record.status in ("awaiting_payment", "paid")


def _posting_problem(
    record: CIFDocument, label: dict, contacts: dict[str, str], accounts: dict[str, str]
) -> dict | None:
    """Why the document (``label``) cannot have its contact or posting accounts, or None."""
    if record.contact_external_id and record.contact_external_id not in contacts:
        return catalog_refusal("migration.record.contact_not_imported", label=label, contact=record.contact_external_id)
    if not _posts(record):
        return None
    for line in record.line_items:
        for account, amount in _postings(record, line):
            if amount and account not in accounts:
                return catalog_refusal("migration.record.account_not_imported", label=label, account=account)
    for account in record.metadata.get("withheld") or {}:
        if account not in accounts:
            return catalog_refusal("migration.record.account_not_imported", label=label, account=account)
    return None


def _postings(record: CIFDocument, line) -> list[tuple[str | None, Decimal | None]]:
    """(source account, amount) a line posts, before its sign: its net, then each tax, then
    any cost of sales, to the cost account and back out of inventory."""
    out = [(line.account_external_id, line.total_price),
           *((tax.tax_account_external_id, tax.amount) for tax in line.taxes)]
    if line.cost_basis:
        cost = record.metadata.get("cost_of_sales") or {}
        out += [(cost.get("cost_account"), -line.cost_basis), (cost.get("inventory_account"), line.cost_basis)]
    return out


def _entries(record: CIFDocument, base: str, accounts: dict[str, str]) -> list[dict]:
    """The document's own line postings in the base currency, debit positive by its type.
    A foreign document's net and tax convert from its running total at its own rate, so
    the lines add up to its converted total; cost of sales is already in the base currency."""
    sign = _LINE_SIGN[record.doc_type]
    converted = iter(split_to_base([x for line in record.line_items
                                    for x in (line.total_price, *(tax.amount for tax in line.taxes))],
                                   record.exchange_rate or 1, base))
    entries = []
    for line in record.line_items:
        for index, (account, amount) in enumerate(_postings(record, line)):
            value = to_stored_float(sign * (next(converted) if index <= len(line.taxes)
                                            else round_money(amount, base)))
            if value:
                entries.append({"account": accounts[account], "debit": max(value, 0.0), "credit": max(-value, 0.0)})
    return entries


async def _post_document(
    context: SinkContext, record: CIFDocument, base: str, contacts: dict[str, str], accounts: dict[str, str],
    items: dict[str, str], imported: dict[str, str], outcome: RecordOutcome,
) -> RecordOutcome:
    """Post an issued document's entry, record the receipts and deliveries that moved its
    goods, apply a credit note to its invoices, and record what was paid on it before the
    source books started. An invoice's entry carries the cost of
    sales each line booked, so later deliveries, returns and cost corrections true it up."""
    from celerp.services import auto_je

    if not _posts(record):
        return outcome
    label = catalog_refusal("migration.label.document", ref=record.ref or record.source_external_id)
    try:
        async with context.session.begin_nested():
            delivered = _deliveries(context, record, items)
            await auto_je.create_for_imported_document(
                context.session, company_id=context.company_id, user_id=context.user_id,
                doc_id=outcome.entity_id, doc_type=record.doc_type.value,
                contact_id=contacts.get(record.contact_external_id or ""),
                party_account=await _party_account(context, record),
                entries=_entries(record, base, accounts), ts=_date(record),
                cogs_allocations=_cogs_allocations(record, base, delivered),
            )
            await _record_movements(context, record, items, outcome.entity_id, delivered)
            for invoice, amount in (record.metadata.get("applications") or {}).items():
                if invoice not in imported:
                    raise ValueError(f"invoice {invoice} was not imported.")
                await apply_credit_note(
                    context.session, context.company_id, outcome.entity_id, imported[invoice],
                    _money(to_decimal(amount), _currency(record, base)), payment_date=_date(record),
                    actor_id=context.user_id, source="migration",
                    idempotency_key=context.idempotency_key(record, f"applied:{invoice}"),
                )
            if paid := record.metadata.get("paid_at_start"):
                await apply_doc_payment(
                    context.session, context.company_id, outcome.entity_id,
                    {"amount": _money(to_decimal(paid), _currency(record, base)), "payment_date": _date(record),
                     "bank_account": await _party_account(context, record), "method": "starting_balance", "conversion_rate": _rate(record, base)},
                    source="migration", actor_id=context.user_id,
                    idempotency_key=context.idempotency_key(record, "paid_at_start"), commit=False,
                    moves_cash=False,
                )
            # Tax the customer kept back settles the invoice from the withholding account.
            for account, amount in (record.metadata.get("withheld") or {}).items():
                await apply_doc_payment(
                    context.session, context.company_id, outcome.entity_id,
                    {"amount": _money(to_decimal(amount), _currency(record, base)), "payment_date": _date(record),
                     "bank_account": accounts[account], "method": "withholding",
                     "conversion_rate": _rate(record, base)},
                    source="migration", actor_id=context.user_id,
                    idempotency_key=context.idempotency_key(record, f"withheld:{account}"), commit=False,
                    moves_cash=False,
                )
    except Exception as exc:
        return RecordOutcome("", "failed", row_refusal(label, exc))
    return outcome


async def _party_account(context: SinkContext, record: CIFDocument) -> str:
    """The source books' control account for the document's customer or supplier balance."""
    return source_control(await current_settings(context.session, context.company_id),
                          _PARTY_ROLE[record.doc_type.value])


async def _import_debit_note(
    context: SinkContext, record: CIFDocument, base: str, contacts: dict[str, str], accounts: dict[str, str],
    imported: dict[str, str],
) -> RecordOutcome:
    """Post a debit note as a journal fallback on its bill and apply it as a payment."""
    from celerp.services import auto_je

    label = catalog_refusal("migration.label.debit_note", ref=record.ref or record.source_external_id)
    if _currency(record, base) != base and record.exchange_rate is None:
        return RecordOutcome("", "rejected", catalog_refusal("migration.record.no_exchange_rate", label=label,
                                                             currency=record.currency))
    applications = record.metadata.get("applications") or {}
    bill_id = imported.get(next(iter(applications), ""))
    if bill_id is None or len(applications) != 1:
        return RecordOutcome("", "rejected", catalog_refusal("migration.record.bill_not_imported", label=label))
    problem = _posting_problem(record, label, contacts, accounts)
    if problem is not None:
        return RecordOutcome("", "rejected", problem)
    suffix = f"dn:{deterministic_id(context, record.source_type, record.source_external_id)}"
    try:
        async with context.session.begin_nested():
            payable = await _party_account(context, record)
            await auto_je.create_for_imported_document(
                context.session, company_id=context.company_id, user_id=context.user_id,
                doc_id=bill_id, doc_type=record.doc_type.value,
                contact_id=contacts.get(record.contact_external_id or ""),
                party_account=payable,
                entries=_entries(record, base, accounts), ts=_date(record), suffix=suffix,
            )
            entry, _amount = await apply_doc_payment(
                context.session, context.company_id, bill_id,
                {"amount": _money(record.total, _currency(record, base)), "payment_date": _date(record),
                 "bank_account": payable, "method": "debit_note", "conversion_rate": _rate(record, base)},
                source="migration", actor_id=context.user_id,
                idempotency_key=context.idempotency_key(record, "applied"), commit=False,
                moves_cash=False,
            )
    except Exception as exc:
        return RecordOutcome("", "failed", row_refusal(label, exc))
    status = "skipped" if getattr(entry, "was_deduped", False) else "created"
    return RecordOutcome(f"je:auto:{bill_id}:{suffix}", status, entity_type=JOURNAL)


def _moved(line: dict, items: dict[str, str]) -> dict:
    """One line of a receipt or delivery, on the Celerp item its source item became."""
    if line["item"] not in items:
        raise ValueError(f"item {line['item']} was not imported.")
    return {"line": line["line"], "item_id": items[line["item"]], "quantity": Decimal(line["quantity"]),
            "cost": to_decimal(line["value"])}


def _deliveries(context: SinkContext, record: CIFDocument, items: dict[str, str]) -> list[dict]:
    """An invoice's deliveries, one sold lot per line of each delivery, in delivery order.
    A lot's id is fixed by the delivery, the invoice line and the item, so no two deliveries
    of a line share one. Empty for any other document."""
    if record.doc_type != DocumentType.INVOICE:
        return []
    return [{**_moved(ln, items), "date": delivery["date"], "lot_id": "item:" + str(deterministic_id(
                context, record.source_type,
                f"{delivery['source']}:{record.source_external_id}:line:{ln['line']}:{ln['item']}"))}
            for delivery in record.metadata.get("deliveries") or [] for ln in delivery["lines"]]


def _cogs_allocations(record: CIFDocument, base: str, delivered: list[dict]) -> dict:
    """The cost of sales an invoice's entry books, per line index, in the shape an invoice
    finalized in Celerp records it: the amount the source booked for the line, each sold lot
    that delivered part of it at that lot's unit cost, and the quantity not yet delivered.
    Lines that book no cost of sales are left out."""
    if record.doc_type != DocumentType.INVOICE:
        return {}
    allocations = {}
    for index, line in enumerate(record.line_items):
        if not line.cost_basis or line.quantity <= 0:
            continue
        sold = [lot for lot in delivered if lot["line"] == index]
        quantity = sum((lot["quantity"] for lot in sold), Decimal(0))
        allocations[str(index)] = {
            "lots": [{"lot_entity_id": lot["lot_id"], "qty": float(lot["quantity"]),
                      "unit_cost": float(lot["cost"] / lot["quantity"])} for lot in sold],
            "provisional_qty": float(line.quantity - quantity),
            "amount": _money(line.cost_basis, base),
        }
    return allocations


async def _record_movements(
    context: SinkContext, record: CIFDocument, items: dict[str, str], doc_id: str, delivered: list[dict],
) -> None:
    """Record each receipt of a bill's goods, and each sold lot an invoice's deliveries became."""
    if record.doc_type == DocumentType.BILL:
        for receipt in record.metadata.get("receipts") or []:
            await record_historical_receipt(
                context.session, context.company_id, doc_id, lines=[_moved(ln, items) for ln in receipt["lines"]],
                received_on=receipt["date"], actor_id=context.user_id, source="migration",
                idempotency_key=context.idempotency_key(record, f"received:{receipt['source']}"),
            )
    if delivered:
        await record_historical_delivery(
            context.session, context.company_id, doc_id, lines=[
                {**lot, "quantity": float(lot["quantity"]), "cost": to_float(lot["cost"])} for lot in delivered],
            actor_id=context.user_id, source="migration", idempotency_key=context.idempotency_key(record, "delivered"),
        )


def _date(record: CIFDocument) -> str | None:
    return record.issue_date.isoformat() if record.issue_date else None


# ── Settlements ───────────────────────────────────────────────────────────────

async def _import_settlements(context: SinkContext, records: Sequence[CIFSourceRecord]) -> list[RecordOutcome]:
    base = await _base_currency(context)
    settlements = [r for r in records if isinstance(r, CIFSettlement)]
    docs = await mapped_targets(context, DOC, [a.document_external_id for s in settlements for a in s.allocations])
    banks = await mapped_targets(context, ACCOUNT, [s.bank_account_external_id for s in settlements])
    outcomes = []
    for record in records:
        if not isinstance(record, CIFSettlement):
            outcomes.append(RecordOutcome("", "rejected", catalog_refusal("migration.record.wrong_group", record_type=type(record).__name__)))
            continue
        reason = await _settlement_problem(context, record, base, docs, banks)
        if reason is not None:
            outcomes.append(RecordOutcome("", "rejected", reason))
            continue
        outcomes.append(await _settle(context, record, docs, banks[record.bank_account_external_id], base))
    return outcomes


def _settlement_label(record: CIFSettlement) -> dict:
    """A receipt or payment named by its source reference."""
    return catalog_refusal(f"migration.label.{record.settlement_type.value}", ref=record.source_ref or record.source_external_id)


async def _settlement_problem(
    context: SinkContext, record: CIFSettlement, base: str, docs: dict[str, str], banks: dict[str, str]
) -> dict | None:
    """Why a settlement cannot be imported as payments on its documents, or None."""
    label = _settlement_label(record)
    if _currency(record, base) != base and record.exchange_rate is None:
        return catalog_refusal("migration.record.no_exchange_rate", label=label, currency=record.currency)
    if record.bank_account_external_id not in banks:
        return catalog_refusal("migration.record.bank_account_not_imported", label=label,
                               account=record.bank_account_external_id)
    allocated = money_total(a.amount for a in record.allocations)
    if not record.allocations or allocated != record.amount:
        return catalog_refusal("migration.record.unallocated", label=label, amount=str(record.amount - allocated))
    settles = _SETTLES[record.settlement_type]
    for allocation in record.allocations:
        doc_id = docs.get(allocation.document_external_id)
        if doc_id is None:
            return catalog_refusal("migration.record.document_not_imported", label=label,
                                   document=allocation.document_external_id)
        row = await context.session.get(Projection, (context.company_id, doc_id))
        if row is None or (row.state or {}).get("doc_type") != settles.value:
            return catalog_refusal("migration.record.document_not_kind", label=label,
                                   document=allocation.document_external_id, kind=settles.value)
    return None


async def _settle(
    context: SinkContext, record: CIFSettlement, docs: dict[str, str], bank_code: str, base: str
) -> RecordOutcome:
    """Record every allocation as a payment on its document, all or none."""
    settlement_id = str(deterministic_id(context, record.source_type, record.source_external_id))
    applied = 0
    try:
        async with context.session.begin_nested():
            for index, allocation in enumerate(record.allocations):
                doc_id = docs[allocation.document_external_id]
                entry, _amount = await apply_doc_payment(
                    context.session, context.company_id, doc_id,
                    {
                        "amount": to_stored_float(allocation.amount),
                        "payment_date": record.settlement_date.isoformat(),
                        "bank_account": bank_code,
                        "method": "migration",
                        "conversion_rate": _rate(record, base),
                    },
                    source="migration",
                    actor_id=context.user_id,
                    idempotency_key=context.idempotency_key(record, f"allocation:{index}"),
                    commit=False,
                )
                if not getattr(entry, "was_deduped", False):
                    applied += 1
    except Exception as exc:
        return RecordOutcome("", "failed", row_refusal(_settlement_label(record), exc))
    return RecordOutcome(settlement_id, "created" if applied else "skipped")


SINK = DocsMigrationSink()
