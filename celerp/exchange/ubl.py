# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The EN 16931 invoice as OASIS UBL 2.1: an Invoice (380) or a CreditNote (381)."""
from __future__ import annotations

from decimal import Decimal
from xml.etree.ElementTree import Element, SubElement, register_namespace, tostring

from celerp.exchange.en16931 import (CREDIT_NOTE, ZERO, AllowanceCharge, Invoice, Line, Party, TaxSubtotal,
                                     Unreadable, amount, number, parse)

_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
_ROOT = "urn:oasis:names:specification:ubl:schema:xsd:{kind}-2"
register_namespace("cbc", _CBC)
register_namespace("cac", _CAC)


def _kind(type_code: str) -> str:
    return "CreditNote" if type_code == CREDIT_NOTE else "Invoice"


# --- writing -------------------------------------------------------------------------------

def _cbc(parent: Element, tag: str, text, **attrs) -> Element:
    el = SubElement(parent, f"{{{_CBC}}}{tag}", attrs)
    el.text = number(text) if isinstance(text, Decimal) else str(text)
    return el


def _cac(parent: Element, tag: str) -> Element:
    return SubElement(parent, f"{{{_CAC}}}{tag}")


def _category(parent: Element, tag: str, category: str, rate: Decimal) -> None:
    el = _cac(parent, tag)
    _cbc(el, "ID", category)
    _cbc(el, "Percent", rate)
    _cbc(_cac(el, "TaxScheme"), "ID", "VAT")


def _party(parent: Element, tag: str, party: Party) -> None:
    el = _cac(_cac(parent, tag), "Party")
    if party.tax_id:
        scheme = _cac(el, "PartyTaxScheme")
        _cbc(scheme, "CompanyID", party.tax_id)
        _cbc(_cac(scheme, "TaxScheme"), "ID", "VAT")
    _cbc(_cac(el, "PartyLegalEntity"), "RegistrationName", party.name)


def _allowance_charge(parent: Element, charge: bool, value: Decimal, currency: str,
                      category: tuple[str, Decimal] | None = None) -> None:
    el = _cac(parent, "AllowanceCharge")
    _cbc(el, "ChargeIndicator", "true" if charge else "false")
    _cbc(el, "Amount", value, currencyID=currency)
    if category:
        _category(el, "TaxCategory", *category)


def write(invoice: Invoice) -> bytes:
    """The invoice as UBL XML bytes."""
    kind, cur = _kind(invoice.type_code), invoice.currency
    # The root's namespace is the document's default one, so the file starts <Invoice or <CreditNote.
    root = Element(kind, {"xmlns": _ROOT.format(kind=kind)})
    _cbc(root, "CustomizationID", invoice.customization)
    _cbc(root, "ID", invoice.number)
    _cbc(root, "IssueDate", invoice.issue_date)
    if invoice.due_date and kind == "Invoice":
        _cbc(root, "DueDate", invoice.due_date)
    _cbc(root, f"{kind}TypeCode", invoice.type_code)
    _cbc(root, "DocumentCurrencyCode", cur)
    _party(root, "AccountingSupplierParty", invoice.seller)
    _party(root, "AccountingCustomerParty", invoice.buyer)
    if invoice.due_date and kind == "CreditNote":
        _cbc(_cac(root, "PaymentMeans"), "PaymentDueDate", invoice.due_date)
    for ac in invoice.allowances:
        _allowance_charge(root, ac.charge, ac.amount, cur, (ac.category, ac.rate))
    total = _cac(root, "TaxTotal")
    _cbc(total, "TaxAmount", invoice.tax_total, currencyID=cur)
    for sub in invoice.tax_subtotals:
        el = _cac(total, "TaxSubtotal")
        _cbc(el, "TaxableAmount", sub.taxable, currencyID=cur)
        _cbc(el, "TaxAmount", sub.tax, currencyID=cur)
        _category(el, "TaxCategory", sub.category, sub.rate)
    sums = _cac(root, "LegalMonetaryTotal")
    for tag, value in (("LineExtensionAmount", invoice.line_total), ("TaxExclusiveAmount", invoice.tax_exclusive),
                       ("TaxInclusiveAmount", invoice.total), ("AllowanceTotalAmount", invoice.allowance_total),
                       ("ChargeTotalAmount", invoice.charge_total), ("PrepaidAmount", invoice.prepaid),
                       ("PayableRoundingAmount", invoice.rounding), ("PayableAmount", invoice.payable)):
        _cbc(sums, tag, value, currencyID=cur)
    for line in invoice.lines:
        el = _cac(root, f"{kind}Line")
        _cbc(el, "ID", line.id)
        _cbc(el, "CreditedQuantity" if kind == "CreditNote" else "InvoicedQuantity", line.quantity, unitCode="C62")
        _cbc(el, "LineExtensionAmount", line.net, currencyID=cur)
        if line.allowance is not None:
            _allowance_charge(el, False, line.allowance, cur)
        if line.charge is not None:
            _allowance_charge(el, True, line.charge, cur)
        item = _cac(el, "Item")
        _cbc(item, "Name", line.name)
        _category(item, "ClassifiedTaxCategory", line.category, line.rate)
        price = _cac(el, "Price")
        _cbc(price, "PriceAmount", line.price, currencyID=cur)
        _cbc(price, "BaseQuantity", line.base_quantity, unitCode="C62")
    return tostring(root, encoding="UTF-8", xml_declaration=True)


# --- reading -------------------------------------------------------------------------------

def _find(el: Element | None, path: str) -> Element | None:
    if el is None:
        return None
    return el.find(path.replace("cbc:", f"{{{_CBC}}}").replace("cac:", f"{{{_CAC}}}"))


def _findall(el: Element, path: str) -> list[Element]:
    return el.findall(path.replace("cbc:", f"{{{_CBC}}}").replace("cac:", f"{{{_CAC}}}"))


def _text(el: Element | None, path: str) -> str | None:
    found = _find(el, path)
    return found.text.strip() if found is not None and found.text is not None else None


def _required(el: Element | None, path: str, term: str) -> str:
    value = _text(el, path)
    if not value:
        raise Unreadable(f"{term} is missing.")
    return value


def _money(el: Element | None, path: str, term: str, default: Decimal | None = None) -> Decimal:
    text = _text(el, path)
    if text is None and default is not None:
        return default
    return amount(text, term)


def _read_party(root: Element, tag: str, name_term: str) -> Party:
    party = _find(root, f"cac:{tag}/cac:Party")
    tax_id = _text(party, "cac:PartyTaxScheme/cbc:CompanyID") or _text(party, "cac:PartyIdentification/cbc:ID")
    name = _text(party, "cac:PartyLegalEntity/cbc:RegistrationName") or _text(party, "cac:PartyName/cbc:Name")
    if not name:
        raise Unreadable(f"{name_term} is missing.")
    return Party(name, tax_id or None)


def _read_allowance(el: Element, terms: tuple[str, str, str]) -> tuple[bool, Decimal, str, Decimal]:
    category = _find(el, "cac:TaxCategory")
    return (_text(el, "cbc:ChargeIndicator") == "true", _money(el, "cbc:Amount", terms[0]),
            _text(category, "cbc:ID") or "", _money(category, "cbc:Percent", terms[2], ZERO))


def read(data: bytes) -> Invoice:
    """The EN 16931 invoice in a UBL Invoice or CreditNote; Unreadable names what is wrong."""
    return from_root(parse(data))


def from_root(root: Element) -> Invoice:
    """``read`` of a file already parsed (en16931.parse)."""
    kind = next((k for k in ("Invoice", "CreditNote") if root.tag == f"{{{_ROOT.format(kind=k)}}}{k}"), None)
    if kind is None:
        raise Unreadable("The file is not a UBL Invoice or CreditNote.")
    lines = []
    for el in _findall(root, f"cac:{kind}Line"):
        quantity_tag = "CreditedQuantity" if kind == "CreditNote" else "InvoicedQuantity"
        line_ac = [_read_allowance(ac, ("BT-136", "", "")) for ac in _findall(el, "cac:AllowanceCharge")]
        category = _find(el, "cac:Item/cac:ClassifiedTaxCategory")
        lines.append(Line(
            id=_required(el, "cbc:ID", "BT-126"), quantity=_money(el, f"cbc:{quantity_tag}", "BT-129"),
            net=_money(el, "cbc:LineExtensionAmount", "BT-131"), name=_text(el, "cac:Item/cbc:Name") or "",
            category=_required(category, "cbc:ID", "BT-151"), rate=_money(category, "cbc:Percent", "BT-152", ZERO),
            price=_money(el, "cac:Price/cbc:PriceAmount", "BT-146"),
            base_quantity=_money(el, "cac:Price/cbc:BaseQuantity", "BT-149", Decimal(1)),
            allowance=next((a[1] for a in line_ac if not a[0]), None),
            charge=next((a[1] for a in line_ac if a[0]), None)))
    if not lines:
        raise Unreadable("BG-25 is missing: the invoice has no lines.")
    allowances = tuple(AllowanceCharge(*_read_allowance(ac, ("BT-92", "BT-95", "BT-96")))
                       for ac in _findall(root, "cac:AllowanceCharge"))
    tax_total = _find(root, "cac:TaxTotal")
    subtotals = tuple(
        TaxSubtotal(_required(sub, "cac:TaxCategory/cbc:ID", "BT-118"),
                    _money(sub, "cac:TaxCategory/cbc:Percent", "BT-119", ZERO),
                    _money(sub, "cbc:TaxableAmount", "BT-116"), _money(sub, "cbc:TaxAmount", "BT-117"))
        for sub in (_findall(tax_total, "cac:TaxSubtotal") if tax_total is not None else []))
    sums = _find(root, "cac:LegalMonetaryTotal")
    if sums is None:
        raise Unreadable("BG-22 is missing.")
    due = _text(root, "cbc:DueDate") or _text(root, "cac:PaymentMeans/cbc:PaymentDueDate")
    return Invoice(
        number=_required(root, "cbc:ID", "BT-1"), issue_date=_required(root, "cbc:IssueDate", "BT-2"),
        type_code=_required(root, f"cbc:{kind}TypeCode", "BT-3"),
        currency=_required(root, "cbc:DocumentCurrencyCode", "BT-5"),
        seller=_read_party(root, "AccountingSupplierParty", "BT-27"),
        buyer=_read_party(root, "AccountingCustomerParty", "BT-44"),
        lines=tuple(lines), tax_subtotals=subtotals,
        line_total=_money(sums, "cbc:LineExtensionAmount", "BT-106"),
        tax_exclusive=_money(sums, "cbc:TaxExclusiveAmount", "BT-109"),
        tax_total=_money(tax_total, "cbc:TaxAmount", "BT-110", ZERO),
        total=_money(sums, "cbc:TaxInclusiveAmount", "BT-112"), payable=_money(sums, "cbc:PayableAmount", "BT-115"),
        due_date=due, allowance_total=_money(sums, "cbc:AllowanceTotalAmount", "BT-107", ZERO),
        charge_total=_money(sums, "cbc:ChargeTotalAmount", "BT-108", ZERO),
        prepaid=_money(sums, "cbc:PrepaidAmount", "BT-113", ZERO),
        rounding=_money(sums, "cbc:PayableRoundingAmount", "BT-114", ZERO), allowances=allowances,
        customization=_text(root, "cbc:CustomizationID") or "")
