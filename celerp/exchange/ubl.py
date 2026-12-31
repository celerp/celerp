# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The EN 16931 invoice as OASIS UBL 2.1: an Invoice (380) or a CreditNote (381)."""
from __future__ import annotations

from decimal import Decimal
from xml.etree.ElementTree import Element, SubElement, register_namespace, tostring

from celerp.exchange.en16931 import (CREDIT_NOTE, ZERO, AllowanceCharge, Invoice, Line, Party, TaxSubtotal,
                                     Unreadable, EXEMPTION_CODES, allowance_reason, amount, indicator, mandatory, number,
                                     occurrences, outside_vat, parse, qualified)

_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
_ROOT = "urn:oasis:names:specification:ubl:schema:xsd:{kind}-2"
register_namespace("cbc", _CBC)
register_namespace("cac", _CAC)


def _kind(type_code: str) -> str:
    return "CreditNote" if type_code == CREDIT_NOTE else "Invoice"


# --- writing -------------------------------------------------------------------------------

def _cbc(parent: Element, tag: str, text, **attrs) -> None:
    el = SubElement(parent, f"{{{_CBC}}}{tag}", attrs)
    el.text = number(text) if isinstance(text, Decimal) else str(text)


def _cac(parent: Element, tag: str) -> Element:
    return SubElement(parent, f"{{{_CAC}}}{tag}")


def _category(parent: Element, tag: str, category: str, rate: Decimal, sub: TaxSubtotal | None = None) -> None:
    el = _cac(parent, tag)
    _cbc(el, "ID", category)
    if category != "O":  # BR-O-05 to BR-O-07: no rate
        _cbc(el, "Percent", rate)
    if sub and category in EXEMPTION_CODES:
        _cbc(el, "TaxExemptionReasonCode", EXEMPTION_CODES[category])
    if sub and sub.reason:
        _cbc(el, "TaxExemptionReason", sub.reason)
    _cbc(_cac(el, "TaxScheme"), "ID", "VAT")


def _party(parent: Element, tag: str, party: Party, vat: bool) -> None:
    el = _cac(_cac(parent, tag), "Party")
    plain = party.plain_id or (None if vat else party.tax_id)
    if plain:
        _cbc(_cac(el, "PartyIdentification"), "ID", plain)
    address = _cac(el, "PostalAddress")
    for name, value in (("StreetName", party.line1), ("AdditionalStreetName", party.line2), ("CityName", party.city),
                        ("PostalZone", party.postal_code), ("CountrySubentity", party.state)):
        if value:
            _cbc(address, name, value)
    if party.country:
        _cbc(_cac(address, "Country"), "IdentificationCode", party.country)
    if party.tax_id and vat:
        scheme = _cac(el, "PartyTaxScheme")
        _cbc(scheme, "CompanyID", party.tax_id)
        _cbc(_cac(scheme, "TaxScheme"), "ID", "VAT")
    _cbc(_cac(el, "PartyLegalEntity"), "RegistrationName", party.name)


def _allowance_charge(parent: Element, charge: bool, value: Decimal, currency: str,
                      category: tuple[str, Decimal] | None = None) -> None:
    el = _cac(parent, "AllowanceCharge")
    _cbc(el, "ChargeIndicator", "true" if charge else "false")
    _cbc(el, "AllowanceChargeReasonCode", allowance_reason(charge, category is not None))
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
    vat = not outside_vat(invoice)
    _party(root, "AccountingSupplierParty", invoice.seller, vat)
    _party(root, "AccountingCustomerParty", invoice.buyer, vat)
    if invoice.due_date and kind == "CreditNote":
        _cbc(_cac(root, "PaymentMeans"), "PaymentDueDate", invoice.due_date)
    if invoice.payment_terms:
        _cbc(_cac(root, "PaymentTerms"), "Note", invoice.payment_terms)
    for ac in invoice.allowances:
        _allowance_charge(root, ac.charge, ac.amount, cur, (ac.category, ac.rate))
    total = _cac(root, "TaxTotal")
    _cbc(total, "TaxAmount", invoice.tax_total, currencyID=cur)
    for sub in invoice.tax_subtotals:
        el = _cac(total, "TaxSubtotal")
        _cbc(el, "TaxableAmount", sub.taxable, currencyID=cur)
        _cbc(el, "TaxAmount", sub.tax, currencyID=cur)
        _category(el, "TaxCategory", sub.category, sub.rate, sub)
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


def _money(el: Element | None, path: str, term: str, default: Decimal | None = None) -> Decimal:
    text = _text(el, path)
    if text is None and default is not None:
        return default
    return amount(text, term)


def _read_party(root: Element, tag: str) -> Party:
    party = _find(root, f"cac:{tag}/cac:Party")
    scheme = qualified(_findall(party, "cac:PartyTaxScheme") if party is not None else [],
                       lambda s: _text(s, "cac:TaxScheme/cbc:ID") == "VAT")
    tax_id = _text(scheme, "cbc:CompanyID") or _text(party, "cac:PartyIdentification/cbc:ID")
    name = _text(party, "cac:PartyLegalEntity/cbc:RegistrationName") or _text(party, "cac:PartyName/cbc:Name")
    address = _find(party, "cac:PostalAddress")
    return Party(name or "", tax_id or None, line1=_text(address, "cbc:StreetName") or "",
                 line2=_text(address, "cbc:AdditionalStreetName") or "", city=_text(address, "cbc:CityName") or "",
                 postal_code=_text(address, "cbc:PostalZone") or "", state=_text(address, "cbc:CountrySubentity") or "",
                 country=_text(address, "cac:Country/cbc:IdentificationCode") or "")


def _read_allowance(el: Element, terms: tuple[str, str, str]) -> tuple[bool, Decimal, str, Decimal]:
    category = _find(el, "cac:TaxCategory")
    return (indicator(_text(el, "cbc:ChargeIndicator"), "ChargeIndicator"), _money(el, "cbc:Amount", terms[0]),
            _text(category, "cbc:ID") or "", _money(category, "cbc:Percent", terms[2], ZERO))


def read(data: bytes) -> Invoice:
    """The EN 16931 invoice in a UBL Invoice or CreditNote; Unreadable names what is wrong."""
    return from_root(parse(data))


def from_root(root: Element) -> Invoice:
    """``read`` of a file already parsed (en16931.parse)."""
    kind = next((k for k in ("Invoice", "CreditNote") if root.tag == f"{{{_ROOT.format(kind=k)}}}{k}"), None)
    if kind is None:
        raise Unreadable("not_ubl")
    lines = []
    for el in _findall(root, f"cac:{kind}Line"):
        quantity_tag = "CreditedQuantity" if kind == "CreditNote" else "InvoicedQuantity"
        line_ac = [_read_allowance(ac, ("BT-136", "", "")) for ac in _findall(el, "cac:AllowanceCharge")]
        category = _find(el, "cac:Item/cac:ClassifiedTaxCategory")
        lines.append(Line(
            id=_text(el, "cbc:ID") or "", quantity=_money(el, f"cbc:{quantity_tag}", "BT-129"),
            net=_money(el, "cbc:LineExtensionAmount", "BT-131"), name=_text(el, "cac:Item/cbc:Name") or "",
            category=_text(category, "cbc:ID") or "", rate=_money(category, "cbc:Percent", "BT-152", ZERO),
            price=_money(el, "cac:Price/cbc:PriceAmount", "BT-146"),
            base_quantity=_money(el, "cac:Price/cbc:BaseQuantity", "BT-149", Decimal(1)),
            allowance=occurrences(a[1] for a in line_ac if not a[0]),
            charge=occurrences(a[1] for a in line_ac if a[0])))
    if not lines:
        raise Unreadable("no_lines")
    allowances = tuple(AllowanceCharge(*_read_allowance(ac, ("BT-92", "BT-95", "BT-96")))
                       for ac in _findall(root, "cac:AllowanceCharge"))
    currency = _text(root, "cbc:DocumentCurrencyCode") or ""
    tax_total = qualified(_findall(root, "cac:TaxTotal"),
                          lambda t: getattr(_find(t, "cbc:TaxAmount"), "attrib", {}).get("currencyID") == currency)
    subtotals = tuple(
        TaxSubtotal(_text(sub, "cac:TaxCategory/cbc:ID") or "",
                    _money(sub, "cac:TaxCategory/cbc:Percent", "BT-119", ZERO),
                    _money(sub, "cbc:TaxableAmount", "BT-116"), _money(sub, "cbc:TaxAmount", "BT-117"),
                    _text(sub, "cac:TaxCategory/cbc:TaxExemptionReason") or "")
        for sub in (_findall(tax_total, "cac:TaxSubtotal") if tax_total is not None else []))
    sums = _find(root, "cac:LegalMonetaryTotal")
    if sums is None:
        raise Unreadable("missing", term="BG-22")
    due = _text(root, "cbc:DueDate") or _text(root, "cac:PaymentMeans/cbc:PaymentDueDate")
    return mandatory(Invoice(
        number=_text(root, "cbc:ID") or "", issue_date=_text(root, "cbc:IssueDate") or "",
        type_code=_text(root, f"cbc:{kind}TypeCode") or "",
        currency=currency, seller=_read_party(root, "AccountingSupplierParty"),
        buyer=_read_party(root, "AccountingCustomerParty"),
        lines=tuple(lines), tax_subtotals=subtotals,
        line_total=_money(sums, "cbc:LineExtensionAmount", "BT-106"),
        tax_exclusive=_money(sums, "cbc:TaxExclusiveAmount", "BT-109"),
        tax_total=_money(tax_total, "cbc:TaxAmount", "BT-110", ZERO),
        total=_money(sums, "cbc:TaxInclusiveAmount", "BT-112"), payable=_money(sums, "cbc:PayableAmount", "BT-115"),
        due_date=due, payment_terms=_text(root, "cac:PaymentTerms/cbc:Note") or None,
        allowance_total=_money(sums, "cbc:AllowanceTotalAmount", "BT-107", ZERO),
        charge_total=_money(sums, "cbc:ChargeTotalAmount", "BT-108", ZERO),
        prepaid=_money(sums, "cbc:PrepaidAmount", "BT-113", ZERO),
        rounding=_money(sums, "cbc:PayableRoundingAmount", "BT-114", ZERO), allowances=allowances,
        customization=_text(root, "cbc:CustomizationID") or ""))
