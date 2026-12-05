# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The EN 16931 invoice: the business terms (BT-n) an issued invoice or credit note is sent with
and a received one is read into, whichever syntax carries it. ``from_document`` builds it from an
issued document; ``parse`` reads untrusted XML with DTDs, entities and external references
refused."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element, ParseError

CUSTOMIZATION = "urn:cen.eu:en16931:2017"
INVOICE, CREDIT_NOTE = "380", "381"
# The document types sent as an e-invoice, with their invoice type code (BT-3).
TYPE_CODES = {"invoice": INVOICE, "credit_note": CREDIT_NOTE}
# A received file larger than this is refused before it is parsed.
MAX_BYTES = 5 * 1024 * 1024
ZERO = Decimal(0)
# A tax-inclusive line's net price (BT-146) is carried to this many places.
_PRICE_PLACES = Decimal("0.000001")

# A tax snapshot's category as its VAT category code (UNCL 5305, BT-151).
_CATEGORY_CODES = {"standard": "S", "reduced": "S", "zero": "Z", "exempt": "E", "out_of_scope": "O",
                   "reverse_charge": "AE", "self_assessed_import": "K"}


class Unreadable(ValueError):
    """A file that is not a readable EN 16931 invoice; the message names the term or the reason."""


@dataclass(frozen=True)
class Party:
    name: str  # BT-27 / BT-44
    tax_id: str | None = None  # BT-31 / BT-48


@dataclass(frozen=True)
class Line:
    id: str  # BT-126
    quantity: Decimal  # BT-129
    net: Decimal  # BT-131
    name: str  # BT-153
    category: str  # BT-151
    rate: Decimal  # BT-152
    price: Decimal  # BT-146
    base_quantity: Decimal = Decimal(1)  # BT-149
    allowance: Decimal | None = None  # BT-136
    charge: Decimal | None = None  # BT-141


@dataclass(frozen=True)
class AllowanceCharge:
    charge: bool  # BG-21 when True, BG-20 when False
    amount: Decimal  # BT-92 / BT-99
    category: str  # BT-95 / BT-102
    rate: Decimal  # BT-96 / BT-103


@dataclass(frozen=True)
class TaxSubtotal:
    category: str  # BT-118
    rate: Decimal  # BT-119
    taxable: Decimal  # BT-116
    tax: Decimal  # BT-117


@dataclass(frozen=True)
class Invoice:
    number: str  # BT-1
    issue_date: str  # BT-2, ISO date
    type_code: str  # BT-3
    currency: str  # BT-5
    seller: Party
    buyer: Party
    lines: tuple[Line, ...]
    tax_subtotals: tuple[TaxSubtotal, ...]  # BG-23
    line_total: Decimal  # BT-106
    tax_exclusive: Decimal  # BT-109
    tax_total: Decimal  # BT-110
    total: Decimal  # BT-112
    payable: Decimal  # BT-115
    due_date: str | None = None  # BT-9
    allowance_total: Decimal = ZERO  # BT-107
    charge_total: Decimal = ZERO  # BT-108
    prepaid: Decimal = ZERO  # BT-113
    rounding: Decimal = ZERO  # BT-114
    allowances: tuple[AllowanceCharge, ...] = ()  # BG-20 and BG-21
    customization: str = CUSTOMIZATION  # BT-24


def _vat(taxes) -> tuple[str, Decimal, Decimal]:
    """A line's VAT category, rate and charged amount from its tax snapshots: the first one that
    is not withheld; a self-assessed tax is not charged, so it has rate and amount 0."""
    from celerp.services.money import to_decimal
    from celerp.tax_regimes import charged, tax_entries

    tax = next((tx for tx in tax_entries(taxes) if tx.get("category") not in ("withholding", "perception")), None)
    if tax is None:
        return "Z", ZERO, ZERO
    category = _CATEGORY_CODES.get(tax.get("category") or "standard", "S")
    if not charged(tax):
        return category, ZERO, ZERO
    return category, to_decimal(tax.get("rate") or 0), to_decimal(tax.get("amount") or 0)


def from_document(doc: dict) -> Invoice:
    """The EN 16931 invoice of an issued invoice or credit note (``doc`` prepared by
    prepare_document_output): its lines with their VAT category, the header discount and the
    shipping as document allowances and charge, the tax per category and rate, and the stored
    totals. The amounts follow the document's own tax (document_money): the header discount is
    spread over the lines pro rata, so each VAT group takes its share as its own allowance, and a
    tax-inclusive line is exported net of the taxes its price holds (BT-131 and BT-146 are net,
    BG-20 net of the tax the discount takes off)."""
    from celerp.services.doc_balance import doc_tax, doc_value
    from celerp.services.money import allocate_pro_rata, document_line_amount, round_money, to_decimal
    from celerp.tax_regimes import charged, tax_entries
    from celerp_docs.taxes import net_of_included

    currency = doc.get("currency") or "USD"

    def money(value) -> Decimal:
        return round_money(to_decimal(value or 0), currency)

    items = [li for li in doc.get("line_items") or [] if isinstance(li, dict)]
    gross = [money(document_line_amount(li, currency) or 0) for li in items]
    discount = money(doc.get("discount_amount"))
    shares = allocate_pro_rata(discount, gross, currency) if discount > 0 and any(gross) else [ZERO] * len(items)
    lines, groups, allowed = [], {}, {}
    for n, (li, amount, share) in enumerate(zip(items, gross, shares), 1):
        category, rate, tax = _vat(li.get("taxes"))
        quantity, price = to_decimal(li.get("quantity") or 0), to_decimal(li.get("unit_price") or 0)
        net, taxable = amount, amount - share
        included = [tx for tx in tax_entries(li.get("taxes")) if tx.get("inclusive")]
        if included:
            # The price holds its charged taxes: the line's net is its gross less what they would
            # charge on it, and its taxable share is the discounted gross less what they did charge.
            net = net_of_included(amount, included, currency)
            taxable -= sum((to_decimal(tx.get("amount") or 0) for tx in included if charged(tx)), ZERO)
            price = (price * net / amount).quantize(_PRICE_PLACES) if amount else price
        allowance = money(quantity * price) - net
        lines.append(Line(str(n), quantity, net, str(li.get("description") or li.get("name") or ""), category, rate,
                          price, allowance=allowance if allowance > 0 else None))
        group = groups.setdefault((category, rate), [ZERO, ZERO])
        group[0] += taxable
        group[1] += tax
        allowed[(category, rate)] = allowed.get((category, rate), ZERO) + net - taxable
    allowances = [AllowanceCharge(False, amount, *key) for key, amount in allowed.items() if amount > 0]
    first = (lines[0].category, lines[0].rate) if lines else ("Z", ZERO)
    shipping = money(doc.get("shipping"))
    if shipping:
        category, rate, tax = _vat(doc.get("shipping_taxes"))
        key = (category, rate) if doc.get("shipping_taxes") else first
        allowances.append(AllowanceCharge(True, shipping, *key))
        group = groups.setdefault(key, [ZERO, ZERO])
        group[0] += shipping
        group[1] += tax
    discount = sum((a.amount for a in allowances if not a.charge), ZERO)
    line_total = sum((line.net for line in lines), ZERO)
    tax_exclusive = line_total - discount + shipping
    tax_total = money(doc_tax(doc))
    total = money(doc_value(doc, "total") or 0) or tax_exclusive + tax_total
    type_code = TYPE_CODES[doc["doc_type"]]
    return Invoice(
        number=str(doc.get("ref_id") or doc.get("doc_number") or ""),
        issue_date=str(doc.get("issue_date") or "")[:10], type_code=type_code, currency=currency,
        seller=Party(str(doc.get("company_name") or ""), doc.get("company_tax_id") or None),
        buyer=Party(str(doc.get("contact_company_name") or doc.get("contact_name") or ""),
                    doc.get("contact_tax_id") or None),
        lines=tuple(lines),
        tax_subtotals=tuple(TaxSubtotal(category, rate, money(taxable), money(tax))
                            for (category, rate), (taxable, tax) in groups.items()),
        line_total=line_total, tax_exclusive=tax_exclusive, tax_total=tax_total, total=total, payable=total,
        due_date=(str(doc.get("due_date"))[:10] if doc.get("due_date") else None) if type_code == INVOICE else None,
        allowance_total=discount, charge_total=shipping, allowances=tuple(allowances))


def parse(data: bytes) -> Element:
    """The root element of untrusted XML: over MAX_BYTES, a DTD, an entity, an external
    reference or malformed XML raise Unreadable."""
    from defusedxml import DefusedXmlException
    from defusedxml.ElementTree import fromstring

    if len(data) > MAX_BYTES:
        raise Unreadable(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    try:
        return fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise Unreadable("The file declares a DTD, entities or external references, which are refused.") from None
    except ParseError:
        raise Unreadable("The file is not well-formed XML.") from None


def amount(text: str | None, term: str) -> Decimal:
    """A received amount or quantity; one that is missing or not a number raises Unreadable
    naming its term."""
    try:
        value = Decimal((text or "").strip())
    except InvalidOperation:
        raise Unreadable(f"{term} is not a number.") from None
    if not value.is_finite():
        raise Unreadable(f"{term} is not a number.")
    return value


def number(value: Decimal) -> str:
    """A decimal as XML text, without an exponent."""
    return format(value, "f")


# Received files: the V7 term rules, then the document the file books as.

_MAX_NUMBER, _MAX_PARTY, _MAX_SELLER_ID, _MAX_LINE_NAME = 64, 500, 100, 2000
_HUNDRED = Decimal(100)


def _iso_date(value: str | None, term: str) -> None:
    from datetime import date

    try:
        date.fromisoformat(value or "")
    except ValueError:
        raise Unreadable(f"{term} is not a date (YYYY-MM-DD).") from None
    if len(value or "") != 10:
        raise Unreadable(f"{term} is not a date (YYYY-MM-DD).")


def _close(term: str, stated: Decimal, computed: Decimal, tolerance: Decimal, what: str) -> None:
    if abs(stated - computed) > tolerance:
        raise Unreadable(f"{term} is {number(stated)} but {what} {number(computed)}.")


def check(invoice: Invoice) -> None:
    """The V7 rules of a received invoice's terms, each failure raising Unreadable naming the
    term: field lengths and formats, the type code, the currency, every line's amount, and the
    document totals (BG-22) and tax breakdown (BG-23) against the lines, within one minor unit
    per line."""
    from celerp.services.currencies import CURRENCY_CODES
    from celerp.services.money import currency_dp

    if len(invoice.number) > _MAX_NUMBER:
        raise Unreadable(f"BT-1 is longer than {_MAX_NUMBER} characters.")
    _iso_date(invoice.issue_date, "BT-2")
    if invoice.due_date is not None:
        _iso_date(invoice.due_date, "BT-9")
    if invoice.type_code not in (INVOICE, CREDIT_NOTE):
        raise Unreadable(f"BT-3 is {invoice.type_code}: only an invoice (380) or a credit note (381) is imported.")
    if invoice.currency not in CURRENCY_CODES:
        raise Unreadable(f"BT-5 {invoice.currency} is not a currency code this app knows.")
    for term, party in (("BT-27", invoice.seller), ("BT-44", invoice.buyer)):
        if len(party.name) > _MAX_PARTY:
            raise Unreadable(f"{term} is longer than {_MAX_PARTY} characters.")
    seller_id = invoice.seller.tax_id
    if seller_id is not None and (len(seller_id) > _MAX_SELLER_ID or any(ord(c) < 32 for c in seller_id)):
        raise Unreadable(f"BT-31 must be 1 to {_MAX_SELLER_ID} characters with no control characters.")

    unit = Decimal(1).scaleb(-currency_dp(invoice.currency))
    taxable: dict[tuple[str, Decimal], Decimal] = {}
    for line in invoice.lines:
        if len(line.name) > _MAX_LINE_NAME:
            raise Unreadable(f"BT-153 of line {line.id} is longer than {_MAX_LINE_NAME} characters.")
        if not ZERO <= line.rate <= _HUNDRED:
            raise Unreadable(f"BT-152 of line {line.id} is {number(line.rate)}: a rate is 0 to 100.")
        if line.charge:
            raise Unreadable(f"BG-28 on line {line.id}: a line charge cannot be booked. Ask the sender to "
                             "include it in the line price.")
        if line.base_quantity <= 0:
            raise Unreadable(f"BT-149 of line {line.id} must be more than 0.")
        _close("BT-131", line.net, line.quantity * line.price / line.base_quantity - (line.allowance or ZERO),
               unit, f"line {line.id} quantity times price is")
        key = (line.category, line.rate)
        taxable[key] = taxable.get(key, ZERO) + line.net
    tolerance = unit * len(invoice.lines)
    allowances = sum((a.amount for a in invoice.allowances if not a.charge), ZERO)
    charges = sum((a.amount for a in invoice.allowances if a.charge), ZERO)
    for a in invoice.allowances:
        key = (a.category, a.rate)
        taxable[key] = taxable.get(key, ZERO) + (a.amount if a.charge else -a.amount)
    _close("BT-106", invoice.line_total, sum((line.net for line in invoice.lines), ZERO), tolerance,
           "the lines add up to")
    _close("BT-107", invoice.allowance_total, allowances, tolerance, "the allowances (BG-20) add up to")
    _close("BT-108", invoice.charge_total, charges, tolerance, "the charges (BG-21) add up to")
    _close("BT-109", invoice.tax_exclusive, invoice.line_total - invoice.allowance_total + invoice.charge_total,
           tolerance, "BT-106 - BT-107 + BT-108 is")
    for sub in invoice.tax_subtotals:
        _close("BT-116", sub.taxable, taxable.get((sub.category, sub.rate), ZERO), tolerance,
               f"the lines in category {sub.category} at {number(sub.rate)}% add up to")
        _close("BT-117", sub.tax, sub.taxable * sub.rate / _HUNDRED, unit, f"{number(sub.rate)}% of BT-116 is")
    _close("BT-110", invoice.tax_total, sum((sub.tax for sub in invoice.tax_subtotals), ZERO), tolerance,
           "the tax breakdown (BT-117) adds up to")
    _close("BT-112", invoice.total, invoice.tax_exclusive + invoice.tax_total, tolerance, "BT-109 + BT-110 is")
    _close("BT-115", invoice.payable, invoice.total - invoice.prepaid + invoice.rounding, tolerance,
           "BT-112 - BT-113 + BT-114 is")


def check_recomputed(invoice: Invoice, tax, total) -> None:
    """The invoice's tax (BT-110) and total (BT-112) against the document recomputed from it
    locally, within one minor unit per line; Unreadable naming the term otherwise."""
    from celerp.services.money import currency_dp, to_decimal

    tolerance = Decimal(1).scaleb(-currency_dp(invoice.currency)) * len(invoice.lines)
    _close("BT-110", invoice.tax_total, to_decimal(tax), tolerance, "the lines' VAT recomputes to")
    _close("BT-112", invoice.total, to_decimal(total), tolerance, "the document recomputes to")


def _tax(category: str, rate: Decimal) -> list[dict]:
    return [{"code": category, "rate": float(rate)}] if rate else []


def to_document(invoice: Invoice) -> dict:
    """The document a checked received invoice files as, in the shape a shared document has: the
    sender's view (an invoice or a credit note), the seller as the sending company, each line's
    price per one unit (BT-146 over BT-149) with its allowance (BG-27) as the line discount, the
    document allowances (BG-20) and charges (BG-21) as the flat discount and the shipping, and the
    amount the seller states as paid (BT-113) as ``stated_paid``. Amounts are recomputed from
    this by whoever stores it."""
    lines = []
    for line in invoice.lines:
        price = line.price / line.base_quantity
        gross = line.quantity * price
        lines.append({
            "name": line.name, "quantity": float(line.quantity), "unit_price": float(price),
            "discount_pct": float(line.allowance / gross * _HUNDRED) if line.allowance and gross else 0.0,
            "taxes": _tax(line.category, line.rate),
        })
    charge = next((a for a in invoice.allowances if a.charge), None)
    return {
        "doc_type": "credit_note" if invoice.type_code == CREDIT_NOTE else "invoice",
        "ref_id": invoice.number, "issue_date": invoice.issue_date, "due_date": invoice.due_date,
        "currency": invoice.currency, "company_name": invoice.seller.name,
        "company_tax_id": invoice.seller.tax_id, "contact_company_name": invoice.buyer.name,
        "line_items": lines, "discount_type": "flat",
        "discount": float(invoice.allowance_total), "shipping": float(invoice.charge_total),
        "shipping_taxes": _tax(charge.category, charge.rate) if charge else [],
        "stated_paid": float(invoice.prepaid),
    }
