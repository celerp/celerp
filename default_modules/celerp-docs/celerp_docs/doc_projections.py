# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

from celerp.services.doc_balance import CREDITED_DOC_TYPES, amount_due, credited_amount, payment_balances
from celerp.services.document_lines import received_line_index
from celerp.services.money import discount_from_inputs, document_line_amount, held, money_net, money_total, round_money, to_decimal, to_float, to_stored_float
from celerp_docs.doc_constants import LEGACY_CONTACT_FIELDS
from celerp_docs.doc_money import LIST_TOTAL_FIELDS, list_money, list_totals


def _fold_legacy_list_contact(state: dict) -> None:
    """Move legacy List counterparty fields onto contact_id/contact_name; a canonical value wins."""
    for legacy, canonical in LEGACY_CONTACT_FIELDS.items():
        value = state.pop(legacy, None)
        if value and not state.get(canonical):
            state[canonical] = value


def _legacy_list_totals(state: dict) -> dict:
    """The totals a list event written before events carried them was given: tax on each line
    before the header discount. Replay only, so a saved list keeps the totals it was saved with."""
    currency = state.get("currency")
    items = state.get("line_items", [])

    subtotal = round_money(money_total((document_line_amount(i, currency) or Decimal(0)) for i in items), currency)
    state["subtotal"] = to_stored_float(subtotal)
    discount_amount = discount_from_inputs(state, subtotal, currency)
    if discount_amount is None:
        raise ValueError("Discount must be a number")
    state["discount_amount"] = to_stored_float(discount_amount)
    taxable = subtotal - discount_amount
    per_line_tax = sum(
        ((document_line_amount(i, currency) or Decimal(0)) * to_decimal(i.get("tax_rate", 0) or 0) / 100 for i in items),
        to_decimal(0),
    )
    if per_line_tax:
        tax_amount = round_money(per_line_tax, currency)
    else:
        tax_amount = round_money(taxable * to_decimal(state.get("tax", 0) or 0) / 100, currency)
    state["tax_amount"] = to_stored_float(tax_amount)
    state["total"] = to_stored_float(round_money(taxable + tax_amount, currency))
    return state


# The totals a recalculated list can restore (list.totals_recalculated). They belong to that list
# alone: a list created from another one's state (duplicate, import) starts without them.
RESTORE_POINT = "totals_before_recalc"


def _drop_receipt(current: dict) -> None:
    """Take off a transfer the receipt an earlier version's Move left on it."""
    for k in ("result", "to_location_id"):
        current.pop(k, None)


def _list_fields(current: dict, event_type: str, data: dict) -> dict:
    """A list with the fields of a list.created or list.updated applied, before its totals."""
    if event_type == "list.created":
        current.update({"entity_type": "list",
                        **{k: v for k, v in data.items() if k not in ("totals", RESTORE_POINT)}})
        _fold_legacy_list_contact(current)
        current.setdefault("status", "draft")
        current.setdefault("line_items", [])
        current.setdefault("subtotal", 0.0)
        current.setdefault("discount", 0.0)
        current.setdefault("discount_type", "flat")
        current.setdefault("tax", 0.0)
        current.setdefault("total", 0.0)
        return current
    for field, change in data["fields_changed"].items():
        if field == "currency" and current.get("currency") is not None and current.get("status") != "draft":
            continue  # a List's currency is fixed once it leaves draft
        current[LEGACY_CONTACT_FIELDS.get(field, field)] = change.get("new")
    if "totals" in data and "line_items" in data:
        current["line_items"] = data["line_items"]
    return current


def list_lines_and_totals(state: dict) -> tuple[list, dict]:
    """A list's lines with their amounts and taxes, and its totals, by the document rule
    (doc_money.list_money); the list itself is left untouched."""
    currency = state.get("currency")
    lines = [{**i, "line_total": to_stored_float(amount)}
             if isinstance(i, dict) and (amount := document_line_amount(i, currency)) is not None
             else deepcopy(i) for i in state.get("line_items") or []]
    return lines, list_money(state, [i for i in lines if isinstance(i, dict)], currency)


def with_list_totals(before: dict | None, event_type: str, data: dict) -> dict:
    """The data a list.created or list.updated is written with: its own, plus the ``totals`` it
    gives the list by the document rule (doc_money.list_money), with its lines' amounts and taxes
    as that rule gives them. A write to a saved list that changes none of its money keeps the
    totals the list holds, so saving one an earlier version totalled never re-totals it. Whether
    the money changed is read from the stored figures (held): only new totals are judged."""
    after = _list_fields(deepcopy(before) if before is not None else {}, event_type, data)
    if before is not None:
        with held():
            held_totals = list_totals(before)
            kept = held_totals == list_totals(after)
        if kept:
            return {**data, "totals": {k: before.get(k, held_totals[k]) for k in LIST_TOTAL_FIELDS}}
    lines, money = list_lines_and_totals(after)
    data = {**data, "totals": money}
    if event_type == "list.created":
        data["line_items"] = lines
    elif "line_items" in data["fields_changed"]:
        data["fields_changed"] = {**data["fields_changed"],
                                  "line_items": {**data["fields_changed"]["line_items"], "new": lines}}
    elif lines != (before or {}).get("line_items"):
        data["line_items"] = lines
    return data


def _apply_list_totals(current: dict, data: dict) -> dict:
    """The totals the event carries, or for an event written before events carried them, the
    totals the rule of that version gives (_legacy_list_totals)."""
    if "totals" not in data:
        return _legacy_list_totals(current)
    current.update(data["totals"])
    return current


# A document in one of these statuses was never issued, or no longer stands: it holds no
# payment, and nothing it is paid makes it read as paid.
UNISSUED_STATUSES = frozenset({"draft", "void"})


def _copy_issue_snapshot(current: dict, data: dict) -> None:
    """What an Issue saved: lines saved with their items (celerp-docs ``customs_snapshot``) replace
    the lines, and the document language it was issued in is kept, as are the legal facts a
    governed issue froze (celerp.compliance.guard.legal_facts). An event from before either
    keeps the lines it had, read from the items as they are now, and reads its language live."""
    if "line_items" in data:
        current.update({k: data[k] for k in ("line_items", "customs_saved")})
    for key in ("document_language", "legal_facts"):
        if data.get(key):
            current[key] = data[key]


def _left_of(payment: dict) -> Decimal:
    """What a payment still holds of amount_paid: its amount less what was refunded of it."""
    return money_net(payment.get("amount"), payment.get("refunded"))


def payment_status(state: dict, paid: Decimal, outstanding: Decimal) -> str:
    """Paid once nothing is owed; partial while a payment or an issued credit note
    (``credited``) has settled part of it; otherwise final."""
    if outstanding == 0:
        return "paid"
    return "partial" if paid > 0 or credited_amount(state) > 0 else "final"


def _receipt_status(current: dict) -> str:
    """The status a document holding receipts reads as, writing each line's received quantity
    onto it: received once every line has all it ordered, partly received otherwise."""
    line_items = current.get("line_items", [])
    received_on: dict[int, float] = {}
    for x in current.get("received_items") or []:
        idx = received_line_index(line_items, x)
        if idx is not None:
            received_on[idx] = received_on.get(idx, 0.0) + float(x.get("quantity_received", 0) or 0)
    all_received = True
    any_received = False
    for idx, line in enumerate(line_items):
        ordered = float(line.get("quantity", 0) or 0)
        rec_qty = received_on.get(idx, 0.0)
        # Update per-line received tracking
        line["quantity_received"] = rec_qty
        if rec_qty > 0:
            any_received = True
        if rec_qty + 1e-9 < ordered:
            all_received = False
    if line_items and all_received:
        return "received"
    if any_received:
        return "partially_received"
    return _status_without_receipts(current)


def _status_without_receipts(state: dict) -> str:
    """The status a document holds once nothing is received on it: still a draft when its
    goods came in before it was issued, otherwise what its payments make it. An unpaid bill
    the receipt found awaiting payment is awaiting payment again."""
    before = state.get("pre_receipt_status")
    if state.get("doc_type") == "purchase_order":
        # An order owes nothing: it goes back to where the receipt found it.
        return before or "draft"
    if before == "draft" and not state.get("finalized"):
        return "draft"
    status = payment_status(state, *payment_balances(state, to_decimal(state.get("amount_paid", 0))))
    return "awaiting_payment" if status == "final" and before == "awaiting_payment" else status


def apply_documents_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)
    if isinstance(data.get("items_at_sale"), dict):
        # Written once, by the event that first issues an invoice (events.engine).
        current["items_at_sale"] = data["items_at_sale"]

    if event_type == "doc.created":
        current.update({"entity_type": "doc", **data})
        current.setdefault("status", "draft")
        current.setdefault("linked", [])
        current.setdefault("amount_paid", 0.0)
        current.setdefault("amount_outstanding", to_stored_float(amount_due(current)))
        current.setdefault("files", [])
        if current["status"] in UNISSUED_STATUSES and (current.get("amount_paid") or current.get("payments")):
            # An older import could store a draft or void document as paid; no payment was
            # ever recorded on it, so it holds none.
            current["amount_paid"] = 0.0
            current.pop("payments", None)
            _, outstanding = payment_balances(current, 0)
            current["amount_outstanding"] = 0.0 if current["status"] == "void" else to_stored_float(outstanding)
    elif event_type == "doc.pushed":
        # Outbound write-back: record the id the platform returned so this doc is never
        # pushed (created) there again. Field matches list_unsynced_invoices' skip check.
        platform = data.get("platform")
        ext_id = data.get("external_id")
        if platform and ext_id:
            current[f"{platform}_{data.get('entity', 'invoice')}_id"] = str(ext_id)
    elif event_type == "doc.updated":
        _is_template = current.get("doc_type") in {"subscription_invoice", "subscription_po"}
        _PATCH_PROTECTED = {"entity_type", "company_id"} if _is_template else {"status", "entity_type", "company_id"}
        # What an issued credit note settles (``credited``) sets the status with it. Edits
        # and import-upserts can write neither field, so only that settlement carries both.
        if "credited" in data["fields_changed"]:
            _PATCH_PROTECTED = _PATCH_PROTECTED - {"status"}
        _is_finalized = current.get("status", "draft") != "draft"
        for field, change in data["fields_changed"].items():
            if field in _PATCH_PROTECTED:
                continue
            # conversion_rate is immutable after finalization, except that an older credit
            # note issued at another rate than its invoice's takes the invoice's at upgrade.
            if field == "conversion_rate" and _is_finalized and not data.get("takes_invoice_rate"):
                continue
            if change.get("drop"):
                current.pop(field, None)
                continue
            current[field] = change.get("new")
        # If total changed (e.g. line items added/removed on a draft), recalculate outstanding
        # based on how much has already been paid or credited - never let outstanding go negative.
        if "total" in data.get("fields_changed", {}) or "line_items" in data.get("fields_changed", {}):
            _, outstanding = payment_balances(current, current.get("amount_paid", 0))
            current["amount_outstanding"] = to_stored_float(outstanding)
        elif "credited" in data["fields_changed"] and current.get("doc_type") not in CREDITED_DOC_TYPES:
            # An older release settled a credit note on a bill: the bill still owes what its
            # payments and returns leave, and stands as they make it.
            paid, outstanding = payment_balances(current, current.get("amount_paid", 0))
            current["amount_outstanding"] = to_stored_float(outstanding)
            if current.get("status") in ("final", "partial", "paid"):
                current["status"] = payment_status(current, paid, outstanding)
    elif event_type == "doc.renumbered":
        # Narrow alias of doc.updated: only ref_id / doc_number may be changed.
        for field, change in data["fields_changed"].items():
            current[field] = change.get("new")
    elif event_type == "doc.linked":
        current.setdefault("linked", [])
        current["linked"].append({"entity_id": data["entity_id"], "entity_type": data["entity_type"]})
    elif event_type == "doc.sent":
        # A resend records delivery without moving an order back out of receiving.
        if current.get("doc_type") != "purchase_order" or current.get("status") in ("draft", "sent", "final"):
            current["status"] = "sent"
        # A send with a recipient emails the document, whichever caller sent it.
        if via := data.get("sent_via") or ("email" if data.get("sent_to") else None):
            current["sent_via"] = via
        if data.get("sent_to"):
            current["sent_to"] = data["sent_to"]
    elif event_type == "doc.finalized":
        # Bills with only non-stock items skip receiving and go straight to awaiting_payment.
        current["status"] = "awaiting_payment" if data.get("skip_receiving") else "final"
        # Durable "has been issued" marker: the status is later overwritten by
        # doc.sent, so the Issue button relies on this flag, not the status.
        current["finalized"] = True
        current.pop("statutory_issue", None)  # what an accepted governed issue waited to post
        # Finalizing again posts the withholding in today's shape, so an upgraded bill no
        # longer needs its withholding correction and the one it had is reversed with the
        # entries the revert to draft reversed.
        current.pop("legacy_wht_entry", None)
        current.pop("withholding_correction", None)
        # Invoice finalize assigns real ref_id (INV-...) and preserves proforma ref
        if data.get("ref_id"):
            current["ref_id"] = data["ref_id"]
            current["doc_number"] = data["ref_id"]
        if data.get("source_proforma_ref"):
            current["source_proforma_ref"] = data["source_proforma_ref"]
        if data.get("issue_date"):  # a governed document stored without a date: its tax point
            current["issue_date"] = data["issue_date"]
        _copy_issue_snapshot(current, data)
    elif event_type == "doc.converted_to_bill":
        current["status"] = "awaiting_payment"
        current["finalized"] = True  # a converted bill is issued
        _copy_issue_snapshot(current, data)
        if data.get("ref_id"):
            current["ref_id"] = data["ref_id"]
            current["doc_number"] = data["ref_id"]
        if data.get("source_po_ref"):
            current["source_po_ref"] = data["source_po_ref"]
        if data.get("doc_type"):
            current["doc_type"] = data["doc_type"]
    elif event_type == "doc.statutory":
        # The tax authority's answer to a governed issue: the legal facts it leaves (none
        # after a rejection), the number a rejection voids, and the authority's message.
        if data.get("legal_facts"):
            current["legal_facts"] = data["legal_facts"]
        else:
            current.pop("legal_facts", None)
            current.pop("statutory_issue", None)
        if data.get("issue"):
            current["statutory_issue"] = data["issue"]
        if data.get("void_number"):
            current["void_numbers"] = [*(current.get("void_numbers") or []), data["void_number"]]
        if data.get("message"):
            current["statutory_message"] = data["message"]
        else:
            current.pop("statutory_message", None)
    elif event_type == "doc.fund_changed":
        # Change fund writes the document's new choices with doc.updated; this event records
        # the change itself (reason, before and after) on the ledger.
        pass
    elif event_type == "doc.voided":
        # A void of a document already void (older releases accepted one) changes nothing:
        # the status to restore stays the one it had before the first void.
        if current.get("status") != "void":
            current["status"] = "void"
            current["amount_outstanding"] = 0.0  # a void document owes nothing
            if data.get("reason"):
                current["void_reason"] = data["reason"]
            if data.get("pre_void_status"):
                current["pre_void_status"] = data["pre_void_status"]
            if data.get("pre_void_fulfillment"):
                current["pre_void_fulfillment"] = data["pre_void_fulfillment"]
            if data.get("reversed_on"):
                current["reversed_on"] = data["reversed_on"]
            # A voided document has no refused void or cancellation left to resolve.
            if facts := current.get("legal_facts"):
                current["legal_facts"] = {k: v for k, v in facts.items() if k not in ("void_refused", "cancel_refused")}
    elif event_type == "doc.reverted_to_draft":
        current["status"] = "draft"
        current["finalized"] = False  # back to an editable, un-issued draft
        # PO->bill revert: restore doc_type and original ref_id
        if data.get("doc_type"):
            current["doc_type"] = data["doc_type"]
        if data.get("ref_id"):
            current["ref_id"] = data["ref_id"]
            current["doc_number"] = data["ref_id"]
        # Track how many times this doc has been reverted so re-finalization
        # uses a distinct JE id and idempotency key each cycle.
        current["revert_count"] = int(current.get("revert_count", 0)) + 1
        # Inbound docs: clear receive and fulfillment state on revert so the bill can be received again.
        if current.get("doc_type") in ("bill", "consignment_in"):
            current.pop("fulfilled_items", None)
            current.pop("fulfillment_status", None)
            current.pop("received_items", None)
            current.pop("received_item_ids", None)
            # Goods that went back went with the receipts: the revert reverses their returns too.
            current.pop("returned_items", None)
            current.pop("supplier_credit", None)
            if current.pop("returned_credit", None):
                _, outstanding = payment_balances(current, current.get("amount_paid", 0))
                current["amount_outstanding"] = to_stored_float(outstanding)
            # Clear entity_id from line items so they appear as "Not Received" again.
            for li in current.get("line_items", []):
                li.pop("entity_id", None)
                li.pop("quantity_received", None)
        elif current.get("received_items"):
            # A bill going back to its purchase order keeps the order's receipts: the order
            # reads as received, or as partly returned once goods went back from it.
            current["status"] = "partial_returned" if current.get("returned_items") else _receipt_status(current)
        # Fulfillment state is independent of doc status - do not clear it here.
        # Revert lines (revert-lines) reverts fulfillment explicitly.
    elif event_type == "doc.unvoided":
        current["status"] = data.get("restored_status", "final")
        _, outstanding = payment_balances(current, current.get("amount_paid", 0))
        current["amount_outstanding"] = to_stored_float(outstanding)
        current.pop("void_reason", None)
        current.pop("pre_void_status", None)
        current.pop("reversed_on", None)
    elif event_type == "doc.closed":
        # Terminal-but-reversible close for a resolved memo. fulfillment_status is
        # orthogonal and left untouched, keeping the fulfilled_items audit trail.
        current["status"] = "closed"
        current["pre_close_status"] = data.get("pre_close_status")
        if data.get("reason"):
            current["close_reason"] = data["reason"]
    elif event_type == "doc.reopened":
        # Reopens a closed memo, or a converted memo whose invoice went void or was deleted.
        current["status"] = data.get("restored_status") or "final"
        for key in ("pre_close_status", "close_reason", "converted_to", "converted_to_type", "pre_convert_status"):
            current.pop(key, None)
    elif event_type == "doc.payment.received":
        paid, outstanding = payment_balances(
            current, to_decimal(current.get("amount_paid", 0)) + to_decimal(data["amount"]))
        current["amount_paid"] = to_stored_float(paid)
        # A draft or void document never reads as paid: the payment stays on record (so it
        # can be voided) and the document keeps its own status. A void one owes nothing.
        if current.get("status", "draft") not in UNISSUED_STATUSES:
            current["amount_outstanding"] = to_stored_float(outstanding)
            current["status"] = payment_status(current, paid, outstanding)
        elif current.get("status") == "draft":
            current["amount_outstanding"] = to_stored_float(outstanding)
        # Build payments list
        current.setdefault("payments", [])
        current["payments"].append({
            # The recorder allocates the index and skips any value a journal
            # entry was ever minted with (docs compacted by pre-tombstone
            # deletions can have minted indices beyond the list length), so a
            # payment's index field, not its list position, is its identity.
            "index": data.get("index", len(current["payments"])),
            "amount": to_float(data["amount"]),
            "currency": data.get("currency"),
            "method": data.get("method"),
            "reference": data.get("reference"),
            "payment_date": data.get("payment_date"),
            "bank_account": data.get("bank_account"),
            "conversion_rate": data.get("conversion_rate"),
            "source_doc_id": data.get("source_doc_id"),
            "target_doc_id": data.get("target_doc_id"),
            "paired_index": data.get("paired_index"),
            # Online charge that exceeded the fresh outstanding (a manual
            # payment raced the checkout): the applied amount is clamped and
            # the real charge stays on record to refund or credit.
            "charged_amount": data.get("charged_amount"),
            "books": data.get("books"),
            "withheld": data.get("withheld"),
            "status": "active",
        })
        if data.get("allocation"):
            # The part of a split or kept online payment it records (payments.allocation_of).
            current["payments"][-1]["allocation"] = data["allocation"]
    elif event_type == "doc.payment.voided":
        idx = data["payment_index"]
        payments = current.get("payments", [])
        # Payments are identified by their index FIELD (list position can lag
        # behind on docs compacted by pre-tombstone deletions).
        target = next((p for p in payments if p.get("index") == idx), None)
        if target is not None:
            # The void takes off what is left of this payment once its own refunds
            # gave part back. Everything else in amount_paid stays: other payments
            # less their refunds (refunds recorded before they named a payment
            # included), and what an imported document says was paid before the
            # import, which no payment on the list records.
            target["status"] = "voided"
            target["void_reason"] = data.get("void_reason")
            target["refund_date"] = data.get("refund_date")
            paid, outstanding = payment_balances(
                current, to_decimal(current.get("amount_paid", 0)) - _left_of(target))
            current["amount_paid"] = to_stored_float(paid)
            current["amount_outstanding"] = to_stored_float(outstanding)
            current["status"] = payment_status(current, paid, outstanding)
    elif event_type == "doc.payment.deleted":
        idx = data["payment_index"]
        payments = current.get("payments", [])
        removed = None
        if data.get("tombstone"):
            # Tombstone in place, never compact: payment indices are identity.
            # Journal-entry ids and idempotency keys embed the index, so a
            # removed slot must stay occupied or a later payment would reuse
            # the index and its journal entry would dedupe into the old one,
            # silently posting nothing. Lookup is by index FIELD, since list
            # position can lag on docs compacted by pre-tombstone deletions.
            target = next((p for p in payments if p.get("index") == idx), None)
            changed = target is not None and target.get("status") == "active"
            if changed:
                target["status"] = "deleted"
                removed = target
        else:
            # Deletion events written before the tombstone flag compacted the
            # list positionally; replaying them must keep doing exactly that,
            # because every later event in those streams references the
            # compacted positions.
            changed = 0 <= idx < len(payments)
            if changed:
                removed = payments[idx] if payments[idx].get("status") == "active" else None
                del payments[idx]
                for i, p in enumerate(payments):
                    p["index"] = i
        if changed:
            # As a void: what is left of the payment comes off amount_paid, and
            # everything else in it stays.
            paid, outstanding = payment_balances(
                current, to_decimal(current.get("amount_paid", 0)) - (_left_of(removed) if removed else Decimal(0)))
            current["amount_paid"] = to_stored_float(paid)
            current["amount_outstanding"] = to_stored_float(outstanding)
            current["status"] = payment_status(current, paid, outstanding)
    elif event_type == "doc.payment.refunded":
        refunded = to_decimal(data["amount"])
        idx = data.get("payment_index")
        target = next((p for p in current.get("payments", []) if p.get("index") == idx), None) \
            if idx is not None else None
        if target is not None:
            target["refunded"] = to_stored_float(to_decimal(target.get("refunded", 0)) + refunded)
            target["refund_count"] = int(target.get("refund_count", 0)) + 1
        paid, outstanding = payment_balances(
            current, to_decimal(current.get("amount_paid", 0)) - refunded)
        current["amount_paid"] = to_stored_float(paid)
        current["amount_outstanding"] = to_stored_float(outstanding)
        current["status"] = payment_status(current, paid, outstanding)
    elif event_type == "doc.payment.refund_reversed":
        restored = to_decimal(data["amount"])
        target = next((p for p in current.get("payments", []) if p.get("index") == data["payment_index"]), None)
        if target is not None:
            target["refunded"] = to_stored_float(max(Decimal(0), to_decimal(target.get("refunded", 0)) - restored))
        paid, outstanding = payment_balances(
            current, to_decimal(current.get("amount_paid", 0)) + restored)
        current["amount_paid"] = to_stored_float(paid)
        current["amount_outstanding"] = to_stored_float(outstanding)
        current["status"] = payment_status(current, paid, outstanding)
    elif event_type == "doc.collection":
        current["collection"] = dict(data)
    elif event_type == "doc.payment.stripe_released":
        target = next((p for p in current.get("payments", []) if p.get("index") == data["payment_index"]), None)
        if target is not None:
            target["stripe_released_at"] = data["released_at"]
    elif event_type == "doc.payment.disputed":
        target = next((p for p in current.get("payments", []) if p.get("index") == data["payment_index"]), None)
        if target is not None:
            disputes = target.setdefault("disputes", {})
            dispute = disputes.setdefault(data["dispute_id"], {"steps": []})
            # A dispute stays decided: a step reported after its close changes neither.
            decided = dispute.get("state") == "closed"
            dispute.update(state="closed" if decided else data["state"],
                           outcome=dispute.get("outcome") if decided else data.get("outcome"),
                           amount_minor=data["amount_minor"], currency=data["currency"],
                           steps=[*dispute["steps"], data["state"]])
            dispute["posted"] = [*dispute.get("posted", []), *data.get("posted", [])]
            if "funds_withdrawn" in data.get("posted", []):
                dispute["withdrawn_minor"] = data["amount_minor"]
    elif event_type == "doc.payment.dispute_moved":
        target = next((p for p in current.get("payments", []) if p.get("index") == data["payment_index"]), None)
        if target is not None:
            if data.get("dispute") is None:
                target.get("disputes", {}).pop(data["dispute_id"], None)
            else:
                target.setdefault("disputes", {})[data["dispute_id"]] = dict(data["dispute"])
    elif event_type == "doc.converted":
        current["status"] = "converted"
        current["converted_to"] = data["target_doc_id"]
        current["converted_to_type"] = data.get("target_doc_type")
        if data.get("pre_convert_status"):
            current["pre_convert_status"] = data["pre_convert_status"]
    elif event_type == "doc.lines_invoiced":
        take = data["take"]
        current["invoiced_on"] = [*(current.get("invoiced_on") or []), {
            **take, "released": False, "lines": [{**ln, "returned": False} for ln in take["lines"]]}]
    elif event_type == "doc.lines_returned":
        returned = {(ln["invoice_line_id"], ln["draw_id"]) for ln in data.get("lines") or []}
        released = set(data.get("release") or [])
        current["invoiced_on"] = [{
            **take, "released": take.get("released") or take["draw_id"] in released,
            "lines": [{**ln, "returned": ln.get("returned") or (ln["invoice_line_id"], take["draw_id"]) in returned}
                      for ln in take["lines"]]} for take in current.get("invoiced_on") or []]
    elif event_type == "doc.received":
        current.setdefault("pre_receipt_status", current.get("status"))
        received = data.get("received_items", [])
        current.setdefault("received_items", [])
        current["received_items"].extend(received)
        current.setdefault("received_item_ids", [])
        current["received_item_ids"].extend(data.get("created_item_ids", []))

        # Write entity_id back onto each line item so per-line fulfillment UI can key off it.
        # For inbound docs (bill, consignment_in), item_id in the payload is the catalog template -
        # the actual new parcel id is always in created_item_ids. Always consume from created_item_ids.
        # For outbound docs (purchase_order), item_id IS the entity that was adjusted.
        line_items = current.get("line_items", [])
        created_ids = list(data.get("created_item_ids", []))
        created_id_iter = iter(created_ids)
        _is_inbound_doc = current.get("doc_type") in ("bill", "consignment_in")
        for recv in received:
            if _is_inbound_doc:
                # Always consume from created_item_ids for inbound docs
                assigned_id = next(created_id_iter, None) if (recv.get("receive_as", "stock") or "stock") == "stock" else None
            else:
                assigned_id = recv.get("item_id")
                if not assigned_id:
                    if (recv.get("receive_as", "stock") or "stock") == "stock":
                        assigned_id = next(created_id_iter, None)
            if not assigned_id:
                continue
            idx = received_line_index(line_items, recv)
            if idx is not None:
                line_items[idx].setdefault("entity_id", assigned_id)
        current["status"] = _receipt_status(current)
    elif event_type == "doc.items_returned":
        returned = data.get("items", [])
        current.setdefault("returned_items", [])
        current["returned_items"].extend(returned)
        if data.get("payable_credit"):
            current["returned_credit"] = to_stored_float(
                to_decimal(current.get("returned_credit", 0) or 0) + to_decimal(data["payable_credit"]))
            if data.get("supplier_credit"):
                current["supplier_credit"] = to_stored_float(
                    to_decimal(current.get("supplier_credit", 0) or 0) + to_decimal(data["supplier_credit"]))
            _, outstanding = payment_balances(current, current.get("amount_paid", 0))
            current["amount_outstanding"] = to_stored_float(outstanding)

        if "all_returned" in data:
            current["status"] = "returned" if data["all_returned"] else "partial_returned"
        else:
            # Returns recorded before the event said so: compare the raw quantities.
            received_items = current.get("received_items", [])
            total_received = sum(float(x.get("quantity_received", 0) or 0) for x in received_items)
            total_returned = sum(float(x.get("quantity_returned", 0) or 0) for x in current["returned_items"])
            if total_received > 0 and total_returned + 1e-9 >= total_received:
                current["status"] = "returned"
            elif total_returned > 0:
                current["status"] = "partial_returned"
    elif event_type == "doc.supplier_return_undone":
        # The supplier credit note one return raised was voided: that return is taken back
        # whole, so its goods count as received again and what it took off the bill is owed.
        key = data.get("return_key")
        current["returned_items"] = [x for x in current.get("returned_items") or [] if x.get("return_key") != key]
        for field, amount in (("returned_credit", data.get("payable_credit")),
                              ("supplier_credit", data.get("supplier_credit"))):
            if amount:
                current[field] = to_stored_float(money_net(current.get(field, 0), amount))
        paid, outstanding = payment_balances(current, current.get("amount_paid", 0))
        current["amount_outstanding"] = to_stored_float(outstanding)
        if current["returned_items"]:
            current["status"] = "partial_returned"
        elif paid > 0:
            current["status"] = payment_status(current, paid, outstanding)
        else:
            current["status"] = _receipt_status(current)
    elif event_type == "doc.return_received":
        # Customer return on a credit note: track what came back (status unchanged - CN stays final/paid)
        items = data.get("items", [])
        current.setdefault("return_received_items", [])
        current["return_received_items"].extend(items)
    elif event_type == "doc.return_undone":
        # Undo a receive-return: clear the received items list
        current["return_received_items"] = []
    elif event_type == "doc.receive_undone":
        # Undo refuses once goods went back, but earlier releases undid receipts with returns
        # on them, and those returns went with the receipt.
        created = set(current.get("received_item_ids") or [])
        current["received_items"] = []
        current["received_item_ids"] = []
        current["returned_items"] = []
        current["status"] = _status_without_receipts(current)
        current.pop("pre_receipt_status", None)
        # Each line forgets the parcel the receipt created and what it received; an item the
        # line named before the receipt stays.
        for li in current.get("line_items", []):
            if li.get("entity_id") in created:
                li.pop("entity_id")
            if "quantity_received" in li:
                li["quantity_received"] = 0
    elif event_type == "doc.shared_import":
        # Inbound doc received via p2p share / bundle upload.
        # Carries the allowlisted shared-document fields; status forced to "received".
        current.update({"entity_type": "doc", **data})
        current["status"] = "received"
        current.setdefault("linked", [])
        current.setdefault("amount_paid", 0.0)
        current.setdefault("amount_outstanding", to_stored_float(amount_due(current)))
    elif event_type in ("doc.file_attached", "list.file_attached"):
        current.setdefault("files", [])
        current["files"].append({
            "id": data["file_id"],
            "filename": data["filename"],
            "mime": data.get("mime"),
            "size": data.get("size"),
            "url": data.get("url", ""),
            "description": data.get("description") or "",
            "document_tag": data.get("document_tag") or "",
            "uploaded_at": data.get("uploaded_at") or "",
        })
    elif event_type in ("doc.file_tagged", "list.file_tagged"):
        for f in current.get("files", []):
            if f.get("id") == data.get("file_id"):
                f["document_tag"] = data.get("document_tag", "")
                break
    elif event_type in ("doc.file_description_updated", "list.file_description_updated"):
        for f in current.get("files", []):
            if f.get("id") == data.get("file_id"):
                f["description"] = data.get("description", "")
                break
    elif event_type in ("doc.file_deleted", "list.file_deleted"):
        current["files"] = [f for f in current.get("files", []) if f.get("id") != data["file_id"]]
    elif event_type == "doc.note_added":
        # First-class doc_note entity (same pattern as contact_note)
        current.update({
            "entity_type": "doc_note",
            "note_id": data.get("note_id"),
            "doc_id": data.get("doc_id"),
            "note": data.get("note"),
            "author_id": data.get("author_id"),
            "author_name": data.get("author_name"),
            "created_at": data.get("created_at"),
            "updated_at": None,
        })
    elif event_type == "doc.note_updated":
        current["note"] = data.get("note")
        current["updated_at"] = data.get("updated_at")
    elif event_type == "doc.note_removed":
        current["deleted"] = True
    elif event_type == "list.note_added":
        current.update({
            "entity_type": "list_note",
            "note_id": data.get("note_id"),
            "list_id": data.get("list_id"),
            "note": data.get("note"),
            "author_id": data.get("author_id"),
            "author_name": data.get("author_name"),
            "created_at": data.get("created_at"),
            "updated_at": None,
        })
    elif event_type == "list.note_updated":
        current["note"] = data.get("note")
        current["updated_at"] = data.get("updated_at")
    elif event_type == "list.note_removed":
        current["deleted"] = True
    elif event_type == "doc.fulfilled":
        current["fulfillment_status"] = "fulfilled"
        current["fulfilled_items"] = data["fulfilled_items"]
        current["fulfilled_at"] = data.get("fulfilled_at") or ""
        current["fulfilled_by"] = data["fulfilled_by"]
    elif event_type == "doc.partially_fulfilled":
        current["fulfillment_status"] = "partial"
        current["fulfilled_items"] = data["fulfilled_items"]
        current["fulfilled_at"] = data.get("fulfilled_at") or ""
        current["fulfilled_by"] = data["fulfilled_by"]
    elif event_type == "doc.partially_reverted":
        current["fulfillment_status"] = "partial"
        if current.get("doc_type") == "invoice":
            current["fulfill_cycle"] = int(current.get("fulfill_cycle", 0)) + 1
    elif event_type == "doc.fulfillment_reversed":
        current["fulfill_cycle"] = int(current.get("fulfill_cycle", 0)) + 1
        current.pop("fulfillment_status", None)
        current.pop("fulfilled_items", None)
        current.pop("fulfilled_at", None)
        current.pop("fulfilled_by", None)

    # --- List events (entity_type="list") ---
    elif event_type in ("list.created", "list.updated"):
        current = _apply_list_totals(_list_fields(current, event_type, data), data)
        if event_type == "list.updated":
            current.pop(RESTORE_POINT, None)
            changed = data.get("fields_changed") or {}
            if "moved_to_location_id" in changed and current.get("list_type") == "transfer":
                # An earlier version's Move recorded only where the goods went, on a list left
                # finalized. That transfer is received; Receive must not move its goods again.
                current.update(status="closed", result="received", to_location_id=current["moved_to_location_id"])
            elif "list_type" in changed and current.get("result") == "received":
                # That version could then give the list another type, which nothing received.
                current["status"] = "finalized"
                _drop_receipt(current)
    elif event_type == "list.totals_recalculated":
        # The current rule's totals for a list an earlier version totalled; what it held before
        # stays with it until the user restores it or edits the list.
        current[RESTORE_POINT] = data["previous"]
        current["line_items"] = data["line_items"]
        current.update(data["totals"])
    elif event_type == "list.totals_restored":
        current.pop(RESTORE_POINT, None)
        current["line_items"] = data["line_items"]
        current.update(data["totals"])
    elif event_type == "list.finalized":
        # draft -> finalized. Carries status + finalize milestone (sent_at / issued_at) and, for
        # audits, the frozen on-hand snapshot (line_items with l["on_hand"]).
        current.update(data)
        current["status"] = "finalized"
        current.pop("issue_again", None)
    elif event_type == "list.reverted":
        # finalized -> draft (go back, before any terminal action). Drop finalize milestones so the
        # badge/UX reflect a clean draft again.
        current["status"] = "draft"
        for k in ("finalized_at", "sent_at", "issued_at", "accepted_at"):
            current.pop(k, None)
        if current.get("result") == "received":
            _drop_receipt(current)
        if data.get("issue_again"):
            current["issue_again"] = True
    elif event_type == "list.closed":
        # finalized -> closed. The terminal outcome lives in `result`; terminal-specific fields
        # (converted_to / line_items+adjust_count for audit) ride along in data.
        current.update(data)
        current["status"] = "closed"
    elif event_type == "list.reopened":
        # closed -> finalized (undo a terminal action, e.g. undo-adjust). Clear the outcome.
        current.update(data)
        current["status"] = "finalized"
        current.pop("result", None)
    elif event_type == "list.voided":
        current["status"] = "void"
        if data.get("reason"):
            current["void_reason"] = data["reason"]

    elif event_type == "doc.patched":
        # CSV upsert: merge data fields into existing state
        current.update(data)
    elif event_type == "list.patched":
        # CSV upsert: merge data fields into existing state, legacy counterparty fields as contact fields
        current.update({LEGACY_CONTACT_FIELDS.get(k, k): v for k, v in data.items()})

    else:
        raise ValueError(f"Unsupported event: {event_type}")

    return current


# Backward compat alias — kept so conftest.py and any direct imports still work.
def apply_list_event(state: dict, event_type: str, data: dict) -> dict:  # noqa: D401
    return apply_documents_event(state, event_type, data)
