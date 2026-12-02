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
    shipping as document allowance and charge, the tax per category and rate, and the stored
    totals."""
    from celerp.services.doc_balance import doc_tax, doc_value
    from celerp.services.money import document_line_amount, round_money, to_decimal

    currency = doc.get("currency") or "USD"

    def money(value) -> Decimal:
        return round_money(to_decimal(value or 0), currency)

    lines, groups = [], {}
    for n, li in enumerate(doc.get("line_items") or [], 1):
        category, rate, tax = _vat(li.get("taxes"))
        quantity, price = to_decimal(li.get("quantity") or 0), to_decimal(li.get("unit_price") or 0)
        net = money(document_line_amount(li, currency) or 0)
        allowance = money(quantity * price) - net
        lines.append(Line(str(n), quantity, net, str(li.get("description") or li.get("name") or ""), category, rate,
                          price, allowance=allowance if allowance > 0 else None))
        group = groups.setdefault((category, rate), [ZERO, ZERO])
        group[0] += net
        group[1] += tax
    first = (lines[0].category, lines[0].rate) if lines else ("Z", ZERO)
    allowances = []
    discount = money(doc.get("discount_amount"))
    if discount > 0:
        allowances.append(AllowanceCharge(False, discount, *first))
        groups.setdefault(first, [ZERO, ZERO])[0] -= discount
    shipping = money(doc.get("shipping"))
    if shipping:
        category, rate, tax = _vat(doc.get("shipping_taxes"))
        key = (category, rate) if doc.get("shipping_taxes") else first
        allowances.append(AllowanceCharge(True, shipping, *key))
        group = groups.setdefault(key, [ZERO, ZERO])
        group[0] += shipping
        group[1] += tax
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
