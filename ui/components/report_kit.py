# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Presentation primitives shared by every financial report surface.

The report pages live under /reports and the journal stays under /accounting, but
both print, both export CSV, and both render the same balance chips. Keeping those
primitives here lets either side import them without importing the other, which is
what stops the two route modules from forming an import cycle.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from urllib.parse import urlencode

from fasthtml.common import *
from starlette.responses import PlainTextResponse, RedirectResponse, StreamingResponse

from celerp.localization.identity import document_day, printed_identity
from celerp.services.business_time import business_today
from celerp.services.csv_export import csv_safe
from celerp.services.money import round_money, to_decimal
from ui.components.icons import icon
from ui.api_client import APIError
from ui.components.shell import no_access_text
from ui.components.table import fmt_money
from ui.i18n import t
from ui.components.encode import raw_html, safe_url

# SVG icons (matching documents.py style)
ICON_CSV_EXPORT = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
    '<polyline points="14 2 14 8 20 8"/>'
    '<line x1="12" y1="18" x2="12" y2="12"/>'
    '<polyline points="9 15 12 18 15 15"/></svg>'
)
ICON_PRINT = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<polyline points="6 9 6 2 18 2 18 9"/>'
    '<path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/>'
    '<rect x="6" y="14" width="12" height="8"/></svg>'
)


def href(path: str, params) -> str:
    """path?k=v joining only non-empty params, values URL-encoded; bare path
    when none. Encoded values also keep header-borne redirects (HX-Redirect,
    Location) free of raw user text.

    params accepts a mapping or a sequence of (key, value) pairs. Pairs are what
    a repeated key needs: a statement covering several accounts sends account=
    once per account, which a mapping cannot express.
    """
    pairs = params.items() if hasattr(params, "items") else params
    qs = urlencode([(k, v) for k, v in pairs if v])
    return f"{path}?{qs}" if qs else path


def report_action_buttons(print_path: str, csv_path: str, params) -> tuple[FT, FT]:
    """CSV and print actions, ordered as in the document list."""
    return (
        A(
            raw_html(ICON_CSV_EXPORT),
            href=safe_url(href(csv_path, params)),
            cls="btn btn--ghost btn--icon",
            title=t("btn.export_csv"),
        ),
        A(
            raw_html(ICON_PRINT),
            href=safe_url(href(print_path, params)),
            target="_blank",
            cls="btn btn--ghost btn--icon",
            title=t("btn.print"),
        ),
    )


def action_bar(print_path: str, csv_path: str, params) -> FT:
    """CSV and print actions for a report section with no page header."""
    return Div(*report_action_buttons(print_path, csv_path, params), cls="page-actions flex-row gap-sm ml-auto")


def csv_amount(value, currency: str | None):
    """A money cell in a report export: the currency's decimal places, with no symbol
    or digit grouping, so a spreadsheet still reads it as a number. Kept a Decimal
    (not text) so a negative amount is never taken for a formula by `csv_safe`."""
    if value is None or value == "":
        return ""
    return round_money(value, currency or "USD")


def csv_row(writer, cells: list) -> None:
    writer.writerow([csv_safe(c) for c in cells])


def csv_response(rows: list[list], filename: str) -> StreamingResponse:
    """Rows as a CSV download, every cell put through `csv_safe` on the way out.

    One writer for every export, so no route can grow its own and lose the formula
    guard or the download header with it.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        csv_row(writer, row)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.read()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def plain_error_response(e: APIError):
    """Error mapping for print/export routes (non-shell responses).

    A 4xx keeps its own status: a report asked for with an amount filter that is
    not a number is an input error the reader can correct, and reporting it as a
    500 turns a typo into what reads as an outage.
    """
    if e.status == 401:
        return RedirectResponse("/login", status_code=302)
    if e.status == 403:
        return PlainTextResponse(no_access_text(e), status_code=403)
    status = e.status if 400 <= e.status < 500 else 500
    return PlainTextResponse(str(e.detail), status_code=status)


def date_params(d_from: str, d_to: str, names: tuple[str, str] = ("date_from", "date_to")) -> dict:
    """The period as API query params under ``names``, an open end ("All time") left out."""
    return {k: v for k, v in zip(names, (d_from, d_to)) if v}


def fname_date(v: str) -> str:
    """A date for a download filename: digits and dashes only, else 'all'.

    Filenames land in a Content-Disposition header, so raw query text must
    never reach them (header parameter injection, latin-1 encoding errors).
    """
    v = (v or "")[:10]
    return v if re.fullmatch(r"[0-9-]+", v) else "all"


def period_subtitle(d_from: str, d_to: str) -> str:
    parts = []
    if d_from:
        parts.append(t("reports.period_from", date=d_from))
    if d_to:
        parts.append(t("reports.period_to", date=d_to))
    return "  |  ".join(parts) if parts else t("reports.all_periods")


def totals_chips(total_debit, total_credit, balanced: bool, currency: str | None,
                 extra: list | None = None, **attrs) -> FT:
    return Div(
        Span(f"{t('acct.total_debit')}: {fmt_money(total_debit, currency)}", cls="val-chip"),
        Span(f"{t('acct.total_credit')}: {fmt_money(total_credit, currency)}", cls="val-chip"),
        Span(t("acct.balanced") if balanced else t("acct.out_of_balance"), " " if balanced else "", icon("check") if balanced else None,
             cls="val-chip" if balanced else "val-chip val-chip--alert"),
        *(extra or []),
        cls="valuation-bar",
        **attrs,
    )


JOURNAL_TOTALS_ID = "journal-totals"


def journal_totals(data: dict, currency: str | None = None, *,
                   filter_words: str = "", clear_href: str = "", oob: bool = False) -> FT:
    """The debit, credit and balance chips over a journal.

    The classical journal and the extended one are the same postings, so they read
    their totals through one function and can never disagree about them.

    A narrowed journal says so beside its totals, in the words the filter was set
    in, because these totals are the totals of what was shown and not of the
    period. Whether it was narrowed is what the payload said, never worked out
    again here. `clear_href` offers the way back to the whole book, and the print
    sheet leaves it off: there is nothing to click on paper.

    `oob` makes the block replace itself wherever it already sits on the page. A
    void answers with the table it changed, and the totals stand above it with the
    page's own furniture in between; sending them out of band refreshes the figures
    over the rows without either page having to rearrange itself around the swap.
    """
    total_debit = to_decimal(data.get("total_debit") or 0)
    total_credit = to_decimal(data.get("total_credit") or 0)
    extra: list = []
    if data.get("filtered"):
        extra.append(Span(filter_words or t("acct.filtered_totals"),
                          cls="val-chip val-chip--alert"))
        if clear_href:
            extra.append(A(t("acct.filter_clear"), href=safe_url(clear_href), cls="btn btn--ghost btn--sm"))
    return totals_chips(total_debit, total_credit, total_debit == total_credit,
                        currency, extra, id=JOURNAL_TOTALS_ID,
                        **({"hx_swap_oob": "true"} if oob else {}))


def source_href(source: dict, day: str = "") -> str:
    """Where a ledger or journal line's ``source`` (as the accounting API names it) opens:
    its document, its module record, its item, or the journal narrowed to that one entry
    on its day."""
    kind, source_id = source.get("kind"), source.get("id") or ""
    if kind == "doc":
        return f"/docs/{source_id}"
    if kind == "item":
        return f"/inventory/{source_id}"
    if kind == "module":
        return source.get("href") or ""
    if kind == "entry":
        return href("/accounting", [("q", source_id), ("from", day), ("to", day)])
    return ""


def je_source_label(entry: dict, csv_export: bool = False) -> str:
    """Source label for a journal entry without a source document, keyed off je_type.

    CSV exports always use the English label so the exported data is locale-stable.
    """
    je_type = str(entry.get("je_type") or "")
    if je_type == "manual":
        key = "acct.source_manual"
    elif je_type == "transfer":
        key = "acct.source_transfer"
    elif je_type.startswith("recon"):
        key = "acct.source_reconciliation"
    else:
        key = "acct.source_system"
    return t(key, "en") if csv_export else t(key)


def fx_line_amounts(debit: Decimal, credit: Decimal, line: dict) -> tuple[str | float | Decimal | None, str | float | Decimal | None]:
    """A journal line's foreign-currency amounts, or (None, None) when the line
    carries no rate.

    A manually entered foreign line stores the figures the author actually
    typed, and those win: they are what the source document says, and dividing
    the local amount back out can land a cent away from it. Only a
    document-linked line, which stores no foreign amounts of its own, is
    derived from the recorded rate. Without a rate nothing is shown: a guessed
    figure on an audited journal is worse than a blank.
    """
    fx_debit = line.get("fx_debit")
    fx_credit = line.get("fx_credit")
    if fx_debit is not None or fx_credit is not None:
        return (fx_debit, fx_credit)
    rate = line.get("fx_rate") or 0
    fx_currency = line.get("fx_currency")
    # A rate with no currency cannot be formatted: the amount would be rounded
    # at a defaulted precision and shown under a currency nobody recorded.
    if not rate or not fx_currency:
        return (None, None)
    rate_d = to_decimal(rate)
    fx_debit = round_money(to_decimal(debit) / rate_d, fx_currency) if debit else None
    fx_credit = round_money(to_decimal(credit) / rate_d, fx_currency) if credit else None
    return (fx_debit, fx_credit)


def report_header(company: dict, title: str, subtitle: str = "") -> FT:
    """Professional report header for print views; the company's tax number is the one in force
    today."""
    settings = company.get("settings") or {}
    tax_id = printed_identity(settings.get("tax_ids"), settings, document_day(None, settings))
    return Div(
        Div(
            H1(company.get("name", ""), cls="report-company-name"),
            P(company.get("address", ""), cls="report-company-address") if company.get("address") else None,
            P(f"{t('doc.tax_id')} {tax_id}", cls="report-company-taxid") if tax_id else None,
        ),
        Div(
            H2(title, cls="report-title"),
            P(subtitle, cls="report-subtitle") if subtitle else None,
            P(t("reports.printed", date=business_today(company.get("timezone")).isoformat()), cls="report-print-date"),
        ),
        cls="report-header",
    )


def print_shell(company: dict, title: str, subtitle: str, body: FT,
                header: bool = True) -> FT:
    """Minimal printable page: auto-triggers window.print() on load.

    header=False for the statement batch run, where every page carries its own
    report header instead of the document carrying one shared header."""
    return Html(
        Head(
            Meta(charset="utf-8"),
            Meta(name="viewport", content="width=device-width, initial-scale=1"),
            Title(f"{title} - {company.get('name', 'Celerp')}"),
            Style(PRINT_CSS),
        ),
        Body(
            report_header(company, title, subtitle) if header else None,
            body,
            Div(t("reports.powered_by"), " ", A("celerp.com", href="https://celerp.com"), cls="report-footer"),
            Script("window.onload = function() { window.print(); }"),
        ),
    )


PRINT_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'Arial', sans-serif; font-size: 10pt; color: #111; background: white; padding: 20mm; }

/* Report header */
.report-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 8mm; padding-bottom: 4mm; border-bottom: 2px solid #111; }
.report-company-name { font-size: 14pt; font-weight: 700; margin-bottom: 2mm; }
.report-company-address, .report-company-taxid { font-size: 9pt; color: #555; line-height: 1.4; }
.report-title { font-size: 14pt; font-weight: 700; text-align: right; margin-bottom: 2mm; }
.report-subtitle { font-size: 9pt; color: #555; text-align: right; line-height: 1.4; }
.report-print-date { font-size: 8pt; color: #888; text-align: right; margin-top: 1mm; }

/* Sections */
.report-section { margin-bottom: 6mm; }
.report-section-title { font-size: 10pt; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: #333; border-bottom: 1px solid #ccc; padding-bottom: 1mm; margin-bottom: 2mm; }

/* Tables */
table { width: 100%; border-collapse: collapse; font-size: 9pt; }
thead th { background: #f5f5f5; font-weight: 700; text-align: center; padding: 1.5mm 2mm; border-bottom: 1px solid #ccc; }
/* A header over a right-aligned column is right-aligned too, matching the screen rule. */
thead th.cell--number, thead th.cell--right { text-align: right; }
tbody td { padding: 1.2mm 2mm; border-bottom: 1px solid #eee; }
td.cell--number, td.cell--right { text-align: right; }
/* Figures print in the typeface the screen gives them (--font-mono in app.css); the
   "--" empty mark keeps the body font, as on screen. */
td.cell--number, td.cell--money { font-family: "SF Mono", "Fira Code", "Cascadia Code", monospace; }
.cell-empty { font-family: 'Arial', sans-serif; }
td.cell--muted { color: #888; font-size: 8pt; }
td.cell--mono { font-family: 'Courier New', monospace; font-size: 8.5pt; }

/* Totals */
.section-total { font-weight: 700; text-align: right; padding: 1.5mm 2mm; border-top: 1px solid #999; font-size: 9.5pt; margin-top: 1mm; }
.report-subtotal, .report-total { text-align: right; padding: 2mm 2mm; border-top: 2px solid #333; font-size: 10pt; margin-bottom: 4mm; }
.net-profit--positive { color: #1a7a3c; }
.net-profit--negative { color: #b91c1c; }

/* Balance status */
.valuation-bar { margin-top: 4mm; display: flex; gap: 4mm; font-size: 9pt; }
.val-chip { background: #f5f5f5; padding: 1mm 3mm; border: 1px solid #ccc; border-radius: 2px; }
.val-chip--alert { background: #fef2f2; border-color: #f87171; color: #b91c1c; }

/* Trial balance summary */
.trial-summary { display: flex; gap: 6mm; margin-bottom: 4mm; font-size: 9.5pt; }

/* Page breaks */
.report-section { page-break-inside: avoid; }
/* Statement batch run: one subject per printed page */
.soa-page { break-after: page; }
.soa-page:last-child { break-after: auto; }

.report-footer { position: fixed; bottom: 0; left: 0; right: 0; padding: 2mm 20mm; border-top: 1px solid #ddd; font-size: 8pt; color: #aaa; text-align: center; background: white; }
.report-footer a { color: #aaa; text-decoration: none; }
/* The margin is the page's own, so every printed page keeps it, and the body runs
   the full printable width. The footer follows the content once, never over a row. */
@page { margin: 15mm; size: A4 portrait; }
@media print {
  body { padding: 0; }
  .report-section { page-break-inside: avoid; }
  .report-footer { position: static; margin-top: 6mm; padding: 2mm 0; }
}
"""
