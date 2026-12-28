# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Single document HTML renderer - the layout behind the Print button AND the
public share view.

Both surfaces render the same letterhead document from the same code so they
can never drift apart. The only per-surface differences are flags: the print
routes auto-trigger window.print(), and both surfaces pass the accept URL so
the footer carries the Import-into-Celerp link (print/PDF copies keep working
as an import entry point).

Also home to the currency/address display helpers this layout needs; the UI
re-exports them (ui.components.table) so there is one definition.
"""
from __future__ import annotations

from decimal import Decimal

from fasthtml.common import (
    A, Body, Div, Head, Html, Meta, P, Script, Span, Strong, Style,
    Table, Tbody, Td, Th, Thead, Title, Tr,
)

from celerp.output.branding import BRAND_TEXT as _BRAND_LABEL, brand_url as _brand_url
from celerp.output.document_context import prepare_document_output
from celerp.output.layout import doc_title, document_layout, legal_notes, printed
from celerp.services.doc_balance import doc_tax, doc_value, is_awaiting_payment, outstanding_balance
from celerp.services.line_measures import line_identifier as _line_identifier, measure_sublines, qty_label, shared_unit_total
from celerp.services.list_behavior import DEFAULT_LIST_TYPE, LIST_TYPES_WITHOUT_CUSTOMER, SUPPLIER_DOC_TYPES
from celerp.services.money import document_discount_amount, document_line_amount, money_display, money_text, to_decimal, to_float, money_total
from celerp.services.shipping import REASON_EXPORT_LABELS, SHIPPING_LIST_TYPE
from celerp.services.units import DEFAULT_UNITS, build_unit_map
from celerp.tax_regimes import country_name
from ui.components.encode import safe_url, to_markup
from ui.i18n import t

EMPTY = "--"

# Doc types that show pieces/weight measure sub-lines (the invoice layout).
INVOICE_LAYOUT_DOC_TYPES: frozenset[str] = frozenset({"invoice", "memo", "list"})
# What a list's contact is on paper; any other list type keeps "Bill To".
LIST_PARTY_LABEL_KEYS: dict[str, str] = {"quotation": "documents.party_quote_to"}

# The celerp.com page a recipient lands on to import a shared document. It is
# handed the share page's own address as `link`.
IMPORT_ACCEPT_URL = "https://www.celerp.com/accept"


def import_accept_url(page: str) -> str:
    """Accept URL carrying the share page address as `link`."""
    from urllib.parse import urlencode
    return f"{IMPORT_ACCEPT_URL}?{urlencode({'link': page})}"


# On a share page the address the recipient is actually reading is the one to
# import from; behind the relay the server cannot know it, so the page puts it in the
# link's query and keeps the accept address the server wrote.
_IMPORT_FROM_PAGE_JS = (
    "(function(){var a=document.getElementById('dp-import');"
    "if(a&&/^https?:$/.test(location.protocol)){"
    "a.search='?link='+encodeURIComponent(location.origin+location.pathname);}})();"
)

_BRAND_URL = _brand_url("doc-print")

CURRENCY_SYMBOLS = {
    "AED": "AED ", "ARS": "AR$", "AUD": "A$", "BDT": "৳", "BRL": "R$",
    "CAD": "C$", "CHF": "CHF ", "CLP": "CL$", "CNY": "¥", "COP": "CO$",
    "CZK": "Kč ", "DKK": "kr ", "EGP": "E£", "EUR": "€", "GBP": "£",
    "HKD": "HK$", "HUF": "Ft ", "IDR": "Rp ", "ILS": "₪", "INR": "₹",
    "JPY": "¥", "KRW": "₩", "KWD": "KD ", "LKR": "₨ ", "MAD": "MAD ",
    "MXN": "MX$", "MYR": "RM ", "NGN": "₦",
    "NOK": "kr ", "NZD": "NZ$", "PEN": "S/", "PHP": "₱", "PKR": "₨ ",
    "PLN": "zł ", "QAR": "QR ", "RON": "lei ", "RUB": "₽", "SAR": "SR ",
    "SEK": "kr ", "SGD": "S$", "THB": "฿", "TRY": "₺", "TWD": "NT$",
    "UAH": "₴", "USD": "$", "VND": "₫", "ZAR": "R ",
}


def currency_symbol(currency: str | None) -> str:
    """Return the display symbol for an ISO 4217 currency code. Falls back to code + space."""
    if not currency:
        return ""
    return CURRENCY_SYMBOLS.get(currency.upper(), f"{currency.upper()} ")


def fmt_money(value: str | float, currency: str | None = None) -> str:
    """Format a money AMOUNT (total, tax, etc.) at currency precision."""
    d = to_decimal(value, tolerant=True)
    try:
        return EMPTY if d is None else _signed(d, money_display(abs(d), currency), currency)
    except ArithmeticError:
        return EMPTY


def input_money(value: str | float, currency: str | None = None) -> str:
    """A money AMOUNT as an editable number input holds it: currency precision, no symbol
    or grouping (9000.00, never 9000.0)."""
    d = to_decimal(value, tolerant=True)
    try:
        return "" if d is None else money_text(d, currency)
    except ArithmeticError:
        return ""


def money_step(currency: str | None) -> str:
    """The ``step`` of a money input: one minor unit of the currency (0.01, 0.001, 1)."""
    from celerp.services.money import currency_dp as _cdp
    return f"{Decimal(1).scaleb(-_cdp(currency or 'USD')):f}"


def _signed(value: Decimal, digits: str, currency: str | None) -> str:
    """``digits`` after the currency symbol, with the minus sign in front of both
    (-$50.00, not $-50.00); a figure that shows as zero carries no sign."""
    shown = f"{currency_symbol(currency)}{digits}"
    return f"-{shown}" if value < 0 and digits.strip("0.,") else shown


def fmt_rate(value: str | float, currency: str | None = None) -> str:
    """Format a unit price (a RATE): currency symbol + at least currency_dp decimals, up to rate_dp,
    with trailing zeros beyond currency precision trimmed (15.28, 15.285, 15.30 - never 15.2850)."""
    v = to_decimal(value, tolerant=True)
    return EMPTY if v is None else _signed(v, rate_digits(abs(v), currency, ","), currency)


def input_rate(value: str | float, currency: str | None = None) -> str:
    """A unit price as an editable number input holds it: the digits of :func:`fmt_rate`
    without symbol or grouping (9000.00, 15.285)."""
    v = to_decimal(value, tolerant=True)
    return "" if v is None else ("-" if v < 0 else "") + rate_digits(abs(v), currency, "")


def rate_digits(v: Decimal, currency: str | None, grouping: str) -> str:
    """At least currency_dp decimals and up to rate_dp, trailing zeros beyond currency
    precision trimmed; ``grouping`` is the thousands separator ("," or "")."""
    from celerp.services.money import currency_dp as _cdp, round_rate
    lo = _cdp(currency or "USD")
    s = format(round_rate(v, currency or "USD"), f"{grouping}f")
    if "." in s:
        intp, frac = s.split(".")
        frac = frac.rstrip("0")
        if len(frac) < lo:
            frac = frac.ljust(lo, "0")
        s = f"{intp}.{frac}" if frac else intp
    return s


def unwrap_address(raw) -> str:
    """Unwrap an address value that may be a dict (``{"text": "…"}``) or a plain string.

    Single source of truth for all address display - used by settings, documents, etc.
    """
    if not raw:
        return ""
    if isinstance(raw, dict):
        text = raw.get("text") or raw.get("line1") or ""
        for k in ("line2", "city", "state", "postal_code", "country"):
            v = raw.get(k) or ""
            if k == "country" and v:
                v = country_name(v)
            if v:
                text = text + ("\n" if text else "") + v
        return text
    return str(raw)


DOC_PRINT_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: Arial, sans-serif; font-size: 10pt; color: #111; background: white; padding: 20mm; }
.dp-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 8mm; padding-bottom: 4mm; border-bottom: 2px solid #111; }
.dp-company-name { font-size: 14pt; font-weight: 700; margin-bottom: 2mm; }
.dp-company-sub { font-size: 9pt; color: #555; line-height: 1.5; }
.dp-doc-title { font-size: 18pt; font-weight: 700; text-align: right; text-transform: uppercase; letter-spacing: 0.03em; }
.dp-doc-meta { font-size: 9pt; text-align: right; margin-top: 2mm; line-height: 1.6; color: #333; }
.dp-doc-meta strong { color: #111; }
.dp-parties { display: flex; gap: 10mm; margin-bottom: 6mm; }
.dp-party { flex: 1; }
.dp-party-label { font-size: 8pt; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #888; margin-bottom: 1mm; }
.dp-party-name { font-size: 10pt; font-weight: 600; }
.dp-party-sub { font-size: 9pt; color: #444; line-height: 1.5; }
.dp-lines { width: 100%; border-collapse: collapse; margin-bottom: 4mm; font-size: 9pt; }
.dp-lines thead { display: table-header-group; }
.dp-lines tr { break-inside: avoid; }
.dp-lines thead th { background: #f5f5f5; font-weight: 700; text-align: left; padding: 1.5mm 2mm; border-bottom: 1px solid #999; }
.dp-lines thead th.r { text-align: right; }
.dp-lines tbody td { padding: 1.5mm 2mm; border-bottom: 1px solid #eee; vertical-align: top; }
.dp-lines tbody td.r { text-align: right; }
.dp-lines tbody td.mono { font-family: 'Courier New', monospace; font-size: 8.5pt; }
.dp-totals { display: flex; flex-direction: column; align-items: flex-end; margin-bottom: 6mm; }
.dp-totals table { border-collapse: collapse; min-width: 60mm; }
.dp-totals td { padding: 1mm 2mm; font-size: 9.5pt; }
.dp-totals td.label { text-align: left; color: #555; }
.dp-totals td.amount { text-align: right; font-weight: 600; }
.dp-totals tr.grand td { border-top: 2px solid #111; font-size: 11pt; font-weight: 700; padding-top: 2mm; }
.dp-notes { margin-top: 4mm; font-size: 9pt; color: #444; border-top: 1px solid #ddd; padding-top: 3mm; }
.dp-notes-label { font-weight: 700; color: #111; margin-bottom: 1mm; }
.dp-legal-note { margin-top: 3mm; font-size: 9pt; font-weight: 600; color: #111; }
/* Shipment paperwork (delivery note / commercial invoice) */
.dp-shipmeta { display: flex; flex-wrap: wrap; gap: 3mm 8mm; margin-bottom: 6mm; padding: 3mm 4mm; border: 1px solid #ccc; }
.dp-shipmeta-cell { min-width: 28mm; }
.dp-shipmeta-lbl { font-size: 7.5pt; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #888; }
.dp-shipmeta-val { font-size: 9.5pt; font-weight: 600; min-height: 4mm; }
/* FedEx-style bordered header grid + totals band for the commercial invoice. */
.dp-fx { width: 100%; border-collapse: collapse; margin-bottom: 5mm; font-size: 9pt; table-layout: fixed; }
.dp-fx > tbody > tr > td { border: 1px solid #999; padding: 1.5mm 2mm; vertical-align: top; }
.dp-fx .lbl { display: block; font-size: 7.5pt; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: #666; margin-bottom: 0.5mm; }
.dp-fx .val { font-size: 9.5pt; font-weight: 600; min-height: 4mm; line-height: 1.4; }
.dp-fx .val p { margin: 0; font-weight: inherit; }
.dp-fx-nest { padding: 0 !important; }
.dp-fx--inner { margin-bottom: 0; height: 100%; }
.dp-fx--inner > tbody > tr > td { border-width: 0 0 1px 0; }
.dp-fx--inner > tbody > tr:last-child > td { border-bottom: 0; }
.dp-fx--totals { margin-top: 2mm; }
.dp-declaration { margin-top: 6mm; font-size: 9pt; color: #111; border-top: 1px solid #ddd; padding-top: 3mm; }
/* Vertical signature: Name / Signature / Date, each on its own write-on line. */
.dp-sign-v { margin-top: 4mm; max-width: 90mm; }
.dp-sign-v > div { display: flex; align-items: flex-end; gap: 3mm; margin-top: 5mm; font-size: 8.5pt; color: #555; }
.dp-sign-v > div > span:first-child { flex: 0 0 18mm; }
.dp-sign-v .line { flex: 1; border-bottom: 1px solid #111; min-height: 5mm; }
.dp-footer { position: fixed; bottom: 0; left: 0; right: 0; padding: 3mm 20mm; border-top: 1px solid #ddd; font-size: 8pt; background: white; display: flex; justify-content: space-between; align-items: center; gap: 8mm; }
.dp-footer a { color: #aaa; text-decoration: none; }
.dp-footer a:hover { text-decoration: underline; }
.dp-footer__sep { color: #ddd; }
/* Screen-only online-payment bar: paper carries no buttons. */
.dp-paybar { display: flex; justify-content: space-between; align-items: center; gap: 8mm; margin-bottom: 8mm; padding: 4mm 6mm; background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 6px; font-size: 10pt; color: #14532d; }
.dp-paybar__btn { display: inline-block; padding: 3mm 8mm; background: #16a34a; color: #fff; border-radius: 6px; text-decoration: none; font-weight: 700; }
.dp-paybar__btn:hover { background: #15803d; }
@media print { .dp-paybar { display: none; } }
@page { margin: 0; size: A4 portrait; }
/* Reserve room for the fixed footer, which repeats on every printed page. */
@media print { body { padding: 15mm; padding-bottom: 24mm; } }
"""


def _doc_footer(tr, import_url: str | None, import_from_page: bool = False):
    """One footer format everywhere: brand left, pipe, import link right.
    The import link is only rendered when the document's share link is live,
    so a printed or PDF'd copy never carries a URL that 404s. On the share
    page itself (``import_from_page``) the link is pointed at the page's own
    address once it loads."""
    brand = A(_BRAND_LABEL, href=safe_url(_BRAND_URL), target="_blank", rel="noopener")
    if not import_url:
        return Div(brand, cls="dp-footer")
    return Div(
        brand,
        Span("|", cls="dp-footer__sep"),
        A(tr("print.import_into_celerp"), href=safe_url(import_url), id="dp-import"),
        Script(_IMPORT_FROM_PAGE_JS) if import_from_page else None,
        cls="dp-footer",
    )


def _pay_bar(tr, pay_url: str | None, doc: dict, currency: str):
    """Screen-only bar above the letterhead: amount due + a Pay button.
    Rendered only while the document awaits payment and something is
    outstanding, so a paid or void invoice's share link reverts to a plain
    view. Hidden in print CSS - paper carries no buttons."""
    if not pay_url or not is_awaiting_payment(doc.get("doc_type"), doc.get("status")):
        return None
    outstanding = to_decimal(outstanding_balance(doc) or 0)
    if outstanding <= 0:
        return None
    amount = fmt_money(outstanding, currency)
    return Div(
        Span(tr("print.amount_due"), " ", Strong(amount)),
        A(tr("print.pay_now", amount=amount), href=safe_url(pay_url), cls="dp-paybar__btn"),
        cls="dp-paybar",
    )


def source_doc_refs(doc: dict) -> list[tuple[str, str]]:
    """The id and number of each document a shipment ships: its current number, or the one in
    its id when the document can no longer be read."""
    numbers = doc.get("source_doc_numbers") or {}
    return [(s, numbers.get(s) or s.split(":", 1)[-1]) for s in map(str, doc.get("source_docs") or []) if s]


def render_doc_print_html(doc: dict, *, import_url: str | None = None,
                          import_from_page: bool = False,
                          pay_url: str | None = None, auto_print: bool = False,
                          layout: str | None = None,
                          line_identifier: str = "sku") -> str:
    """Render the letterhead document page as a standalone HTML string.

    ``doc`` must already carry company_* letterhead fields, resolved contact
    fields, and (for invoice-layout types) enriched line measures - both the
    UI print routes and the API share view prepare it the same way.
    ``pay_url`` adds the screen-only payment bar (public share view of a
    payable doc on a Stripe-connected instance). ``import_from_page`` marks
    the public share view, whose import link points at its own address.

    A shipping document (list_type="shipping_doc") is one shipment record with
    two paper renderings, chosen via ``layout``: "delivery_note" (the default -
    quantities and logistics, structurally no prices) or "commercial_invoice"
    (customs values, HS codes, origin, incoterms, declaration). ``layout`` is
    only meaningful for shipping documents; passing it for anything else raises.
    """
    doc = prepare_document_output(doc)
    tr = printed(doc)
    entity_id = doc.get("id") or doc.get("entity_id") or ""
    doc_type = doc.get("doc_type", "")
    # A list stored before list types existed is a quotation, as everywhere else; "quote" is the
    # old name of the type.
    list_type = (doc.get("list_type") or DEFAULT_LIST_TYPE) if doc_type == "list" else ""
    list_type = "quotation" if list_type == "quote" else list_type
    is_shipping = doc_type == "list" and doc.get("list_type") == SHIPPING_LIST_TYPE
    if layout is not None and (not is_shipping or layout not in ("delivery_note", "commercial_invoice")):
        raise ValueError(t("documents.err_print_layout"))
    ship_layout = (layout or "delivery_note") if is_shipping else None
    doc_number = doc.get("doc_number") or doc.get("ref_id") or entity_id
    source_refs = [number for _, number in source_doc_refs(doc)]
    if ship_layout:
        title = tr("settings_sales.doc_type_shipping_doc" if ship_layout == "delivery_note" else "print.commercial_invoice")
    else:
        title = doc_title({**doc, "list_type": list_type})
    issue_date = (doc.get("issue_date") or "")[:10]
    due_date = (doc.get("due_date") or "")[:10]
    reference = str(doc.get("reference") or "")
    valid_until = str(doc.get("valid_until") or "")[:10]
    is_transfer = list_type == "transfer"  # moves goods between the company's own places: no money
    is_quotation = doc_type == "quotation" or list_type == "quotation"
    currency = doc.get("currency") or "USD"

    company_name = doc.get("company_name") or ""
    company_address = doc.get("company_address") or ""
    company_tax_id = doc.get("company_tax_id") or ""
    company_email = doc.get("company_email") or ""
    company_phone = doc.get("company_phone") or ""
    company_website = doc.get("company_website") or ""

    contact_name = doc.get("contact_name", doc.get("customer_name") or "")
    contact_company = doc.get("contact_company_name") or ""
    contact_address = doc.get("contact_billing_address", "")
    contact_tax_id = doc.get("contact_tax_id") or ""
    contact_email = doc.get("contact_email") or ""
    ship_to_address = doc.get("contact_shipping_address") or ""
    billing_attn = doc.get("contact_billing_attn") or ""
    shipping_attn = doc.get("shipping_attn") or ""

    line_items = doc.get("line_items") or []

    def _money(v) -> str:
        return fmt_money(v, currency)

    def _line_amount_value(li: dict) -> Decimal | None:
        return document_line_amount({**li, "quantity": li.get("quantity") or li.get("qty") or 0}, currency)

    def _line_amount(li: dict) -> str:
        """The line's amount as the document stores it; blank when it cannot be read."""
        amount = _line_amount_value(li)
        return "" if amount is None else _money(amount)

    has_disc = any(li.get("discount_pct") for li in line_items)
    _print_umap = build_unit_map(DEFAULT_UNITS)

    # Identifier column: barcode (never truncated - it verifies the physical
    # piece) optionally stacked over the SKU, per the company setting.
    _ident_header = tr({"barcode": "th.barcode", "barcode_sku": "print.barcode_sku"}.get(line_identifier, "th.sku"))

    def _ident_cell(li: dict):
        primary, secondary = _line_identifier(li, line_identifier)
        if secondary:
            return Td(P(primary, style="margin:0;"),
                      P(secondary, style="margin:0;font-size:7pt;color:#666;"),
                      cls="mono")
        return Td(primary, cls="mono")

    def _line_weight(li: dict) -> str:
        w = li.get("weight")
        if w in (None, "", 0):
            return ""
        return f"{to_float(w):g} {li.get('weight_unit') or ''}".strip()

    def _line_gross(li: dict) -> str:
        w = li.get("gross_weight")
        if w in (None, "", 0):
            return ""
        return f"{to_float(w):g} {li.get('gross_weight_unit') or ''}".strip()

    def _weight_total(key: str, unit_key: str) -> str:
        """A per-line weight summed by :func:`shared_unit_total`; blank when the lines do not
        all carry it in one unit, so customs paper never shows a partial or mixed sum."""
        total = shared_unit_total((li.get(key), li.get(unit_key)) for li in line_items)
        return f"{total[0]:g} {total[1]}" if total else ""

    rows = []
    if ship_layout:
        # Shipment paperwork: customs columns per line. Missing HS code / origin /
        # value print BLANK - never a fabricated placeholder on customs paper.
        # Net weight = the goods (the line's own weight); gross adds the item's
        # packaging (from the catalog's per-item gross weight).
        for li in line_items:
            qty = li.get("quantity") or li.get("qty") or 0
            price = li.get("unit_price") or li.get("price") or 0
            base = [
                _ident_cell(li),
                Td(li.get("description") or li.get("name") or ""),
            ]
            if ship_layout == "delivery_note":
                # Receiver's checklist: goods and quantities only. Customs columns
                # (HS code, origin, values) belong to the commercial invoice.
                rows.append(Tr(*base, Td(_line_weight(li), cls="r"), Td(qty_label(li), cls="r")))
            else:
                rows.append(Tr(
                    *base,
                    Td(li.get("hs_code") or "", cls="mono"),
                    Td(li.get("country_of_origin") or ""),
                    Td(qty_label(li), cls="r"),
                    Td(_line_weight(li), cls="r"),
                    Td(_line_gross(li), cls="r"),
                    Td(fmt_rate(price, currency) if to_float(price or 0) else "", cls="r"),
                    Td(_line_amount(li) if to_float(price or 0) else "", cls="r"),
                ))
        if ship_layout == "delivery_note":
            headers = Tr(Th(_ident_header), Th(tr("th.description")), Th(tr("field.label.weight"), cls="r"),
                         Th(tr("th.qty"), cls="r"))
        else:
            headers = Tr(Th(_ident_header), Th(tr("th.description")), Th(tr("th.hs_code")),
                         Th(tr("field.label.country_of_origin")), Th(tr("th.qty"), cls="r"), Th(tr("print.net_wt"), cls="r"),
                         Th(tr("print.gross_wt"), cls="r"), Th(tr("print.unit_value"), cls="r"),
                         Th(tr("print.total_value"), cls="r"))
    else:
        for li in line_items:
            qty = li.get("quantity") or li.get("qty") or 0
            price = li.get("unit_price") or li.get("price") or 0
            disc_pct = li.get("discount_pct") or 0
            # Description holds only the description (the SKU has its own column) plus
            # Pieces / Weight as labelled sub-lines when the line carries them.
            desc = li.get("description") or li.get("name") or ""
            _ls = "margin:0;font-size:8.5pt;"
            # The dash ties the description to the line's item or SKU; a free-text line has neither.
            _desc_parts = [P(f"- {desc}" if _line_identifier(li, line_identifier)[0] else desc, style=_ls)]
            # Pieces/Weight sub-lines are sales (invoice-layout) only; keep vendor docs clean.
            if doc_type in INVOICE_LAYOUT_DOC_TYPES:
                _desc_parts += [P(_ln, style=_ls) for _ln in measure_sublines(li, unit_map=_print_umap)]
            if li.get("hs_code"):
                _desc_parts.append(P(f"- {tr('th.hs_code')}: {li['hs_code']}", style=_ls))
            rows.append(Tr(
                _ident_cell(li),
                Td(Div(*_desc_parts)),
                Td(qty_label(li), cls="r"),
                *([] if is_transfer else [
                    Td(fmt_rate(price, currency), cls="r"),
                    *([] if not has_disc else [Td(f"{to_decimal(disc_pct).normalize():f}%" if disc_pct else "", cls="r")]),
                    Td(_line_amount(li), cls="r"),
                ]),
            ))

        headers = Tr(
            Th(_ident_header), Th(tr("th.description")), Th(tr("th.qty"), cls="r"),
            *([] if is_transfer else [
                Th(tr("th.unit_price"), cls="r"),
                *([] if not has_disc else [Th(tr("print.disc_pct"), cls="r")]),
                Th(tr("label.amount"), cls="r"),
            ]),
        )

    subtotal = doc.get("subtotal") or 0
    tax_total = doc_tax(doc)
    grand_total = doc_value(doc, "total") or 0
    list_totals = None
    if doc_type == "list":
        from celerp_docs.doc_money import stored_list_totals
        list_totals = stored_list_totals(doc)
        subtotal, tax_total, grand_total = list_totals["subtotal"], list_totals["tax_amount"], list_totals["total"]
    terms_text = doc.get("terms_text") or ""
    customer_note = doc.get("customer_note") or ""

    if ship_layout == "delivery_note" or is_transfer:
        totals_section = None  # no money on the paper that travels with the goods
    elif ship_layout == "commercial_invoice":
        # FedEx-style totals band: packages, net + gross weight, declared value.
        # Gross = the FINAL weighed package (typed on the shipment, box included);
        # fallback = sum of per-line gross weights when they share a unit.
        _amounts = [_line_amount_value(li) for li in line_items]
        declared = None if None in _amounts else money_total(_amounts)
        _total_gross = str(doc.get("gross_weight") or "").strip() or _weight_total("gross_weight", "gross_weight_unit")
        _totals_cells = [
            (tr("print.total_packages"), str(doc.get("package_count") or "")),
            (tr("print.total_net_weight"), _weight_total("weight", "weight_unit")),
            (tr("print.total_gross_weight"), _total_gross),
            (f"{tr('doc.total_declared_value')} ({currency})", "" if declared is None else _money(declared)),
        ]
        totals_section = Table(Tr(*[
            Td(Span(lbl, cls="lbl"), Div(val or " ", cls="val"))
            for lbl, val in _totals_cells
        ]), cls="dp-fx dp-fx--totals")
    else:
        totals_rows = [Tr(Td(tr("label.subtotal"), cls="label"), Td(_money(subtotal), cls="amount"))]
        # Header (whole-document) discount, when set. grand_total/total already reflects it.
        _disc_amt = list_totals["discount_amount"] if list_totals else document_discount_amount(doc, subtotal, currency)
        _disc_raw = to_float(doc.get("discount") or 0)
        _disc_type = doc.get("discount_type") or "flat"
        if _disc_amt and to_decimal(_disc_amt) > 0:
            _dlabel = (f"{tr('label.discount')} ({_disc_raw:g}%)" if _disc_type == "percentage" and _disc_raw
                       else tr("label.discount"))
            totals_rows.append(Tr(Td(_dlabel, cls="label"), Td(f"-{_money(_disc_amt)}", cls="amount")))
        blocks = document_layout({**doc, "tax_amount": tax_total}, grand_total or 0, currency)
        for tax_row in blocks["tax_rows"]:
            totals_rows.append(Tr(Td(tax_row["label"], cls="label"), Td(_money(tax_row["amount"]), cls="amount")))
        # Shipping is part of the stored total, so it is shown for the rows to add up.
        if to_float(doc.get("shipping") or 0):
            totals_rows.append(Tr(Td(tr("field.shipping"), cls="label"), Td(_money(doc["shipping"]), cls="amount")))
        totals_rows.append(Tr(Td(tr("label.total"), cls="label"), Td(_money(grand_total), cls="amount"), cls="grand"))
        if withheld := blocks["withheld"]:
            totals_rows.append(Tr(Td(tr("documents.withheld"), cls="label"),
                                  Td(f"-{_money(withheld['withheld'])}", cls="amount")))
            totals_rows.append(Tr(Td(tr("documents.amount_payable"), cls="label"),
                                  Td(_money(withheld["payable"]), cls="amount")))
        totals_section = Div(Table(*totals_rows), cls="dp-totals")

    is_purchasing = doc_type in SUPPLIER_DOC_TYPES
    contact_primary = contact_company or contact_name
    contact_person = contact_name if contact_company and contact_name and contact_name != contact_company else ""
    billing_person = "" if billing_attn else contact_person
    shipping_person = "" if shipping_attn else contact_person

    # Shipment paperwork blocks. The commercial invoice follows the layout of the
    # standard carrier form (FedEx-style): a bordered header grid (date of export /
    # references / shipper / recipient / countries / importer / AWB / currency), the
    # goods table, a totals band, then the declaration with a vertical signature.
    shipmeta_section = None
    declaration_section = None
    signature_section = None

    def _sign_block(intro: str):
        """Vertical signature: Name / Signature / Date, each its own write-on line."""
        return Div(
            P(intro),
            Div(
                *[Div(Span(tr(_key) + ":"), Span(cls="line"))
                  for _key in ("label.name", "field.signature", "th.date")],
                cls="dp-sign-v",
            ),
            cls="dp-declaration",
        )

    if ship_layout == "commercial_invoice":
        def _fx(label: str, value):
            return Td(Span(label, cls="lbl"), Div(value if value else " ", cls="val"))

        _exporter = Div(
            P(company_name, style="font-weight:600;"),
            P(company_address) if company_address else None,
            P(f"{tr('label.tax_id')}: {company_tax_id}") if company_tax_id else None,
            P(company_phone) if company_phone else None,
        )
        _deliver_addr = ship_to_address or contact_address
        _recipient = Div(
            P(contact_primary, style="font-weight:600;") if contact_primary else None,
            P(shipping_person) if shipping_person else None,
            P(shipping_attn) if shipping_attn else None,
            P(_deliver_addr) if _deliver_addr else None,
            P(f"{tr('label.tax_id')}: {contact_tax_id}") if contact_tax_id else None,
        )
        # Country of manufacture: one uniform line origin reads directly; mixed
        # origins defer to the per-line column (never a guessed single country).
        _origins = {li.get("country_of_origin") for li in line_items if li.get("country_of_origin")}
        _manufacture = next(iter(_origins)) if len(_origins) == 1 else (tr("print.see_line_items") if _origins else "")
        _refs = " / ".join(x for x in (doc_number, *source_refs) if x)
        _carrier_awb = " / ".join(x for x in (doc.get("carrier") or "", doc.get("tracking") or "") if x)
        shipmeta_section = Table(
            Tr(_fx(tr("print.date_of_export"), issue_date), _fx(tr("print.export_references"), _refs)),
            Tr(_fx(tr("print.shipper_exporter"), _exporter), _fx(tr("print.recipient_consignee"), _recipient)),
            Tr(Td(Table(
                    Tr(_fx(tr("doc.country_of_export"), doc.get("country_of_export") or "")),
                    Tr(_fx(tr("print.country_of_manufacture"), _manufacture)),
                    Tr(_fx(tr("doc.country_of_destination"), doc.get("country_of_destination") or "")),
                    cls="dp-fx dp-fx--inner"),
                  cls="dp-fx-nest"),
               _fx(tr("print.importer_other"), doc.get("importer") or "")),
            Tr(_fx(tr("print.carrier_awb"), _carrier_awb), _fx(tr("label.currency"), currency)),
            Tr(_fx(tr("doc.incoterms"), doc.get("incoterms") or ""),
               _fx(tr("doc.reason_for_export"), REASON_EXPORT_LABELS.get(doc.get("reason_for_export") or "", ""))),
            cls="dp-fx",
        )
        parties_section = None  # the grid IS the parties block
        declaration_section = _sign_block(
            tr("print.declaration"))
    elif ship_layout == "delivery_note":
        # The delivery note keeps a light strip and prints only the logistics that
        # are actually set - it is a receiving document, not a customs form.
        _gross = str(doc.get("gross_weight") or "").strip() or _weight_total("gross_weight", "gross_weight_unit")
        _set = [(l, v) for l, v in (
            (tr("doc.carrier"), doc.get("carrier") or ""),
            (tr("field.tracking"), doc.get("tracking") or ""),
            (tr("doc.incoterms"), doc.get("incoterms") or ""),
            (tr("doc.package_count"), str(doc.get("package_count") or "")),
            (tr("doc.gross_weight"), _gross),
        ) if v]
        if _set:
            shipmeta_section = Div(*[
                Div(P(l, cls="dp-shipmeta-lbl"), P(v, cls="dp-shipmeta-val"), cls="dp-shipmeta-cell")
                for l, v in _set], cls="dp-shipmeta")
        _deliver_addr = ship_to_address or contact_address
        parties_section = Div(Div(
            P(tr("print.deliver_to"), cls="dp-party-label"),
            P(contact_primary, cls="dp-party-name") if contact_primary else None,
            Div(
                P(shipping_person) if shipping_person else None,
                P(shipping_attn) if shipping_attn else None,
                P(_deliver_addr) if _deliver_addr else None,
                P(contact_email) if contact_email else None,
                cls="dp-party-sub",
            ),
        ), cls="dp-parties")
        signature_section = _sign_block(tr("print.received_good_order"))
    elif is_purchasing:
        # Vendor = the contact (supplier); Bill To = us (the company)
        vendor_box = Div(
            P(tr("documents.party_vendor"), cls="dp-party-label"),
            P(contact_primary, cls="dp-party-name") if contact_primary else None,
            Div(
                P(billing_person) if billing_person else None,
                P(f"{tr('label.attn')}: {billing_attn}") if billing_attn else None,
                P(contact_address) if contact_address else None,
                P(f"{tr('label.tax_id')}: {contact_tax_id}") if contact_tax_id else None,
                P(contact_email) if contact_email else None,
                cls="dp-party-sub",
            ),
        ) if contact_primary else None
        bill_to_box = Div(
            P(tr("print.party_bill_to"), cls="dp-party-label"),
            P(company_name, cls="dp-party-name") if company_name else None,
            Div(
                P(company_address) if company_address else None,
                P(f"{tr('label.tax_id')}: {company_tax_id}") if company_tax_id else None,
                P(company_email) if company_email else None,
                cls="dp-party-sub",
            ),
        )
        ship_to_box = Div(
            P(tr("print.ship_to"), cls="dp-party-label"),
            P(shipping_attn, cls="dp-party-name") if shipping_attn else None,
            Div(
                P(ship_to_address) if ship_to_address else None,
                cls="dp-party-sub",
            ),
        ) if ship_to_address else None
        parties_section = Div(vendor_box, bill_to_box, ship_to_box, cls="dp-parties")
    elif is_transfer:
        parties_section = Div(*[
            Div(P(tr(label), cls="dp-party-label"), P(doc.get(place) or "--", cls="dp-party-name"))
            for label, place in (("field.from_location_id", "from_location"), ("field.to_location_id", "to_location"))
        ], cls="dp-parties")
    else:
        # Sales docs: Bill To = the contact (customer); a list names its party per type, and a
        # list type without a customer prints none.
        party_label = (None if list_type in LIST_TYPES_WITHOUT_CUSTOMER
                       else tr(LIST_PARTY_LABEL_KEYS.get(list_type, "print.party_bill_to")))
        parties_section = Div(
            Div(
                P(party_label, cls="dp-party-label"),
                P(contact_primary, cls="dp-party-name") if contact_primary else None,
                Div(
                    P(billing_person) if billing_person else None,
                    P(f"{tr('label.attn')}: {billing_attn}") if billing_attn else None,
                    P(contact_address) if contact_address else None,
                    P(f"{tr('label.tax_id')}: {contact_tax_id}") if contact_tax_id else None,
                    P(contact_email) if contact_email else None,
                    cls="dp-party-sub",
                ),
            ) if contact_primary and party_label else None,
            Div(
                P(tr("print.ship_to"), cls="dp-party-label"),
                P(shipping_attn, cls="dp-party-name") if shipping_attn else None,
                Div(P(ship_to_address) if ship_to_address else None, cls="dp-party-sub"),
            ) if ship_to_address else None,
            cls="dp-parties",
        )

    page = Html(
        Head(
            Meta(charset="utf-8"),
            Meta(name="viewport", content="width=device-width, initial-scale=1"),
            Title(f"{title} {doc_number}"),
            Style(DOC_PRINT_CSS),
        ),
        Body(
            _pay_bar(tr, pay_url, doc, currency),
            Div(
                Div(
                    P(company_name, cls="dp-company-name"),
                    Div(
                        P(company_address) if company_address else None,
                        P(f"{tr('label.tax_id')}: {company_tax_id}") if company_tax_id else None,
                        P(company_email) if company_email else None,
                        P(company_phone) if company_phone else None,
                        P(company_website) if company_website else None,
                        cls="dp-company-sub",
                    ),
                ),
                Div(
                    P(title, cls="dp-doc-title"),
                    Div(
                        P(Strong(f"{tr('print.number')}: "), doc_number),
                        P(Strong(f"{tr('label.reference')}: "), reference) if reference else None,
                        P(Strong(f"{tr('th.date')}: "), issue_date) if issue_date else None,
                        P(Strong(f"{tr('documents.th_due')}: "), due_date) if due_date and not ship_layout and not is_quotation else None,
                        P(Strong(f"{tr('field.valid_until')}: "), valid_until) if is_quotation and valid_until else None,
                        cls="dp-doc-meta",
                    ),
                ),
                cls="dp-header",
            ),
            parties_section,
            shipmeta_section,
            Table(Thead(headers), Tbody(*rows), cls="dp-lines") if rows else P(tr("doc.no_line_items"), style="font-size:9pt;color:#888;margin-bottom:4mm;"),
            totals_section,
            *[P(note, cls="dp-legal-note") for note in legal_notes(doc)],
            Div(P(tr("page.terms_conditions"), cls="dp-notes-label"), P(terms_text), cls="dp-notes") if terms_text else None,
            Div(P(tr("page.note_to_customer"), cls="dp-notes-label"), P(customer_note), cls="dp-notes") if customer_note else None,
            declaration_section,
            signature_section,
            _doc_footer(tr, import_url, import_from_page),
            Script("window.onload = function() { window.print(); }") if auto_print else None,
        ),
    )
    return to_markup(page)
