# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""What a document still owes and when it is overdue: one definition for the document list and
its cards, the dashboard, the aging reports, bulk payment and the overdue reminder.

A document with no recorded balance owes its total, as the payment projection starts it; a
recorded 0 stays 0. Imported documents carry their displayed values under older keys
(``DOC_FIELD_FALLBACKS``), which count the same as the current ones."""

from __future__ import annotations

from decimal import Decimal

from celerp.services.money import money_net, round_money, to_decimal
from celerp.tax_regimes import NOTE_TYPES

# Older keys a document may carry a displayed value under (imported documents store their
# number, dates and amounts this way). A field that is missing or empty is read from its first
# non-empty older key. A stored 0 is a value, not a gap.
# The payment methods that record a credit note applied to a document rather than money:
# the receiving side names its source (an invoice's "credit_note", a bill's
# "supplier_credit") and the note's own side is "applied". A pair moves no cash, so it is
# never refunded or deleted, only voided as a pair.
CREDIT_APPLICATION_METHODS: frozenset[str] = frozenset({"credit_note", "applied", "supplier_credit"})


DOC_FIELD_FALLBACKS: dict[str, tuple[str, ...]] = {
    "doc_number": ("ref", "ref_id"),
    "issue_date": ("created_at",),
    "due_date": ("payment_due_date",),
    "total": ("total_amount",),
    "amount_outstanding": ("outstanding_balance",),
}

# Document type spellings older imports carry, by the type they are.
_DOC_TYPE_ALIASES: dict[str, str] = {"Invoice": "invoice", "PO": "purchase_order"}


def canonical_doc_type(doc_type: str) -> str:
    """``doc_type`` under its current name, so an imported document counts as the type it is."""
    return _DOC_TYPE_ALIASES.get(doc_type, doc_type)


# Memo statuses in which goods are still out with the customer.
MEMO_LIVE_STATUSES: frozenset[str] = frozenset({"sent", "final", "partial", "received", "partially_received", "partial_returned"})

# Memo statuses goods out on it can be invoiced from: every live status and paid in full, since
# a memo paid in full may still hold goods. Kept apart from MEMO_LIVE_STATUSES, which also
# decides what is shippable and overdue, neither of which a paid memo is.
MEMO_DRAW_STATUSES: frozenset[str] = MEMO_LIVE_STATUSES | {"paid"}

# Statuses in which an issued sales document (invoice, proforma, memo) still awaits payment.
_RECEIVABLE_AWAITING: frozenset[str] = frozenset({"final", "sent", "awaiting_payment", "partial"})

# Per-doc-type statuses in which an issued document still awaits payment.
AWAITING_PAYMENT_STATUSES: dict[str, frozenset[str]] = {
    "invoice": _RECEIVABLE_AWAITING,
    "proforma": _RECEIVABLE_AWAITING,
    "memo": _RECEIVABLE_AWAITING,
    "bill": frozenset({"final", "awaiting_payment", "partial", "received", "partially_received",
                       "partial_returned", "returned"}),
    "purchase_order": frozenset({"sent", "final", "awaiting_payment", "partial", "received", "partially_received",
                                 "partial_returned", "returned"}),
}

# Per-doc-type statuses in which an issued credit note (to a customer) or supplier credit note
# (from a supplier) still has a balance to apply or refund: an open credit.
OPEN_CREDIT_STATUSES: dict[str, frozenset[str]] = {
    "credit_note": _RECEIVABLE_AWAITING,
    "debit_note": _RECEIVABLE_AWAITING,
}

# Per-doc-type statuses in which a past due date means the document is overdue: an invoice
# or bill still awaiting payment, a memo with goods still out, a consignment still holding
# goods. Draft, void, paid, closed, converted and fully returned documents never are.
OVERDUE_STATUSES: dict[str, frozenset[str]] = {
    "invoice": AWAITING_PAYMENT_STATUSES["invoice"],
    "bill": AWAITING_PAYMENT_STATUSES["bill"],
    "memo": MEMO_LIVE_STATUSES,
    "consignment_in": frozenset({"final", "received", "partially_received", "partial_returned"}),
}

# Doc types whose overdue state also needs an unpaid balance.
_BALANCE_DOC_TYPES: frozenset[str] = frozenset({"invoice", "bill"})


def doc_value(state: dict, field: str):
    """The value a document shows for ``field``: the field itself, else its first non-empty older
    key (``DOC_FIELD_FALLBACKS``)."""
    value = state.get(field)
    if value in (None, ""):
        value = next((state[k] for k in DOC_FIELD_FALLBACKS.get(field, ()) if state.get(k) not in (None, "")), value)
    return value


def doc_tax(state: dict):
    """The tax amount a document shows. A list stores it as ``tax_amount`` and its header tax
    rate (a percentage) as ``tax``; every other document stores the amount as ``tax``. A stored
    0 is a value, and a list with no stored amount shows 0 rather than its rate."""
    if "tax_amount" in state and state["tax_amount"] is not None:
        return state["tax_amount"]
    if "list" in (state.get("doc_type"), state.get("entity_type")):
        return 0
    return state.get("tax") or 0


def settled_on(state: dict) -> str | None:
    """The day (ISO date) of a document's last active payment: the latest ``payment_date`` among
    its payments that were not voided or deleted. None when it has none."""
    days = [str(p["payment_date"])[:10] for p in state.get("payments") or []
            if p.get("status", "active") == "active" and p.get("payment_date")]
    return max(days, default=None)


def amount_due(state: dict) -> Decimal:
    """What a document is owed in full: its total less the tax withheld on the document
    (``withheld``, none when absent). The one owed figure every balance starts from. Raises as
    to_decimal does on a value that is not a number."""
    return money_net(doc_value(state, "total") or 0, state.get("withheld") or 0)


# Only a credit note and the invoice it credits settle each other (``credited``). A bill is
# settled by its payments and supplier returns alone, so a ``credited`` an older release
# wrote on one takes nothing off what it owes.
CREDITED_DOC_TYPES = frozenset({"invoice", "credit_note"})


def sent_unissued(state: dict) -> bool:
    """A document sent before it was issued. Emailing an issued one also leaves it at "sent", so
    the durable ``finalized`` flag decides; an invoice issued before that flag existed is known by
    its real number, which a pro forma (PF) does not have yet."""
    if state.get("status") != "sent" or state.get("finalized"):
        return False
    number = str(state.get("ref_id") or state.get("doc_number") or "") if state.get("doc_type") == "invoice" else ""
    return not number or number.upper().startswith("PF")


def credited_amount(state: dict) -> Decimal:
    """What an issued credit note settled between itself and the invoice it credits."""
    return to_decimal(state.get("credited", 0) or 0) if state.get("doc_type") in CREDITED_DOC_TYPES else Decimal(0)


def payment_status(state: dict, paid: Decimal, outstanding: Decimal) -> str:
    """Paid once nothing is owed; partial while a payment or an issued credit note
    (``credited``) has settled part of it; otherwise final."""
    if outstanding == 0:
        return "paid"
    return "partial" if paid > 0 or credited_amount(state) > 0 else "final"


_CREDIT_MEMO_STATUSES = {"final": "open", "partial": "partly_applied"}


def credit_memo_status(doc: dict) -> str:
    """The status a credit memo or vendor credit memo reads as: how much of its credit was used,
    not what was paid. A settled one is refunded when all its credit went back as money, applied
    when any of it settled a document. Emailing an issued one says nothing about its credit, so
    it reads as its balance stands."""
    status = doc.get("status") or ""
    if doc.get("doc_type") not in NOTE_TYPES:
        return status
    if status == "sent" and not sent_unissued(doc) and (balance := outstanding_balance(doc)) is not None:
        status = payment_status(doc, to_decimal(doc.get("amount_paid") or 0), balance)
    if status != "paid":
        return _CREDIT_MEMO_STATUSES.get(status, status)
    applied = credited_amount(doc) > 0 or any(
        p.get("method") == "applied" and p.get("status", "active") == "active" for p in doc.get("payments") or [])
    return "applied" if applied else "refunded"


def payment_balances(state: dict, paid) -> tuple[Decimal, Decimal]:
    """Return document-currency paid and outstanding balances. Goods sent back to the supplier
    owe nothing: what their return took off accounts payable (``returned_credit``) comes off
    what the document is owed (amount_due) the same as a payment, once. The part of it the bill
    had already paid moved to a supplier credit note (``supplier_credit``), so it stays settled
    here and is owed on the note instead. What an issued credit note settled between itself and the invoice it
    credits (``credited``, CREDITED_DOC_TYPES) is owed by neither."""
    paid_d, owed_less_settled = unsettled(state, paid)
    return paid_d, round_money(max(Decimal(0), owed_less_settled), str(state.get("currency") or "USD"))


def unsettled(state: dict, paid) -> tuple[Decimal, Decimal]:
    """(paid, what the document owes less what is paid and credited on it) in document
    currency, the figure payment_balances floors at zero: below zero by what payments and
    credit notes settled beyond what is owed, as a credit note that came for a refund does
    until the refund takes its part back off the payment."""
    currency = str(state.get("currency") or "USD")
    owed = round_money(money_net(amount_due(state), state.get("returned_credit", 0) or 0)
                       + to_decimal(state.get("supplier_credit", 0) or 0), currency)
    paid_d = round_money(max(Decimal(0), to_decimal(paid)), currency)
    return paid_d, owed - paid_d - round_money(credited_amount(state), currency)


def outstanding_balance(state: dict) -> Decimal | None:
    """What a document still owes: its recorded balance, else what it is owed in full
    (amount_due) when no balance is recorded. None when the value is not a number, so it is
    never counted as 0."""
    balance = doc_value(state, "amount_outstanding")
    try:
        amount = amount_due(state) if balance in (None, "") else to_decimal(balance)
    except (ArithmeticError, TypeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def is_owed(state: dict) -> bool:
    """Whether a document's balance is above zero at its currency's precision, the rule the
    payment projection marks a document paid by."""
    balance = outstanding_balance(state)
    return balance is not None and round_money(balance, str(state.get("currency") or "USD")) > 0


def settles_on_invoice(note: dict, invoice_owes: Decimal, note_owes: Decimal, currency: str) -> Decimal:
    """What issuing credit note ``note`` settles of its invoice. A note whose source says how
    much of it went to its invoice (``settles_invoice``: a Stripe credit note's pre-payment part
    plus what it refunded) settles that much, even where a refund it made has not reached the
    invoice yet; any other settles as far as the invoice still owes."""
    settles = note.get("settles_invoice")
    return min(invoice_owes if settles is None else round_money(to_decimal(settles), currency),
               note_owes, round_money(note.get("total") or 0, currency))


def is_awaiting_payment(doc_type: str | None, status: str | None) -> bool:
    """Whether a document of ``doc_type`` in ``status`` is issued and still awaits payment."""
    return status in AWAITING_PAYMENT_STATUSES.get(doc_type, ())


def is_paid_document(state: dict) -> bool:
    """Whether a document of a type that awaits payment (``AWAITING_PAYMENT_STATUSES``) is paid in
    full. A credit note settled by applying or refunding it also reads "paid", but nobody paid it."""
    return state.get("status") == "paid" and state.get("doc_type") in AWAITING_PAYMENT_STATUSES


def is_open_credit(state: dict) -> bool:
    """Whether a document is an issued credit note or supplier credit note with a balance
    still to apply or refund (``OPEN_CREDIT_STATUSES``, ``is_owed``)."""
    return state.get("status") in OPEN_CREDIT_STATUSES.get(state.get("doc_type"), ()) and is_owed(state)


def is_overdue_document(state: dict, today: str) -> bool:
    """Whether a document is overdue on ``today`` (ISO date): due strictly before today, in a live
    status of its type (``OVERDUE_STATUSES``), and for an invoice or bill still owed
    (``is_owed``)."""
    doc_type = state.get("doc_type")
    due = doc_value(state, "due_date")
    if not due or str(due) >= today or state.get("status") not in OVERDUE_STATUSES.get(doc_type, ()):
        return False
    return doc_type not in _BALANCE_DOC_TYPES or is_owed(state)
