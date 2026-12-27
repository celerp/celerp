# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The EN 16931 invoice as UN/CEFACT Cross Industry Invoice (D16B): type code 380 or 381."""
from __future__ import annotations

from decimal import Decimal
from xml.etree.ElementTree import Element, SubElement, register_namespace, tostring

from celerp.exchange.en16931 import (ZERO, AllowanceCharge, Invoice, Line, Party, TaxSubtotal, Unreadable,
                                     EXEMPTION_CODES, allowance_reason, amount, indicator, mandatory, number,
                                     occurrences, outside_vat, parse, qualified)

_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
for _prefix, _uri in (("rsm", _RSM), ("ram", _RAM), ("udt", _UDT)):
    register_namespace(_prefix, _uri)


def _q(path: str) -> str:
    return path.replace("rsm:", f"{{{_RSM}}}").replace("ram:", f"{{{_RAM}}}").replace("udt:", f"{{{_UDT}}}")


# --- writing -------------------------------------------------------------------------------

def _el(parent: Element, path: str, text=None, **attrs) -> Element:
    el = SubElement(parent, _q(path), attrs)
    if text is not None:
        el.text = number(text) if isinstance(text, Decimal) else str(text)
    return el


def _date(parent: Element, tag: str, iso: str) -> None:
    _el(_el(parent, tag), "udt:DateTimeString", iso.replace("-", ""), format="102")


def _tax(parent: Element, category: str, rate: Decimal, *, sub: TaxSubtotal | None = None,
         tag: str = "ram:ApplicableTradeTax") -> None:
    el = _el(parent, tag)
    if sub:
        _el(el, "ram:CalculatedAmount", sub.tax)
    _el(el, "ram:TypeCode", "VAT")
    if sub:
        if sub.reason:
            _el(el, "ram:ExemptionReason", sub.reason)
        _el(el, "ram:BasisAmount", sub.taxable)
    _el(el, "ram:CategoryCode", category)
    if sub and category in EXEMPTION_CODES:
        _el(el, "ram:ExemptionReasonCode", EXEMPTION_CODES[category])
    if category != "O":  # BR-O-05 to BR-O-07: no rate
        _el(el, "ram:RateApplicablePercent", rate)


def _allowance_charge(parent: Element, charge: bool, value: Decimal,
                      category: tuple[str, Decimal] | None = None) -> None:
    el = _el(parent, "ram:SpecifiedTradeAllowanceCharge")
    _el(_el(el, "ram:ChargeIndicator"), "udt:Indicator", "true" if charge else "false")
    _el(el, "ram:ActualAmount", value)
    _el(el, "ram:ReasonCode", allowance_reason(charge, category is not None))
    if category:
        _tax(el, *category, tag="ram:CategoryTradeTax")


def _party(parent: Element, tag: str, party: Party, vat: bool) -> None:
    el = _el(parent, tag)
    plain = party.plain_id or (None if vat else party.tax_id)
    if plain:
        _el(el, "ram:ID", plain)
    _el(el, "ram:Name", party.name)
    address = _el(el, "ram:PostalTradeAddress")
    for name, value in (("PostcodeCode", party.postal_code), ("LineOne", party.line1), ("LineTwo", party.line2),
                        ("CityName", party.city), ("CountryID", party.country),
                        ("CountrySubDivisionName", party.state)):
        if value:
            _el(address, f"ram:{name}", value)
    if party.tax_id and vat:
        _el(_el(el, "ram:SpecifiedTaxRegistration"), "ram:ID", party.tax_id, schemeID="VA")


def write(invoice: Invoice) -> bytes:
    """The invoice as CII XML bytes."""
    root = Element(_q("rsm:CrossIndustryInvoice"))
    _el(_el(_el(root, "rsm:ExchangedDocumentContext"), "ram:GuidelineSpecifiedDocumentContextParameter"),
        "ram:ID", invoice.customization)
    head = _el(root, "rsm:ExchangedDocument")
    _el(head, "ram:ID", invoice.number)
    _el(head, "ram:TypeCode", invoice.type_code)
    _date(head, "ram:IssueDateTime", invoice.issue_date)
    trade = _el(root, "rsm:SupplyChainTradeTransaction")
    for line in invoice.lines:
        item = _el(trade, "ram:IncludedSupplyChainTradeLineItem")
        _el(_el(item, "ram:AssociatedDocumentLineDocument"), "ram:LineID", line.id)
        _el(_el(item, "ram:SpecifiedTradeProduct"), "ram:Name", line.name)
        price = _el(_el(item, "ram:SpecifiedLineTradeAgreement"), "ram:NetPriceProductTradePrice")
        _el(price, "ram:ChargeAmount", line.price)
        _el(price, "ram:BasisQuantity", line.base_quantity, unitCode="C62")
        _el(_el(item, "ram:SpecifiedLineTradeDelivery"), "ram:BilledQuantity", line.quantity, unitCode="C62")
        settlement = _el(item, "ram:SpecifiedLineTradeSettlement")
        _tax(settlement, line.category, line.rate)
        if line.allowance is not None:
            _allowance_charge(settlement, False, line.allowance)
        if line.charge is not None:
            _allowance_charge(settlement, True, line.charge)
        _el(_el(settlement, "ram:SpecifiedTradeSettlementLineMonetarySummation"), "ram:LineTotalAmount", line.net)
    agreement = _el(trade, "ram:ApplicableHeaderTradeAgreement")
    vat = not outside_vat(invoice)
    _party(agreement, "ram:SellerTradeParty", invoice.seller, vat)
    _party(agreement, "ram:BuyerTradeParty", invoice.buyer, vat)
    _el(trade, "ram:ApplicableHeaderTradeDelivery")
    settlement = _el(trade, "ram:ApplicableHeaderTradeSettlement")
    _el(settlement, "ram:InvoiceCurrencyCode", invoice.currency)
    for sub in invoice.tax_subtotals:
        _tax(settlement, sub.category, sub.rate, sub=sub)
    for ac in invoice.allowances:
        _allowance_charge(settlement, ac.charge, ac.amount, (ac.category, ac.rate))
    if invoice.payment_terms or invoice.due_date:
        terms = _el(settlement, "ram:SpecifiedTradePaymentTerms")
        if invoice.payment_terms:
            _el(terms, "ram:Description", invoice.payment_terms)
        if invoice.due_date:
            _date(terms, "ram:DueDateDateTime", invoice.due_date)
    sums = _el(settlement, "ram:SpecifiedTradeSettlementHeaderMonetarySummation")
    _el(sums, "ram:LineTotalAmount", invoice.line_total)
    _el(sums, "ram:ChargeTotalAmount", invoice.charge_total)
    _el(sums, "ram:AllowanceTotalAmount", invoice.allowance_total)
    _el(sums, "ram:TaxBasisTotalAmount", invoice.tax_exclusive)
    _el(sums, "ram:TaxTotalAmount", invoice.tax_total, currencyID=invoice.currency)
    _el(sums, "ram:RoundingAmount", invoice.rounding)
    _el(sums, "ram:GrandTotalAmount", invoice.total)
    _el(sums, "ram:TotalPrepaidAmount", invoice.prepaid)
    _el(sums, "ram:DuePayableAmount", invoice.payable)
    return tostring(root, encoding="UTF-8", xml_declaration=True)


# --- reading -------------------------------------------------------------------------------

def _text(el: Element | None, path: str) -> str | None:
    found = el.find(_q(path)) if el is not None else None
    return found.text.strip() if found is not None and found.text is not None else None


def _money(el: Element | None, path: str, term: str, default: Decimal | None = None) -> Decimal:
    text = _text(el, path)
    if text is None and default is not None:
        return default
    return amount(text, term)


def _iso(text: str | None) -> str | None:
    if not text:
        return None
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 and text.isdigit() else text


def _read_allowance(el: Element) -> tuple[bool, Decimal, str, Decimal]:
    tax = el.find(_q("ram:CategoryTradeTax"))
    return (indicator(_text(el, "ram:ChargeIndicator/udt:Indicator"), "ChargeIndicator"),
            _money(el, "ram:ActualAmount", "BT-92"),
            _text(tax, "ram:CategoryCode") or "", _money(tax, "ram:RateApplicablePercent", "BT-96", ZERO))


def _read_party(el: Element | None) -> Party:
    registration = qualified(el.findall(_q("ram:SpecifiedTaxRegistration")) if el is not None else [],
                             lambda r: getattr(r.find(_q("ram:ID")), "attrib", {}).get("schemeID") == "VA")
    address = el.find(_q("ram:PostalTradeAddress")) if el is not None else None
    return Party(_text(el, "ram:Name") or "", _text(registration, "ram:ID") or _text(el, "ram:ID") or None,
                 line1=_text(address, "ram:LineOne") or "", line2=_text(address, "ram:LineTwo") or "",
                 city=_text(address, "ram:CityName") or "", postal_code=_text(address, "ram:PostcodeCode") or "",
                 state=_text(address, "ram:CountrySubDivisionName") or "", country=_text(address, "ram:CountryID") or "")


def read(data: bytes) -> Invoice:
    """The EN 16931 invoice in a CII CrossIndustryInvoice; Unreadable names what is wrong."""
    return from_root(parse(data))


def from_root(root: Element) -> Invoice:
    """``read`` of a file already parsed (en16931.parse)."""
    if root.tag != _q("rsm:CrossIndustryInvoice"):
        raise Unreadable("not_cii")
    head = root.find(_q("rsm:ExchangedDocument"))
    trade = root.find(_q("rsm:SupplyChainTradeTransaction"))
    if head is None or trade is None:
        raise Unreadable("missing", term="BT-1")
    lines = []
    for item in trade.findall(_q("ram:IncludedSupplyChainTradeLineItem")):
        settlement = item.find(_q("ram:SpecifiedLineTradeSettlement"))
        tax = settlement.find(_q("ram:ApplicableTradeTax")) if settlement is not None else None
        line_ac = [_read_allowance(ac) for ac in
                   (settlement.findall(_q("ram:SpecifiedTradeAllowanceCharge")) if settlement is not None else [])]
        price = item.find(_q("ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice"))
        lines.append(Line(
            id=_text(item, "ram:AssociatedDocumentLineDocument/ram:LineID") or "",
            quantity=_money(item, "ram:SpecifiedLineTradeDelivery/ram:BilledQuantity", "BT-129"),
            net=_money(settlement, "ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount", "BT-131"),
            name=_text(item, "ram:SpecifiedTradeProduct/ram:Name") or "",
            category=_text(tax, "ram:CategoryCode") or "",
            rate=_money(tax, "ram:RateApplicablePercent", "BT-152", ZERO),
            price=_money(price, "ram:ChargeAmount", "BT-146"),
            base_quantity=_money(price, "ram:BasisQuantity", "BT-149", Decimal(1)),
            allowance=occurrences(a[1] for a in line_ac if not a[0]),
            charge=occurrences(a[1] for a in line_ac if a[0])))
    if not lines:
        raise Unreadable("no_lines")
    agreement = trade.find(_q("ram:ApplicableHeaderTradeAgreement"))
    settlement = trade.find(_q("ram:ApplicableHeaderTradeSettlement"))
    sums = settlement.find(_q("ram:SpecifiedTradeSettlementHeaderMonetarySummation")) if settlement is not None else None
    if sums is None:
        raise Unreadable("missing", term="BG-22")
    currency = _text(settlement, "ram:InvoiceCurrencyCode") or ""
    tax_total = qualified(sums.findall(_q("ram:TaxTotalAmount")), lambda t: t.get("currencyID") == currency)
    return mandatory(Invoice(
        number=_text(head, "ram:ID") or "",
        issue_date=_iso(_text(head, "ram:IssueDateTime/udt:DateTimeString")) or "",
        type_code=_text(head, "ram:TypeCode") or "",
        currency=currency,
        seller=_read_party(agreement.find(_q("ram:SellerTradeParty")) if agreement is not None else None),
        buyer=_read_party(agreement.find(_q("ram:BuyerTradeParty")) if agreement is not None else None),
        lines=tuple(lines),
        tax_subtotals=tuple(
            TaxSubtotal(_text(tax, "ram:CategoryCode") or "", _money(tax, "ram:RateApplicablePercent", "BT-119", ZERO),
                        _money(tax, "ram:BasisAmount", "BT-116"), _money(tax, "ram:CalculatedAmount", "BT-117"),
                        _text(tax, "ram:ExemptionReason") or "")
            for tax in settlement.findall(_q("ram:ApplicableTradeTax"))),
        line_total=_money(sums, "ram:LineTotalAmount", "BT-106"),
        tax_exclusive=_money(sums, "ram:TaxBasisTotalAmount", "BT-109"),
        tax_total=amount(tax_total.text.strip(), "BT-110") if tax_total is not None and tax_total.text else ZERO,
        total=_money(sums, "ram:GrandTotalAmount", "BT-112"), payable=_money(sums, "ram:DuePayableAmount", "BT-115"),
        due_date=_iso(_text(settlement, "ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString")),
        payment_terms=_text(settlement, "ram:SpecifiedTradePaymentTerms/ram:Description") or None,
        allowance_total=_money(sums, "ram:AllowanceTotalAmount", "BT-107", ZERO),
        charge_total=_money(sums, "ram:ChargeTotalAmount", "BT-108", ZERO),
        prepaid=_money(sums, "ram:TotalPrepaidAmount", "BT-113", ZERO),
        rounding=_money(sums, "ram:RoundingAmount", "BT-114", ZERO),
        allowances=tuple(AllowanceCharge(*_read_allowance(ac))
                         for ac in settlement.findall(_q("ram:SpecifiedTradeAllowanceCharge"))),
        customization=_text(root, "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID") or ""))
