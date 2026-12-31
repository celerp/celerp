# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The EN 16931 invoice: the business terms (BT-n) an issued invoice or credit note is sent with
and a received one is read into, whichever syntax carries it. ``from_document`` builds it from an
issued document; ``parse`` reads untrusted XML with DTDs, entities and external references
refused."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from xml.etree.ElementTree import Element, ParseError

from celerp.services.money import allocate_pro_rata, money_net, money_total, round_money, round_places, to_decimal, to_float
from celerp.tax_regimes import SELF_ASSESSED

CUSTOMIZATION = "urn:cen.eu:en16931:2017"
INVOICE, CREDIT_NOTE = "380", "381"
# The document types sent as an e-invoice, with their invoice type code (BT-3).
TYPE_CODES = {"invoice": INVOICE, "credit_note": CREDIT_NOTE}
# A received file larger than this is refused before it is parsed.
MAX_BYTES = 5 * 1024 * 1024
ZERO = Decimal(0)
# A tax-inclusive line's net price (BT-146) is carried to this many places.
_PRICE_PLACES = 6

# A tax snapshot's category as its VAT category code (UNCL 5305, BT-151).
_CATEGORY_CODES = {"standard": "S", "reduced": "S", "zero": "Z", "exempt": "E", "out_of_scope": "O",
                   "reverse_charge": "AE", "self_assessed_import": "K"}
# Why a group is charged no tax, as its code (BT-121, VATEX): BR-AE-10, BR-O-10, BR-IC-10. An
# exempt group says it in the words of its tax code (BT-120, from_document).
EXEMPTION_CODES = {"AE": "VATEX-EU-AE", "O": "VATEX-EU-O", "K": "VATEX-EU-IC"}
# The payment terms (BT-20) of an amount due with neither a due date nor terms (BR-CO-25).
_NO_DUE_DATE = "No due date stated"
# The VAT category codes a document can book: a received file stating any other is refused.
_BOOKABLE = frozenset(_CATEGORY_CODES.values())


def categories_of(code: str) -> frozenset[str]:
    """The tax categories a VAT category code (BT-151, a received tax's ``code``) stands for:
    none for a code Celerp has no category for."""
    return frozenset(name for name, held in _CATEGORY_CODES.items() if held == code)


class Unreadable(ValueError):
    """A file that is not a readable EN 16931 invoice. ``refusal`` is the reason as a catalog
    message (exchange.unreadable.<key>), read in each reader's language; the exception's text is
    its English, naming the term or the reason."""

    def __init__(self, key: str, /, **params):
        from celerp.accounting_roles import catalog_refusal

        self.refusal = catalog_refusal(f"exchange.unreadable.{key}", **params)
        super().__init__(self.refusal["message"])


class _GroupTaxOverUnit(Unreadable):
    """A VAT group whose tax is a whole currency unit or more from the rate of its taxable amount
    (BR-CO-17), which only taxes rounded line by line over many lines reach."""


class _Unstated(ValueError):
    """What from_document cannot state (``key`` and ``params`` of an exchange.<key> message), before
    exported names the document it belongs to."""

    def __init__(self, key: str, /, **params):
        self.key, self.params = key, params
        super().__init__(key)


class Unexportable(ValueError):
    """An issued document EN 16931 cannot state: ``detail`` is the catalog message exchange.<key>
    with ``params``, linking to the document ``doc_id``, read in each reader's language."""

    def __init__(self, key: str, /, doc_id: str, **params):
        from celerp.accounting_roles import catalog_refusal

        self.key, self.params = key, {"doc_id": doc_id, **params}
        self.detail = catalog_refusal(f"exchange.{key}", doc_id=doc_id, **params)
        super().__init__(key)


def _what(key: str, **params) -> dict:
    """The computed side of a total that does not add up, as a nested catalog message."""
    from celerp.accounting_roles import catalog_refusal

    return catalog_refusal(f"exchange.unreadable.what.{key}", **params)


@dataclass(frozen=True)
class Party:
    name: str  # BT-27 / BT-44
    tax_id: str | None = None  # BT-31 / BT-48
    line1: str = ""  # BT-35 / BT-50
    line2: str = ""  # BT-36 / BT-51
    city: str = ""  # BT-37 / BT-52
    postal_code: str = ""  # BT-38 / BT-53
    state: str = ""  # BT-39 / BT-54
    country: str = ""  # BT-40 / BT-55, ISO 3166-1 alpha-2
    plain_id: str | None = None  # BT-29, a seller's number of no tax type, when it has no tax_id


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
    reason: str = ""  # BT-120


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
    payment_terms: str | None = None  # BT-20
    allowance_total: Decimal = ZERO  # BT-107
    charge_total: Decimal = ZERO  # BT-108
    prepaid: Decimal = ZERO  # BT-113
    rounding: Decimal = ZERO  # BT-114
    allowances: tuple[AllowanceCharge, ...] = ()  # BG-20 and BG-21
    customization: str = CUSTOMIZATION  # BT-24


def _category(tax: dict, received: bool = False) -> str:
    """The VAT category code a tax snapshot books under: its company code's category (standard
    when it states none). On a ``received`` document a tax no company code charges states the
    category of the supplier's file as its ``code`` (to_document), and that is the one it holds."""
    if received and not tax.get("code_id") and not tax.get("category"):
        return str(tax.get("code") or "")
    return _CATEGORY_CODES.get(tax.get("category") or "standard", "S")


def _vat(taxes, taxable: Decimal, money, untaxed: str = "Z", line: int | None = None,
         received: bool = False) -> tuple[str, Decimal, Decimal, Decimal]:
    """A line's VAT group from its tax snapshots: category, rate, charged amount and the share of
    its amount the rate applies to (tax_share). Every charged tax counts, withholding aside: their
    rates and amounts add up into one group, as EN 16931 gives a line one VAT category and rate. A
    self-assessed tax is not charged, so a line with only such taxes has rate and amount 0 in its
    category; with no tax at all the category is ``untaxed`` at 0%. Charged taxes with a rate in
    two categories or on two shares of the amount are no single group, and several taxes are one
    rate only when their summed rate of ``taxable`` (its share, rounded by ``money``) is exactly
    their summed amount, as the file would otherwise state a rate no tax charged (taxes rounded
    one by one, or one compounding on another): _Unstated naming the ``line`` (the shipping when
    None). Each tax's category is _category (``received`` as there)."""
    from celerp.localization.taxcodes import tax_share
    from celerp.tax_regimes import charged, tax_entries

    taxes = [tx for tx in tax_entries(taxes) if tx.get("category") not in ("withholding", "perception")]
    if not taxes:
        return untaxed, ZERO, ZERO, Decimal(1)
    code = lambda tx: _category(tx, received)  # noqa: E731
    billed = [tx for tx in taxes if charged(tx)]
    if not billed:
        return code(taxes[0]), ZERO, ZERO, Decimal(1)
    rated = [tx for tx in billed if to_decimal(tx.get("rate") or 0)] or billed[:1]
    groups = {(code(tx), tax_share(tx.get("base_fraction"))) for tx in rated}
    if len(groups) > 1:
        raise _Unstated("err_shipping_taxes") if line is None else _Unstated("err_line_taxes", line=line)
    (category, share), = groups
    rate = sum((to_decimal(tx.get("rate") or 0) for tx in billed), ZERO)
    tax = money_total(to_decimal(tx.get("amount") or 0) for tx in billed)
    if len(rated) > 1 and money(money(taxable * share) * rate / _HUNDRED) != tax:
        raise _Unstated("err_shipping_rate") if line is None else _Unstated("err_line_rate", line=line)
    return category, rate, tax, share


def _taxed_part(amount: Decimal, fraction: Decimal, currency: str) -> Decimal:
    """The part of ``amount`` a tax's rate applies to (its base ``fraction``, tax_share), shared
    from the rest by the one allocation, so the two parts always add up to the amount."""
    return allocate_pro_rata(amount, [fraction, 1 - fraction], currency)[0]


def _part_unit_price(price: Decimal, part_net: Decimal, amount: Decimal) -> Decimal:
    """A line's unit price (BT-146) rescaled to the part of the line whose net is ``part_net``, out
    of the line's ``amount``: the whole line keeps its own price."""
    if not amount or part_net == amount:
        return price
    return round_places(price * part_net / amount, _PRICE_PLACES)


def _fitted(taxed: Decimal, base: Decimal, rate: Decimal, tax: Decimal, money) -> Decimal:
    """The taxed share of ``base`` (``taxed``, its fraction rounded) as stated in the file: when its
    rate rounds to another cent than the stored tax, the base whose rate gives that tax, so a reader
    recomputing each group's tax from its base gets the stored one back."""
    if not rate or money(taxed * rate / _HUNDRED) == tax:
        return taxed
    fitted = money(tax * _HUNDRED / rate)
    return fitted if ZERO <= fitted <= base else taxed


def allowance_reason(charge: bool, of_document: bool) -> str:
    """Why an allowance or charge is made, as its code (UNTDID 5189, 7161), which BR-33, BR-38,
    BR-42 and BR-44 require: an allowance is a discount and a document's charge its shipping
    (from_document); a line's charge has no cause of its own (mutually defined)."""
    if not charge:
        return "95"
    return "FC" if of_document else "ZZZ"


def outside_vat(invoice: Invoice) -> bool:
    """Whether ``invoice`` is out of the scope of VAT (O), so it states no VAT identifier (BR-O-02
    to BR-O-04): the writers give each party's number as its plain identifier (BT-29, BT-46)."""
    return any(s.category == "O" for s in invoice.tax_subtotals)


def missing_numbers(invoice: Invoice) -> list[str]:
    """The tax numbers a receiver needs that ``invoice`` does not state: the seller's, which every
    VAT category but O asks for (BR-S-02 and its siblings) and which a plain identifier replaces
    only outside VAT (BR-CO-26), and the buyer's under reverse charge (BR-AE-02) and on a supply to
    another EU country (BR-IC-02)."""
    categories = {s.category for s in invoice.tax_subtotals}
    seller = invoice.seller.tax_id or (invoice.seller.plain_id if categories <= {"O"} else None)
    return [*(["seller_tax_id"] if not seller else []),
            *(["buyer_tax_id"] if categories & {"AE", "K"} and not invoice.buyer.tax_id else [])]


def mixes_out_of_scope(invoice: Invoice) -> bool:
    """Whether ``invoice`` states an out-of-scope (O) VAT group beside another group, which
    EN 16931 does not allow (BR-O-11). Export refuses such an invoice; a received one is still
    read and booked group by group, since the receiver cannot correct the sender's file."""
    categories = {s.category for s in invoice.tax_subtotals}
    return "O" in categories and len(categories) > 1


def exported(doc: dict, doc_id: str) -> Invoice:
    """The EN 16931 invoice the document ``doc_id`` is sent as (from_document), or Unexportable
    naming it when EN 16931 cannot state it: a line or the shipping whose taxes are no single VAT
    group or no single rate, an out-of-scope group beside another (BR-O-11), a breakdown that does not add up to
    the document's tax (BR-CO-14), line taxes rounded one by one that leave a group a whole currency unit
    from its rate (BR-CO-17), a term every file states that the document lacks (its customer, the
    company's name, its number or issue date: _UNSTATED), the country of the company's or the
    customer's address (BR-09, BR-11; a received file without one is still read), or any other rule our own import checks
    (check), as a file our
    own import refuses is never sent: the invoice is held to our import's own check of the
    document it would book (routes_share.einvoice_document) before it is returned."""
    from celerp_docs.routes_share import einvoice_document

    try:
        invoice = from_document(doc)
    except _Unstated as exc:
        raise Unexportable(exc.key, doc_id=doc_id, **exc.params) from exc
    if mixes_out_of_scope(invoice):
        raise Unexportable("err_out_of_scope_mixed", doc_id=doc_id)
    try:
        _close("BT-110", invoice.tax_total, money_total(sub.tax for sub in invoice.tax_subtotals), ZERO,
               _what("breakdown"))
        check(invoice)
        einvoice_document(invoice)
    except _GroupTaxOverUnit as exc:
        raise Unexportable("err_group_tax_rounding", doc_id=doc_id) from exc
    except Unreadable as exc:
        if exc.refusal["message_key"] == "exchange.unreadable.missing" and exc.refusal["params"]["term"] in _UNSTATED:
            raise Unexportable(_UNSTATED[exc.refusal["params"]["term"]], doc_id=doc_id) from exc
        raise Unexportable("err_unexportable", doc_id=doc_id, reason=exc.refusal) from exc
    for party, key in ((invoice.seller, "err_no_seller_country"), (invoice.buyer, "err_no_buyer_country")):
        if not party.country:
            raise Unexportable(key, doc_id=doc_id)
    return invoice


# A mandatory term (mandatory) an issued document can leave empty, as the message naming what
# the user adds: the others are always written (from_document).
_UNSTATED = {"BT-1": "err_no_number", "BT-2": "err_no_issue_date", "BT-27": "err_no_seller",
             "BT-44": "err_no_customer"}


def _discount_shares(discount: Decimal, items: list, gross: list[Decimal], currency: str) -> list[Decimal]:
    """Each line's share of the header discount, the spread the export states for each VAT group
    (a received document holds its allowances as lines in the groups its file states, to_document): the line's
    amount less the base its taxes take (discounted_line_amounts, rounded as a tax rounds it, so a
    line that takes money off takes a share below 0), then what those roundings leave of the
    discount over the VAT groups by what their lines add up to, and each group's part over its
    lines that add money, so the shares add up to the discount and a group whose lines carry it
    takes its part however the bases round; a line with no tax is in the zero-rated group."""
    from celerp_docs.doc_money import discounted_line_amounts
    from celerp.tax_regimes import tax_entries

    groups: dict[tuple[str, Decimal], list[int]] = {}
    for n, li in enumerate(items):
        taxes = tax_entries(li.get("taxes"))
        key = (_category(taxes[0]), to_decimal(taxes[0].get("rate") or 0)) if taxes else ("Z", ZERO)
        groups.setdefault(key, []).append(n)
    weights = [max(money_total(gross[n] for n in lines), ZERO) for lines in groups.values()]
    shares = [ZERO] * len(items)
    if discount <= 0 or not any(weights):
        return shares
    based = discounted_line_amounts(items, discount, currency)
    for lines in groups.values():
        for n in lines:
            shares[n] = money_net(gross[n], round_money(based[n], currency))
    rest = money_net(discount, money_total(shares))
    for lines, weight, part in zip(groups.values(), weights, allocate_pro_rata(rest, weights, currency), strict=True):
        if weight:
            for n, extra in zip(lines, allocate_pro_rata(part, [max(gross[n], ZERO) for n in lines], currency), strict=True):
                shares[n] = money_total((shares[n], extra))
    return shares


def _payment_terms(doc: dict, due_date: str | None, total: Decimal, prepaid: Decimal, currency: str) -> str | None:
    """The payment terms (BT-20): the tax withheld on the document and what it leaves to pay, in
    the document's language, as EN 16931 has no term for it and the amount due (BT-115) is the
    full one; and for an amount due without a due date (BR-CO-25) the document's own terms, else
    that no due date is stated."""
    from celerp.output.layout import withheld_amounts
    from ui.i18n import t

    terms = []
    if not due_date and total > prepaid:
        terms.append(str(doc.get("payment_terms") or _NO_DUE_DATE))
    if held := withheld_amounts(doc, total, currency):
        lang = doc.get("document_language")
        terms += [f"{t(key, lang=lang)}: {number(amount)} {currency}" for key, amount in (
            ("documents.withheld", held["withheld"]), ("documents.amount_payable", held["payable"] - prepaid))]
    return ". ".join(terms) or None


def from_document(doc: dict, *, received: bool = False) -> Invoice:
    """The EN 16931 invoice of an issued invoice or credit note (``doc`` prepared by
    prepare_document_output): its lines with their VAT category, the header discount and the
    shipping as document allowances and charge, the tax per category and rate, and the stored
    totals. The amounts follow the document's own tax (document_money): the header discount is
    spread over the lines as their taxes take it (_discount_shares), so each VAT group takes its
    share as its own allowance, and a
    tax-inclusive line is exported net of the taxes its price holds (BT-131 and BT-146 are net,
    BG-20 net of the tax the discount takes off). A tax whose rate applies to a share of the
    amount (base_fraction) splits its line: that share at the tax's rate, the rest a line of its
    own with no tax, so each group's tax is its rate of its taxable amount (BR-S-08); the share is
    the base whose rate gives the stored tax (_fitted). A self-assessed tax held on the document
    itself (doc_taxes) states the category of every line and of the shipping as one on their own
    taxes does; a tax the document charges there belongs to no line, so the breakdown does not add
    up to the document's tax and ``exported`` refuses the file. What is paid on the document
    (BT-113) comes off the amount due (BT-115). A line with a price below 0 states its quantity
    below 0 instead (BR-27). ``received`` reads a received document's groups back as the supplier's
    file states them (_category), for check_recomputed."""
    from celerp.localization.taxcodes import net_of_included
    from celerp.services.doc_balance import doc_tax, doc_value
    from celerp.services.money import document_line_amount, round_money
    from celerp.tax_regimes import charged, doc_tax_lists, tax_entries

    currency = doc.get("currency") or "USD"

    def money(value) -> Decimal:
        return round_money(to_decimal(value or 0), currency)

    items = [li for li in doc.get("line_items") or [] if isinstance(li, dict)]
    self_assessed = [tx for tx in tax_entries(doc.get("doc_taxes")) if not charged(tx)]
    gross = [money(document_line_amount(li, currency) or 0) for li in items]
    discount = money(doc.get("discount_amount"))
    shares = _discount_shares(discount, items, gross, currency)
    lines, groups, allowed = [], {}, {}
    for n, (li, amount, share) in enumerate(zip(items, gross, shares), 1):
        quantity, price = to_decimal(li.get("quantity") or 0), to_decimal(li.get("unit_price") or 0)
        if price < 0:
            quantity, price = -quantity, -price
        net, taxable = amount, amount - share
        included = [tx for tx in tax_entries(li.get("taxes")) if tx.get("inclusive")]
        if included:
            # The price holds its charged taxes: the line's net is its gross less what they would
            # charge on it, and its taxable share is the discounted gross less what they did charge.
            net = net_of_included(amount, included, currency)
            taxable = money_net(taxable, money_total(to_decimal(tx.get("amount") or 0) for tx in included if charged(tx)))
        category, rate, tax, fraction = _vat([*tax_entries(li.get("taxes")), *self_assessed], taxable, money, line=n,
                                             received=received)
        parts = [(category, rate, tax, net, taxable)]
        if fraction != 1:
            taxed_net, taxed = _taxed_part(net, fraction, currency), _taxed_part(taxable, fraction, currency)
            fitted = _fitted(taxed, taxable, rate, tax, money)
            taxed_net, taxed = taxed_net + fitted - taxed, fitted
            parts = [(category, rate, tax, taxed_net, taxed), ("Z", ZERO, ZERO, net - taxed_net, taxable - taxed)]
        name = str(li.get("description") or li.get("name") or "")
        for k, (part_category, part_rate, part_tax, part_net, part_taxable) in enumerate(parts):
            part_price = _part_unit_price(price, part_net, amount)
            allowance = money(quantity * part_price) - part_net
            if allowance < 0 and quantity < 0:
                # A discount on a line that takes money off is no allowance: the price is net of it.
                part_price, allowance = round_places(part_net / quantity, _PRICE_PLACES), ZERO
            lines.append(Line(f"{n}.{k}" if k else str(n), quantity, part_net, name, part_category, part_rate,
                              part_price, allowance=allowance if allowance > 0 else None))
            group = groups.setdefault((part_category, part_rate), [ZERO, ZERO])
            group[0] = money_total((group[0], part_taxable))
            group[1] = money_total((group[1], part_tax))
            allowed[(part_category, part_rate)] = allowed.get((part_category, part_rate), ZERO) + part_net - part_taxable
    allowances = [AllowanceCharge(False, amount, *key) for key, amount in allowed.items() if amount > 0]
    shipping = money(doc.get("shipping"))
    if shipping:
        # Untaxed shipping is a Z 0% group, or joins the O group when every line is out of
        # scope, as an invoice with an O group has no other (BR-O-11).
        out_of_scope = bool(groups) and all(c == "O" for c, _ in groups)
        category, rate, tax, fraction = _vat([*tax_entries(doc.get("shipping_taxes")), *self_assessed], shipping,
                                            money, "O" if out_of_scope else "Z", received=received)
        key = (category, rate)
        # As on a line, only a tax on a share of the shipping is fitted to its stored amount: a tax
        # on the whole shipping keeps it whole at its rate (a received group tax it takes part of).
        taxed = shipping if fraction == 1 else _fitted(_taxed_part(shipping, fraction, currency), shipping, rate,
                                                       tax, money)
        for part_key, part, part_tax in ((key, taxed, tax), (("Z", ZERO), shipping - taxed, ZERO)):
            if part:
                allowances.append(AllowanceCharge(True, part, *part_key))
                group = groups.setdefault(part_key, [ZERO, ZERO])
                group[0] = money_total((group[0], part))
                group[1] = money_total((group[1], part_tax))
    discount = money_total(a.amount for a in allowances if not a.charge)
    line_total = money_total(line.net for line in lines)
    tax_exclusive = line_total - discount + shipping
    tax_total = money(doc_tax(doc))
    stored = doc_value(doc, "total")
    total = tax_exclusive + tax_total if stored in (None, "") else money(stored)
    type_code = TYPE_CODES[doc["doc_type"]]
    seller_id, plain_id = doc.get("company_tax_id") or None, doc.get("company_plain_id") or None
    prepaid = money(doc.get("amount_paid"))
    due_date = (str(doc.get("due_date"))[:10] if doc.get("due_date") else None) if type_code == INVOICE else None
    exempt = ", ".join(dict.fromkeys(str(tx.get("code") or "") for taxes in doc_tax_lists(doc)
                                     for tx in tax_entries(taxes) if tx.get("category") == "exempt"))
    return Invoice(
        number=str(doc.get("ref_id") or doc.get("doc_number") or ""),
        issue_date=str(doc.get("issue_date") or "")[:10], type_code=type_code, currency=currency,
        seller=Party(str(doc.get("company_name") or ""), seller_id, **(doc.get("company_postal") or {}),
                     plain_id=plain_id if not seller_id and plain_id and _readable_id(plain_id) else None),
        buyer=Party(str(doc.get("contact_company_name") or doc.get("contact_name") or ""),
                    doc.get("contact_tax_id") or None, **(doc.get("contact_postal") or {})),
        lines=tuple(lines),
        tax_subtotals=tuple(TaxSubtotal(category, rate, money(taxable), money(tax),
                                        exempt if category == "E" else "")
                            for (category, rate), (taxable, tax) in groups.items()),
        line_total=line_total, tax_exclusive=tax_exclusive, tax_total=tax_total, total=total,
        prepaid=prepaid, payable=total - prepaid, due_date=due_date,
        payment_terms=_payment_terms(doc, due_date, total, prepaid, currency),
        allowance_total=discount, charge_total=shipping, allowances=tuple(allowances))


def parse(data: bytes) -> Element:
    """The root element of untrusted XML: over MAX_BYTES, a DTD, an entity, an external
    reference or malformed XML raise Unreadable."""
    from defusedxml import DefusedXmlException
    from defusedxml.ElementTree import fromstring

    if len(data) > MAX_BYTES:
        raise Unreadable("too_large", mb=MAX_BYTES // (1024 * 1024))
    try:
        return fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise Unreadable("dtd") from None
    except ParseError:
        raise Unreadable("not_xml") from None


def occurrences(amounts) -> Decimal | None:
    """A repeatable amount read as all its occurrences (a line's allowances BG-27, or its
    charges BG-28): their sum, None when the file states none."""
    amounts = list(amounts)
    return money_total(amounts) if amounts else None


_XSD_BOOLEAN = {"true": True, "1": True, "false": False, "0": False}


def indicator(text: str | None, term: str) -> bool:
    """A received xsd:boolean (an allowance or charge's ChargeIndicator): "true" or "1", "false"
    or "0"; one that is missing or any other value raises Unreadable naming ``term``."""
    if text is None or text == "":
        raise Unreadable("missing", term=term)
    if text not in _XSD_BOOLEAN:
        raise Unreadable("not_indicator", term=term, value=text[:20])
    return _XSD_BOOLEAN[text]


def qualified(elements: list, chosen):
    """Of the occurrences of an element EN 16931 tells apart by a qualifier, the one ``chosen``
    names whatever their order (the tax total in the document currency, BT-110, beside the one
    in the tax currency, BT-111; a party's VAT identifier, BT-31 or BT-48, beside its tax
    registration, BT-32); the first when none is so qualified, None when there is none."""
    return next((e for e in elements if chosen(e)), elements[0] if elements else None)


def amount(text: str | None, term: str) -> Decimal:
    """A received amount or quantity; one that is missing or not a number raises Unreadable
    naming its term, and so does one past the money limit (within_money_limit)."""
    from celerp.schemas.numbers import within_money_limit

    try:
        value = to_decimal(text) if text else None
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite():
        raise Unreadable("not_number", term=term)
    if not within_money_limit(value):
        raise Unreadable("past_money_limit", term=term)
    return value


def _readable_id(value: str) -> bool:
    """Whether our import takes ``value`` as a seller's number: one short line of text."""
    return len(value) <= _MAX_SELLER_ID and all(ord(c) >= 32 for c in value)


def number(value: Decimal) -> str:
    """A decimal as XML text, without an exponent."""
    return format(value, "f")


# Received files: the V7 term rules, then the document the file books as.

_MAX_NUMBER, _MAX_PARTY, _MAX_SELLER_ID, _MAX_LINE_NAME, _MAX_CATEGORY = 64, 500, 100, 2000, 16
_HUNDRED = Decimal(100)
_CENT = Decimal("0.01")  # BR-CO-17 is validated on the rate rounded to two decimals, whatever the currency


def _iso_date(value: str | None, term: str) -> None:
    from datetime import date

    try:
        date.fromisoformat(value or "")
    except ValueError:
        raise Unreadable("not_date", term=term) from None
    if len(value or "") != 10:
        raise Unreadable("not_date", term=term)


def _close(term: str, stated: Decimal, computed: Decimal, tolerance: Decimal, what: dict) -> None:
    if abs(stated - computed) > tolerance:
        raise Unreadable("mismatch", term=term, stated=number(stated), what=what, computed=number(computed))


def mandatory(invoice: Invoice) -> Invoice:
    """``invoice`` when every term EN 16931 makes mandatory as text is stated: the number (BT-1),
    issue date (BT-2), type code (BT-3), currency (BT-5), seller's and buyer's names (BT-27,
    BT-44), and each line's id and VAT category (BT-126, BT-151) and each group's category
    (BT-118). One that is absent or blank raises Unreadable naming it. The one rule of which
    terms a file must state: both readers apply it to the invoice they read and check() to every
    invoice, so an export is refused exactly when our own import would refuse its file."""
    terms = [("BT-1", invoice.number), ("BT-2", invoice.issue_date), ("BT-3", invoice.type_code),
             ("BT-5", invoice.currency), ("BT-27", invoice.seller.name), ("BT-44", invoice.buyer.name)]
    for line in invoice.lines:
        terms += [("BT-126", line.id), ("BT-151", line.category)]
    terms += [("BT-118", sub.category) for sub in invoice.tax_subtotals]
    for term, value in terms:
        if not (value or "").strip():
            raise Unreadable("missing", term=term)
    return invoice


def check(invoice: Invoice) -> None:
    """The V7 rules of a received invoice's terms, each failure raising Unreadable naming the
    term: the mandatory terms (mandatory), field lengths and formats, the type code, the currency, every line's amount, and the
    document totals (BG-22) and tax breakdown (BG-23) against the lines, within one minor unit
    per line, and the amount due (BT-115) exactly BT-112 - BT-113 + BT-114, as all three are the
    file's own and nothing is recomputed from them. A group's tax (BT-117) is its rate of its taxable amount within one minor unit for
    each line, allowance and charge of the group, as a sender may round the tax of each on its
    own, and always under one whole currency unit from that rate rounded to two decimals (the
    slack BR-CO-17 is validated with). A VAT category (BT-151, BT-95, BT-102, BT-118) other than
    the ones a document books (_CATEGORY_CODES) is refused naming it: nothing is booked under
    another category in its place. A self-assessed category (reverse charge, import) is the
    buyer's to assess, so a rate on it (BR-AE-05, BR-AE-06, BR-AE-08) is refused naming the
    term: tax the file states under it is never read as tax the supplier charged."""
    from celerp.services.currencies import CURRENCY_CODES
    from celerp.services.money import currency_dp

    mandatory(invoice)
    if len(invoice.number) > _MAX_NUMBER:
        raise Unreadable("too_long", term="BT-1", max=_MAX_NUMBER)
    _iso_date(invoice.issue_date, "BT-2")
    if invoice.due_date is not None:
        _iso_date(invoice.due_date, "BT-9")
    if invoice.type_code not in (INVOICE, CREDIT_NOTE):
        raise Unreadable("type_code", code=invoice.type_code)
    if invoice.currency not in CURRENCY_CODES:
        raise Unreadable("currency", currency=invoice.currency)
    for term, party in (("BT-27", invoice.seller), ("BT-44", invoice.buyer)):
        if len(party.name) > _MAX_PARTY:
            raise Unreadable("too_long", term=term, max=_MAX_PARTY)
    seller_id = invoice.seller.tax_id
    if seller_id is not None and not _readable_id(seller_id):
        raise Unreadable("seller_id", max=_MAX_SELLER_ID)
    stated = [("BT-151", line.category, "BT-152", line.rate) for line in invoice.lines]
    stated += [("BT-102", a.category, "BT-103", a.rate) if a.charge else ("BT-95", a.category, "BT-96", a.rate)
               for a in invoice.allowances]
    stated += [("BT-118", sub.category, "BT-119", sub.rate) for sub in invoice.tax_subtotals]
    for term, category, rate_term, rate in stated:
        if category not in _BOOKABLE:
            raise Unreadable("category", term=term, category=category[:_MAX_CATEGORY])
        if rate and categories_of(category) & set(SELF_ASSESSED):
            raise Unreadable("self_assessed_rate", term=rate_term, category=category, rate=number(rate))

    unit = Decimal(1).scaleb(-currency_dp(invoice.currency))
    taxable: dict[tuple[str, Decimal], Decimal] = {}
    amounts: dict[tuple[str, Decimal], int] = {}
    for line in invoice.lines:
        if len(line.name) > _MAX_LINE_NAME:
            raise Unreadable("line_too_long", term="BT-153", line=line.id, max=_MAX_LINE_NAME)
        if not ZERO <= line.rate <= _HUNDRED:
            raise Unreadable("line_rate", line=line.id, rate=number(line.rate))
        if line.charge:
            raise Unreadable("line_charge", line=line.id)
        if line.base_quantity <= 0:
            raise Unreadable("line_base_quantity", line=line.id)
        _close("BT-131", line.net, line.quantity * line.price / line.base_quantity - (line.allowance or ZERO),
               unit, _what("line_price", line=line.id))
        key = (line.category, line.rate)
        taxable[key] = taxable.get(key, ZERO) + line.net
        amounts[key] = amounts.get(key, 0) + 1
    tolerance = unit * len(invoice.lines)
    allowances = money_total(a.amount for a in invoice.allowances if not a.charge)
    charges = money_total(a.amount for a in invoice.allowances if a.charge)
    for a in invoice.allowances:
        key = (a.category, a.rate)
        taxable[key] = taxable.get(key, ZERO) + (a.amount if a.charge else -a.amount)
        amounts[key] = amounts.get(key, 0) + 1
    _close("BT-106", invoice.line_total, money_total(line.net for line in invoice.lines), tolerance,
           _what("lines"))
    _close("BT-107", invoice.allowance_total, allowances, tolerance, _what("allowances"))
    _close("BT-108", invoice.charge_total, charges, tolerance, _what("charges"))
    _close("BT-109", invoice.tax_exclusive, invoice.line_total - invoice.allowance_total + invoice.charge_total,
           tolerance, _what("formula", formula="BT-106 - BT-107 + BT-108"))
    for sub in invoice.tax_subtotals:
        _close("BT-116", sub.taxable, taxable.get((sub.category, sub.rate), ZERO), tolerance,
               _what("category", category=sub.category, rate=number(sub.rate)))
        at_rate, what = sub.taxable * sub.rate / _HUNDRED, _what("rate_of_taxable", rate=number(sub.rate))
        _close("BT-117", sub.tax, at_rate, unit * max(amounts.get((sub.category, sub.rate), 0), 1), what)
        rounded = at_rate.quantize(_CENT, ROUND_HALF_UP)
        if abs(sub.tax - rounded) >= 1:
            raise _GroupTaxOverUnit("mismatch", term="BT-117", stated=number(sub.tax), what=what,
                                    computed=number(rounded))
    _close("BT-110", invoice.tax_total, money_total(sub.tax for sub in invoice.tax_subtotals), tolerance,
           _what("breakdown"))
    _close("BT-112", invoice.total, invoice.tax_exclusive + invoice.tax_total, tolerance, _what("formula", formula="BT-109 + BT-110"))
    _close("BT-115", invoice.payable, invoice.total - invoice.prepaid + invoice.rounding, ZERO,
           _what("formula", formula="BT-112 - BT-113 + BT-114"))


def _groups(subtotals) -> dict[tuple[str, Decimal], list[Decimal]]:
    """The VAT groups' taxable amount and tax summed per (category, rate)."""
    out: dict[tuple[str, Decimal], list[Decimal]] = {}
    for sub in subtotals:
        group = out.setdefault((sub.category, sub.rate), [ZERO, ZERO])
        group[0] = money_total((group[0], sub.taxable))
        group[1] = money_total((group[1], sub.tax))
    return out


def stated_tax(invoice: Invoice) -> dict[Decimal, Decimal]:
    """The tax (BT-117) the invoice states for each rate, over its groups (_groups). Once
    check_recomputed has accepted it, the received document keeps it (an inclusive price's tax
    can be a cent off its rate on the net, and the issuer's figure is the one charged); above 0%
    a document books only category S, so a rate is one group."""
    out: dict[Decimal, Decimal] = {}
    for (_, rate), (_, tax) in _groups(invoice.tax_subtotals).items():
        out[rate] = money_total((out.get(rate, ZERO), tax))
    return out


# The name of the line a received payable rounding amount (BT-114) is booked as, in the words
# EN 16931 gives the term.
ROUNDING_LINE = "Rounding amount"
# The name of the line each received document allowance (BG-20) is booked as, likewise.
ALLOWANCE_LINE = "Document level allowance"


def _spread(allowances, charge: bool) -> dict[tuple[str, Decimal], Decimal]:
    """The document allowances (or with ``charge`` the charges) summed per (category, rate)."""
    out: dict[tuple[str, Decimal], Decimal] = {}
    for a in allowances:
        if a.charge == charge and a.amount:
            out[(a.category, a.rate)] = money_total((out.get((a.category, a.rate), ZERO), a.amount))
    return out


def check_recomputed(invoice: Invoice, document: dict, *, booked: bool = False) -> None:
    """The invoice against the document recomputed from it locally (to_document, then its money
    recomputed, read back as received: from_document), each VAT group keyed by its category and
    rate, so no group is booked under another category or rate; Unreadable naming the term
    otherwise. First each group's document allowances (BG-20) must be the document's allowance
    lines in that group (to_document puts them right after the file's lines, in the file's order)
    and its charges (BG-21) the shipping's part in that group, to the cent: an amount booked in
    another group moves taxable amount from one category or rate to another. Then each group's taxable amount (BT-116), within one
    minor unit per line (the pro rata rounding) when the group is on both sides and exactly when
    it is on one only, and its tax (BT-117), then the tax (BT-110) and total (BT-112). A payable
    rounding amount (BT-114) is booked as a line with no tax (to_document), which the invoice's own
    amounts do not hold: it comes off the zero-rated taxable amount and the total before they are
    compared, that group being on both sides.

    ``booked`` holds the document the import files, its stated nets and tax bound, to the file
    exactly: each line's net (BT-131), each group's tax (BT-117), the taxable amounts over all
    groups (BT-109), the tax (BT-110) and the total (BT-112). A group's taxable amount (BT-116), both
    as read back and as the bases its stored tax entries record over every tax list the document
    holds (doc_tax_holders, the figure a tax return reads; a shipping share no entry covers as its
    charge), keeps the tolerance."""
    from celerp.services.money import currency_dp
    from celerp.tax_regimes import doc_tax_holders, tax_entries

    tolerance = Decimal(1).scaleb(-currency_dp(invoice.currency)) * len(invoice.lines)
    exact = ZERO if booked else tolerance
    recomputed = from_document(document, received=True)
    if booked:
        for line, net in zip(invoice.lines, (line.net for line in recomputed.lines), strict=False):
            _close("BT-131", line.net, net, ZERO, _what("line_net", line=line.id))
    first = len(invoice.lines)
    entries = recomputed.lines[first:first + sum(1 for a in invoice.allowances if not a.charge)]
    held = (*recomputed.allowances, *(AllowanceCharge(False, -line.net, line.category, line.rate) for line in entries))
    for charge, term in ((False, "BG-20"), (True, "BG-21")):
        stated_spread, booked_spread = _spread(invoice.allowances, charge), _spread(held, charge)
        for category, rate in sorted(stated_spread.keys() | booked_spread.keys()):
            stated_amount = stated_spread.get((category, rate), ZERO)
            booked_amount = booked_spread.get((category, rate), ZERO)
            if stated_amount != booked_amount:
                raise Unreadable("mismatch", term=term, stated=number(stated_amount), computed=number(booked_amount),
                                 what=_what("spread", category=category, rate=number(rate)))
    stated, booked_groups = _groups(invoice.tax_subtotals), _groups(recomputed.tax_subtotals)
    if invoice.rounding:
        # The rounding line is a zero-rated group on the document's side, so that group is on both.
        stated.setdefault(("Z", ZERO), [ZERO, ZERO])
        zero = booked_groups.setdefault(("Z", ZERO), [ZERO, ZERO])
        zero[0] = money_net(zero[0], invoice.rounding)
    for key in sorted(stated.keys() | booked_groups.keys()):
        (taxable, tax), (booked_taxable, booked_tax) = stated.get(key, (ZERO, ZERO)), booked_groups.get(key, (ZERO, ZERO))
        group = {"category": key[0], "rate": number(key[1])}
        both = key in stated and key in booked_groups
        _close("BT-116", taxable, booked_taxable, tolerance if both else ZERO, _what("category_amount", **group))
        _close("BT-117", tax, booked_tax, exact, _what("category_vat", **group))
    if booked:
        _close("BT-109", invoice.tax_exclusive, money_total(taxable for taxable, _ in booked_groups.values()), ZERO,
               _what("taxable"))
        bases: dict[tuple[str, Decimal], Decimal] = {}
        shipped: dict[tuple[str, Decimal], Decimal] = {}
        for holder, taxes in doc_tax_holders(document):
            for tax in tax_entries(taxes):
                key = (_category(tax, received=True), to_decimal(tax.get("rate") or 0))
                held = shipped if holder == "shipping_taxes" else bases
                held[key] = money_total((held.get(key, ZERO), to_decimal(tax.get("base") or 0)))
        # A shipping share no tax entry covers (the rest of a shipping taxed on a share) is held as
        # the charge the document reads back for its group.
        for key, charged in _spread(recomputed.allowances, True).items():
            shipped.setdefault(key, charged)
        for key, amount in shipped.items():
            bases[key] = money_total((bases.get(key, ZERO), amount))
        for (category, rate), (taxable, _) in sorted(stated.items()):
            _close("BT-116", taxable, bases.get((category, rate), ZERO), tolerance,
                   _what("category_amount", category=category, rate=number(rate)))
    _close("BT-110", invoice.tax_total, recomputed.tax_total, exact, _what("lines_vat"))
    _close("BT-112", invoice.total, recomputed.total - invoice.rounding, exact, _what("document"))


def _tax(category: str, rate: Decimal, base_fraction: Decimal | None = None) -> list[dict]:
    """The tax snapshot of a received VAT group: its rate, and the supplier's VAT category code
    as its ``code``, a 0% group too. It claims no category of its own: only a company tax code
    decides how a tax books (the purchase code a received tax is given, if one), and the
    supplier's category is the code check_recomputed reads the group back by (_category)."""
    share = {} if base_fraction is None else {"base_fraction": float(base_fraction)}
    return [{"code": category, "rate": float(rate), **share}]


def _printed_address(party: Party) -> str:
    """The party's address as one line, its country by name."""
    from celerp.tax_regimes import country_name

    parts = (party.line1, party.line2, party.city, party.state, party.postal_code,
             country_name(party.country, "en") if party.country else "")
    return ", ".join(part for part in parts if part)


def to_document(invoice: Invoice) -> dict:
    """The document a checked received invoice files as, in the shape a shared document has: the
    sender's view (an invoice or a credit note), the seller as the sending company, each line's
    price per one unit (BT-146 over BT-149), its net (BT-131) as the line amount and its allowance
    (BG-27) shown as the line discount, each document allowance (BG-20) as a line of its own after
    them (ALLOWANCE_LINE, below 0, in the VAT group the file states it in, so no spread of ours moves
    it to another group), the charges (BG-21) as the shipping, and the
    amount the seller states as paid (BT-113) as ``stated_paid``, and a payable rounding amount
    (BT-114) as a last line with no tax, so the document owes what the seller asks (BT-115). Each line and the shipping keep
    their VAT group (_tax), a 0% group too. The shipping takes the group of its
    charges; charges with no rate beside a rated one are its untaxed share (base_fraction), as
    from_document splits a shipping taxed on a share. Each line amount is the net the file states,
    never re-derived; the other amounts are recomputed from this by whoever stores it, and
    check_recomputed refuses a file whose groups the document cannot carry (charges in two groups
    besides a zero-rated untaxed share)."""
    lines = []
    for line in invoice.lines:
        price = line.price / line.base_quantity
        gross = line.quantity * price
        lines.append({
            "name": line.name, "quantity": float(line.quantity), "unit_price": to_float(price),
            "discount_pct": float(line.allowance / gross * _HUNDRED) if line.allowance and gross else 0.0,
            "line_total": to_float(line.net), "taxes": _tax(line.category, line.rate),
        })
    for a in invoice.allowances:
        if not a.charge:
            lines.append({"name": ALLOWANCE_LINE, "quantity": 1.0, "unit_price": -to_float(a.amount),
                          "discount_pct": 0.0, "line_total": -to_float(a.amount), "taxes": _tax(a.category, a.rate)})
    if invoice.rounding:
        lines.append({"name": ROUNDING_LINE, "quantity": 1.0, "unit_price": to_float(invoice.rounding),
                      "discount_pct": 0.0, "line_total": to_float(invoice.rounding), "taxes": []})
    charges: dict[tuple[str, Decimal], Decimal] = {}
    for a in invoice.allowances:
        if a.charge:
            charges[(a.category, a.rate)] = charges.get((a.category, a.rate), ZERO) + a.amount
    key = next((key for key in charges if key[1]), next(iter(charges), None))
    total = invoice.charge_total
    taxed = charges.get(key, ZERO)
    shipping_taxes = _tax(*key, taxed / total if key[1] and 0 < taxed < total else None) if key else []
    return {
        "doc_type": "credit_note" if invoice.type_code == CREDIT_NOTE else "invoice",
        "ref_id": invoice.number, "issue_date": invoice.issue_date, "due_date": invoice.due_date,
        "currency": invoice.currency, "company_name": invoice.seller.name,
        "company_tax_id": invoice.seller.tax_id, "company_address": _printed_address(invoice.seller), "contact_company_name": invoice.buyer.name,
        "line_items": lines, "discount_type": "flat", "discount": 0.0, "shipping": to_float(invoice.charge_total),
        "shipping_taxes": shipping_taxes,
        "stated_paid": to_float(invoice.prepaid),
    }
