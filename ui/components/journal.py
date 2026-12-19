# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The journal, rendered once for both books that read it.

The classical journal under /accounting and the extended journal under /reports are
two books of account and stay two: the first has one row per posting and ties line
for line to the ledger, the second splits a posting into a row per item sold and
cannot split a payment at all. What they share is everything around the rows, and it
used to be written twice: whether the foreign columns appear, how a money cell is
formatted, how the source document is linked, how a voided entry is styled, and what
the CSV export carries. That lives here, and the two shapes are the only thing the
callers still choose between.
"""

from __future__ import annotations

import re
from urllib.parse import quote_plus

from fasthtml.common import *

import ui.api_client as api
from celerp.services.money import EXCHANGE_RATE_DP, to_decimal
from ui.components.list_page import filter_field, filter_panel, select_field
from ui.components.report_kit import (
    fname_date, fx_line_amounts, href, je_source_label, period_subtitle,
)
from ui.components.shell import refusal_fix, toast_header
from ui.components.table import (
    EMPTY, bulk_toolbar, per_page_value, select_all_th, fmt_money, period_empty_note, searchable_select,
    server_pager,
)
from ui.i18n import doc_type_label, refusal_text, t
from ui.components.encode import as_js, call, safe_url

# What the journal can be narrowed by. The API takes these names and both books read
# them back under them, so a filtered page, its print sheet and its export cannot end
# up narrowing to different things.
JOURNAL_FILTER_KEYS = ("q", "account", "doc_type", "status", "min_amount", "max_amount")

# The rendered table's id, written once. The selection toolbar reads its rows
# through it and an action swaps the table it posted from, so the toolbar, the
# table and the response after a void all have to name the same element.
JOURNAL_TABLE_ID = "journal-table"


def journal_filters(request) -> dict:
    """The filters a request is asking for, blanks dropped.

    A cleared filter field submits empty, which means no filter; dropping it here
    keeps the export URLs and the API call free of parameters that say nothing.
    """
    out = {}
    for key in JOURNAL_FILTER_KEYS:
        value = (request.query_params.get(key) or "").strip()
        if value:
            out[key] = value
    return out


JOURNAL_PAGE_SIZE = 50


def journal_paging(request) -> tuple[int, int]:
    """The page of the journal a request asks for: its size and where it starts. The journal reads
    newest first, so offset 0 is the latest entries."""
    limit = min(500, per_page_value(request.query_params.get("limit"), JOURNAL_PAGE_SIZE))
    try:
        offset = max(0, int(request.query_params.get("offset") or 0))
    except ValueError:
        offset = 0
    return limit, offset


def journal_pager(base_url: str, carried: dict, filters: dict, data: dict, limit: int, offset: int):
    """The pager under a journal page. Its links keep the period and the filters, so a page is an
    address that can be shared."""
    return server_pager(offset, limit, int(data.get("total_entries") or 0),
                        lambda off, size: href(base_url, {**carried, **filters, "limit": size, "offset": off}))


def journal_filter_qs(filters: dict) -> str:
    """The filters as query-string tail, for the date bar to carry through.

    The date bar is its own GET form, so without this the act of changing the
    period would clear the filters the reader had set.
    """
    return "".join(f"&{k}={quote_plus(v)}" for k, v in filters.items() if v)


def _doc_type_options(lang: str | None = None) -> list[tuple[str, str]]:
    documents = ("invoice", "credit_note", "bill", "debit_note", "purchase_order")
    return ([(dt, doc_type_label(dt)) for dt in documents]
            + [("payment", t("acct.soa_kind_payment", lang)), ("manual", t("acct.source_manual", lang))])


def _status_options(lang: str | None = None) -> list[tuple[str, str]]:
    return [("posted", t("documents.gl_impact_posted", lang)), ("voided", t("doc.voided", lang))]


def journal_filter_words(filters: dict, lang: str | None = None) -> str:
    """The filters in words, for the page and the print sheet to state.

    Both read it from here, so a printed page says exactly what the screen it came
    from said, and neither can be mistaken for the whole book.
    """
    shown = {**dict(_doc_type_options(lang)), **dict(_status_options(lang))}
    words = []
    if q := filters.get("q"):
        words.append(f'{t("label.search", lang)} = "{q}"')
    for key, label_key in (("account", "label.account"), ("doc_type", "th.type"), ("status", "label.status"),
                           ("min_amount", "acct.filter_min_amount"), ("max_amount", "acct.filter_max_amount")):
        if value := filters.get(key):
            words.append(f"{t(label_key, lang)} = {shown.get(value, value)}")
    return f'{t("acct.filtered_totals", lang)}: {", ".join(words)}' if words else ""


def journal_print_subtitle(d_from: str, d_to: str, filters: dict,
                           lang: str | None = None) -> str:
    """A print sheet's subtitle: the period, and what it was narrowed to."""
    words = journal_filter_words(filters, lang)
    period = period_subtitle(d_from, d_to)
    return f"{period}  |  {words}" if words else period


def journal_export_name(stem: str, d_from: str, d_to: str, filters: dict) -> str:
    """An export filename, saying when the file is not the whole book.

    The filter values themselves cannot go in it: a filename lands in a
    Content-Disposition header and raw query text must never reach one, which is
    what `fname_date` exists for. A fixed suffix carries the fact instead, and the
    header row stays the single row a spreadsheet reads as column names.
    """
    tail = "_filtered" if filters else ""
    return f"{stem}_{fname_date(d_from)}_{fname_date(d_to)}{tail}.csv"


def journal_filter_bar(base_url: str, filters: dict, carried: dict,
                       accounts: list[dict] | None = None, lang: str | None = None) -> FT:
    """The journal's filters, on the shared filters panel, beside the date bar.

    One search box for free text, account codes and exact figures (a comma separates
    terms that OR together), then the filters that narrow by account, document type,
    status and amount.

    A GET form, so the filters live in the URL and a filtered journal can be linked,
    bookmarked and reloaded (GDR 2m). It carries the period as hidden fields for the
    same reason the date bar carries its non-date params: a GET form submits its own
    fields and nothing else, so applying a filter would otherwise reset the period.
    """
    # Escape clears the box; Enter submits the form (applies the search) natively,
    # since there is no scanner here that needs Enter to chain terms with a comma.
    keydown = (
        "if(event.key==='Escape'){this.value='';this.blur();event.preventDefault();}"
    )
    search = Input(type="search", name="q", value=filters.get("q", ""),
                   placeholder=t("acct.journal_search", lang),
                   title=t("acct.journal_search_hint", lang),
                   cls="form-input form-input--sm journal-search", onkeydown=keydown)
    all_accounts = t("older_stock.all_accounts", lang)
    chosen = filters.get("account", "")
    # Unchosen, the box is empty so typing searches; chosen, it offers the way back to all.
    account = searchable_select(
        "account",
        ([("", all_accounts)] if chosen else [])
        + [(a["code"], f'{a["code"]} {a.get("name", "")}') for a in accounts or []],
        value=chosen, placeholder=all_accounts,
        aria_label=t("label.account", lang), onchange=as_js(call("this.form.submit")),
    )

    def amount(name: str, label_key: str) -> FT:
        return filter_field(t(label_key, lang), Input(
            type="text", inputmode="decimal", name=name, value=filters.get(name, ""),
            cls="form-input form-input--sm"), field_id=f"filter-{name}")

    every = [("", t("doc.all", lang))]
    panel = filter_panel(
        base_url,
        filter_field(t("label.search", lang), search, field_id="filter-q", wide=True),
        filter_field(t("label.account", lang), account, field_id="filter-account"),
        select_field("doc_type", t("th.type", lang), every + _doc_type_options(lang),
                     filters.get("doc_type", ""), lang=lang),
        select_field("status", t("label.status", lang), every + _status_options(lang),
                     filters.get("status", ""), lang=lang),
        amount("min_amount", "acct.filter_min_amount"),
        amount("max_amount", "acct.filter_max_amount"),
        hidden=carried, reset_href=href(base_url, carried), show_apply=True, lang=lang,
    )
    # The panel's styles are scoped to .list-page.
    return Div(panel, cls="list-page mb-md")


async def journal_accounts(token: str) -> list[dict]:
    """The accounts the account filter offers, archived ones included: their entries are
    still in the books. An unreadable chart leaves the filter empty, not the page."""
    try:
        return (await api.get_chart(token)).get("items", [])
    except api.APIError as e:
        if e.status == 401:
            raise
        return []


def journal_rows(data: dict, *, items: bool, newest_first: bool = True) -> list[dict]:
    """A journal payload flattened to render-ready rows.

    With `items=False` an entry row of kind `entry` is followed by its postings of
    kind `line`, indented under it, which is how a book of account reads. With
    `items=True` every posting stands on its own row of kind `line`, carrying the
    date, source and memo of the entry it came from, because a report meant to be
    pulled apart by item cannot rely on a heading row above it.

    Entries come newest first, the order every journal screen shows them in;
    `newest_first=False` keeps the order the API returned, which is what the
    classical CSV export replays. Postings keep the order they were posted in either
    way: a reversed entry is still read top to bottom.

    Every row carries the entry's `status` and its source both ways: `source` for the
    screen, in the reader's language, and `source_csv` in English, so an export is
    the same file whoever downloads it.
    """
    out: list[dict] = []
    entries = list(data.get("entries", []))
    for entry in reversed(entries) if newest_first else entries:
        source = entry.get("source_doc") or {}
        module = entry.get("module_source") or {}
        shared = {
            "ts": str(entry.get("ts") or "")[:10],
            "je_id": entry.get("je_id", ""),
            "entry_no": entry.get("entry_no") or "",
            "doc_id": source.get("doc_id", ""),
            "doc_ref": source.get("doc_ref", ""),
            "href": module.get("href", ""),
            "source": (source.get("doc_ref") or source.get("doc_id") or module.get("label")
                       or je_source_label(entry)),
            "source_csv": (source.get("doc_ref") or source.get("doc_id") or module.get("label")
                           or je_source_label(entry, csv_export=True)),
            "memo": entry.get("memo", ""),
            "status": entry.get("status"),
            "items_status": entry.get("items_status"),
            "origin": entry.get("origin"),
        }
        if not items:
            out.append({
                **shared,
                "kind": "entry",
                "void_reason": str(entry.get("void_reason") or entry.get("reason") or "").strip(),
            })
        for line in entry.get("lines", []):
            out.append({**line, **shared, "kind": "line"})
    return out


# Every reason the code stores when it voids a journal entry, by the pattern it is written in:
# (pattern, translation key, key for when the named document has no number to show, parameter
# names in group order). The document group is shown by number, never by internal id.
_VOID_REASONS: tuple[tuple[re.Pattern, str, str | None, tuple[str, ...]], ...] = (
    (re.compile(r"Reversed: (\S+) voided"), "acct.void_reason_voided", None, ("doc",)),
    (re.compile(r"Reversed: (\S+) reverted to draft"), "acct.void_reason_reverted", None, ("doc",)),
    (re.compile(r"Reversed: (\S+) unvoided"), "acct.void_reason_unvoided", None, ("doc",)),
    (re.compile(r"Restored: (\S+) finalized again"), "acct.void_reason_restored", None, ("doc",)),
    (re.compile(r"Refund or application (\d+) of (\S+) undone"), "acct.void_reason_payment_undone", None,
     ("n", "doc")),
    (re.compile(r"Settled on its invoice: (\S+)"), "acct.void_reason_settled_on_invoice", None, ("doc",)),
    (re.compile(r"Reversed: (\S+) is held in the opening balances"), "acct.void_reason_in_opening", None,
     ("doc",)),
    (re.compile(r"Reversed: \S+ (\S+) stock adjustment undone"), "acct.void_reason_stock_adjustment_undone",
     None, ("doc",)),
    (re.compile(r"Reversed: supplier credit note (\S+) voided"), "acct.void_reason_supplier_note_voided",
     "acct.void_reason_supplier_note_voided_unnamed", ("doc",)),
    (re.compile(r"Voided by (.+)"), "acct.void_reason_voided_by", None, ("name",)),
    (re.compile(r"Depreciation (\S+) reversed"), "acct.void_reason_depreciation_reversed", None, ("period",)),
    (re.compile(r"Merge undone"), "acct.void_reason_merge_undone", None, ()),
    (re.compile(r"Import undone"), "acct.void_reason_import_undone", None, ()),
    (re.compile(r"Goods received undone"), "acct.void_reason_receipt_undone", None, ()),
    (re.compile(r"Reconciliation line unmatched"), "acct.void_reason_reconciliation_unmatched", None, ()),
    (re.compile(r"Undone"), "acct.void_reason_undone", None, ()),
    (re.compile(r"Correction undone"), "acct.void_reason_correction_undone", None, ()),
    (re.compile(r"Disposal undone"), "acct.void_reason_disposal_undone", None, ()),
    (re.compile(r"Transfer undone"), "acct.void_reason_transfer_undone", None, ()),
    (re.compile(r"Fund changed on the document this revenue is recognized from"),
     "acct.void_reason_recognition_fund_changed", None, ()),
    (re.compile(r"opening inventory amount updated"), "acct.void_reason_opening_inventory_updated", None, ()),
)

# What an internal id looks like in a stored reason: a prefixed entity id or a bare uuid.
_INTERNAL_ID = re.compile(r"[a-z_]+:\S+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _doc_number(ident: str, row: dict) -> str | None:
    """The number a reason's document reads by: the entry's own document's number, a list's
    reference (a list's id is its reference), or the text itself when it is not an id. None
    when it is an internal id with no number to show."""
    doc_id, number = row.get("doc_id") or "", row.get("doc_ref") or ""
    if ident == doc_id:
        return number if number and number != doc_id else None
    if ident.startswith("list:"):
        return ident.removeprefix("list:")
    return None if _INTERNAL_ID.fullmatch(ident) else ident


def _void_reason_text(row: dict) -> str:
    """The reason an entry was voided, in the reader's language and naming the document by
    its number. Reasons are stored in English with the internal document id: each pattern the
    code writes reads through its translation; any other text (typed by a person) is shown as
    written, with the entry's document id swapped for its number."""
    reason = row.get("void_reason") or ""
    for pattern, key, unnamed_key, names in _VOID_REASONS:
        found = pattern.fullmatch(reason)
        if not found:
            continue
        params = dict(zip(names, found.groups()))
        if "doc" in params:
            number = _doc_number(params["doc"], row)
            if number is None and unnamed_key:
                return t(unnamed_key)
            params["doc"] = number or t("acct.void_reason_the_document")
        return t(key, **params)
    doc_id, number = row.get("doc_id") or "", row.get("doc_ref") or ""
    return reason.replace(doc_id, number) if doc_id and number else reason


def _voided(row: dict) -> bool:
    return row.get("status") == "void"


def _row(cells: list, row: dict, *, data_row: bool = False, posted: bool = False) -> FT:
    """A table row, dimmed when the entry behind it was voided.

    The class attribute is written only when there is a class, so an ordinary row
    renders exactly as it did before this was shared. `data_row` marks the rows a
    selection counts: one per entry, never one per posting. `posted` marks the entry
    just posted, and scrolls it into view.
    """
    classes = " ".join(c for c in ("data-row" if data_row else "",
                                   "payment-voided" if _voided(row) else "",
                                   "journal-row--posted" if posted else "") if c)
    if posted:
        return Tr(*cells, cls=classes, id="journal-posted-entry")
    return Tr(*cells, cls=classes) if classes else Tr(*cells)


def _source_cell(row: dict):
    """The source document or module record, linked when the books still hold it."""
    if row.get("doc_id"):
        return A(row["source"], href=f"/docs/{row['doc_id']}", cls="drilldown-link")
    if row.get("href"):
        return A(row["source"], href=safe_url(row["href"]), cls="drilldown-link")
    return row["source"]


def posting_money(val, currency: str | None) -> str:
    """A money cell, blank when that side of the posting is unused.

    A journal is read down one money column at a time, so the unused side is left
    empty rather than marked; the general ledger and the trial balance leave it the
    same way.
    """
    return fmt_money(val, currency) if val and to_decimal(val, tolerant=True) else ""


def money_or_empty(val, currency: str | None) -> str:
    """An item attribute cell, `--` when the item has no such figure.

    An attribute is not a posting: a row with no unit price has none to show, and
    saying so beats a blank cell that reads as one that failed to load.
    """
    return fmt_money(val, currency) if val and to_decimal(val, tolerant=True) else EMPTY


def fmt_exchange_rate(rate) -> str:
    """An exchange rate is a ratio, not an amount: no currency symbol, and trailing
    zeros trimmed so 35 reads as 35 and 0.00001117318 keeps every digit the author
    typed."""
    try:
        s = f"{float(rate):,.{EXCHANGE_RATE_DP}f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return ""
    return s or "0"


def _select_cell(row: dict, selectable: bool) -> FT:
    """The selection box for one entry, or the empty cell under it.

    A selection is of entries, not of postings: a void acts on an entry, and one
    entry can hold a dozen postings. So the box sits on the entry's first row and
    the rows beneath it keep the column and leave it empty, which is also what
    makes the count read entries. A voided entry has nothing left to void, so it
    keeps the column and leaves it empty too.
    """
    if not selectable or row.get("status") != "posted":
        return Td("", cls="col-checkbox")
    return Td(Input(type="checkbox", cls="bulk-select", name="selected",
                    value=row.get("je_id", "")), cls="col-checkbox")


def journal_bulk_toolbar(params: dict, carried: dict, *, items: bool = False) -> FT:
    """The selection toolbar over a journal: void what is ticked, with a reason.

    The reason is a field in the bar rather than a popup, so voiding a batch is
    entered on the page like every other routine entry (GDR 2f). It stays out of
    the way until it is wanted: picking "void" from the action list reveals the
    optional reason below the bar with its own confirm button, rather than firing
    the void the instant the action is chosen. The confirm step states how many
    entries are about to be struck, because a mis-ticked box in a long journal is
    the mistake worth catching before the write, not after: a void stays on the
    record and the way back from a wrong one is another entry.

    The period and the filters travel in the URL so the answer can re-read exactly
    the journal the reader was looking at, and the preset travels with them so the
    way back to the whole book still moves with the year rather than freezing into
    the dates the preset happens to mean today. `items` says which of the two books
    is asking, because that is what the answer has to render.
    """
    esc = ("if(event.key==='Escape'){this.value='';this.blur();"
           "event.preventDefault();}")
    post_url = href("/accounting/journal/bulk-void", {
        **params,
        **({"preset": carried["preset"]} if carried.get("preset") else {}),
        **({"items": "1"} if items else {}),
    })
    return bulk_toolbar(
        JOURNAL_TABLE_ID,
        [{"value": "void", "label": t("acct.bulk_void"), "method": "post",
          "url": post_url, "confirm": t("acct.bulk_void_confirm"), "fields": True}],
        fields=[Input(type="text", name="reason",
                      cls="form-input form-input--sm bulk-field bulk-field--reason",
                      placeholder=t("acct.void_reason_optional"), onkeydown=esc)],
    )


def journal_void_toast(result: dict) -> dict:
    """The toast header to send after a void, read from the API's own answer.

    Both void paths report through here, so one entry and forty are described the
    same way. Refusals are stated with the count and the API's own words for why,
    and the refreshed table below says which entries they were: those are the ones
    still standing unstruck. The whole thing is an error the moment anything was
    refused, so a batch that half worked cannot be read as a batch that worked.

    What was voided is counted from the per-entry answers rather than read from the
    count beside them, so the sentence and the rows it describes come from the same
    facts.
    """
    results = result.get("results") or []
    refused = [r for r in results if r.get("status") != "void"]
    message = t("acct.bulk_void_result", n=len(results) - len(refused))
    if refused:
        reasons = " ".join(dict.fromkeys(
            refusal_text(r.get("detail")).strip() for r in refused if r.get("detail")))
        key = "acct.bulk_void_refused_one" if len(refused) == 1 else "acct.bulk_void_refused"
        message = f"{message} {t(key, n=len(refused), reasons=reasons)}"
    links = [fix for fix in (refusal_fix(r.get("detail")) for r in refused) if fix]
    return toast_header(message.strip(), "error" if refused else "success",
                        action=[dict(f) for f in dict.fromkeys(tuple(f.items()) for f in links)] or None)


FUND_CHANGE_PATH = "/accounting/journal/fund-change"


def _entry_cells(row: dict, has_fx: bool, change_fund: dict | None = None) -> list:
    """The heading row of an entry: what it is, with the figures left to its lines.
    ``change_fund`` (the view's params) offers Change fund on a posted entry from outside,
    opening its panel under the row."""
    memo_bits: list = [Span(row.get("memo", ""))] if row.get("memo") else []
    if _voided(row):
        reason = _void_reason_text(row)
        memo_bits.append(Span(f"{t('doc.voided')}: {reason}" if reason else t("doc.voided"),
                              cls="badge badge--void"))
    elif change_fund is not None and row.get("origin") and row.get("status") == "posted":
        memo_bits.append(Button(t("fund.change"), type="button", cls="btn btn--ghost btn--xs",
                                hx_get=href(FUND_CHANGE_PATH, {"je": row["je_id"], **change_fund}),
                                hx_target="closest tr", hx_swap="afterend"))
    cells = [
        Td(row["ts"], cls="cell--mono"),
        Td(row.get("entry_no", ""), cls="cell--mono"),
        Td(_source_cell(row)),
        Td(*memo_bits, cls="cell--muted"),
        Td("", cls="cell--number"),
        Td("", cls="cell--number"),
    ]
    if has_fx:
        # The currency and rate belong to the line, not the entry: one entry may
        # settle an invoice in one currency with cash in another. The entry row
        # leaves the foreign columns empty and each line states its own.
        cells += [
            Td("", cls="cell--number"),
            Td("", cls="cell--number"),
            Td("", cls="cell--number"),
        ]
    return cells


def _line_cells(row: dict, currency: str | None, has_fx: bool) -> list:
    """One posting under its entry heading: the account, and the amount."""
    debit = to_decimal(row.get("debit"))
    credit = to_decimal(row.get("credit"))
    cells = [
        Td(""),
        Td(""),
        Td(""),
        Td(f"{row.get('account', '')} {row.get('name', '')}".strip(),
           style="padding-left:2rem"),
        Td(posting_money(debit, currency), cls="cell--number"),
        Td(posting_money(credit, currency), cls="cell--number"),
    ]
    if has_fx:
        fx_debit, fx_credit = fx_line_amounts(debit, credit, row)
        fx_currency = row.get("fx_currency")
        # A foreign column with nothing in it reads `--` here, never blank, so a
        # base-currency line inside a mixed entry is visibly a line with no foreign
        # amount rather than one that failed to load. The extended journal leaves the
        # same cell blank: there every row is a posting of its own, so an empty
        # foreign column is read as the column being unused, not as a gap in a row.
        cells += [
            Td(fmt_money(fx_debit, fx_currency) if fx_debit else EMPTY, cls="cell--number"),
            Td(fmt_money(fx_credit, fx_currency) if fx_credit else EMPTY, cls="cell--number"),
            Td(fmt_exchange_rate(row.get("fx_rate")) if row.get("fx_rate") else EMPTY,
               cls="cell--number cell--mono"),
        ]
    return cells


# The two facts that leave a posting without item detail a reader can act on. A
# `no_items` posting (a payment, a fulfilment cost movement, a manual entry) simply
# never had items and gets no marker: an entry that never had items is not one whose
# items were withheld. `expanded` shows its items on the line.
_WITHHELD_NOTES = {
    "untied": "acct.items_untied",
    "no_document": "acct.items_no_document",
}


def _item_or_note(row: dict) -> FT:
    """The item this posting was for, or a marked `--` saying why it is not shown.

    A posting with an item names it. One without either never had an item, in which
    case the cell is a plain `--`, or its item detail was withheld for a reason the
    reader can act on, in which case the `--` carries that reason as a tooltip on the
    row itself rather than in a note piled at the top of the page.
    """
    item = row.get("item")
    if item:
        return item
    note = _WITHHELD_NOTES.get(row.get("items_status") or "")
    if note:
        return Span(EMPTY, cls="item-note", title=t(note))
    return EMPTY


def _item_cells(row: dict, currency: str | None, has_fx: bool) -> list:
    """One posting standing on its own, with what was sold on it."""
    debit = to_decimal(row.get("debit"))
    credit = to_decimal(row.get("credit"))
    fx_debit, fx_credit = fx_line_amounts(debit, credit, row)
    fx_currency = row.get("fx_currency")
    qty = to_decimal(row.get("quantity"), tolerant=True)
    cells = [
        Td(row["ts"], cls="cell--mono"),
        Td(row.get("entry_no", ""), cls="cell--mono"),
        Td(_source_cell(row)),
        Td(_item_or_note(row)),
        Td(f"{row.get('account', '')} {row.get('name', '')}".strip()),
        Td(row.get("memo", ""), cls="cell--muted"),
        Td(fx_currency or currency or EMPTY, cls="cell--mono"),
        Td(f"{qty.normalize():f}" if qty else EMPTY, cls="cell--number"),
        Td(money_or_empty(row.get("unit_price"), fx_currency or currency), cls="cell--number"),
        Td(posting_money(debit, currency), cls="cell--number"),
        Td(posting_money(credit, currency), cls="cell--number"),
    ]
    if has_fx:
        cells += [
            Td(posting_money(fx_debit, fx_currency), cls="cell--number"),
            Td(posting_money(fx_credit, fx_currency), cls="cell--number"),
        ]
    return cells


def _headers(*, items: bool, has_fx: bool, select: bool) -> list:
    """The header row. Headers over figures are right-aligned, above the digits they
    name (HTML/CSS 4a)."""
    if items:
        headers = [
            Th(t("th.date")),
            Th(t("th.number")),
            Th(t("th.source")),
            Th(t("th.item")),
            Th(t("th.account")),
            Th(t("th.description")),
            Th(t("th.currency")),
            Th(t("th.quantity"), cls="cell--number"),
            Th(t("th.unit_price"), cls="cell--number"),
            Th(t("th.debit"), cls="cell--number"),
            Th(t("th.credit"), cls="cell--number"),
        ]
    else:
        headers = [
            Th(t("th.date")),
            Th(t("th.number")),
            Th(t("th.source")),
            Th(t("th.description")),
            Th(t("th.debit"), cls="cell--number"),
            Th(t("th.credit"), cls="cell--number"),
        ]
    if has_fx:
        headers += [Th(t("th.fx_debit"), cls="cell--number"),
                    Th(t("th.fx_credit"), cls="cell--number")]
        if not items:
            # The classical journal states the rate it posted at. The extended
            # journal does not: its rows are split by item, and a rate repeated down
            # every split of one posting reads as several rates.
            headers.append(Th(t("th.rate"), cls="cell--number"))
    if select:
        headers.insert(0, select_all_th())
    return headers


def journal_table(rows: list[dict], *, items: bool, currency: str | None = None,
                  params: dict | None = None,
                  filtered: bool = False, select: bool = False,
                  period: tuple[str, str, str] | None = None, change_fund: bool = False,
                  posted: str | None = None) -> FT:
    """The journal as a table, in whichever of its two shapes the caller asked for.

    `params` is the view the reader is looking at, carried into the selection
    toolbar so an action taken on a selection returns them to the same view.
    `select` adds the selection column the bulk toolbar reads, which the print
    sheets do without: there is nothing to tick on paper. `filtered` is what the
    payload said about itself, so an empty answer says which kind of empty it is: a
    period with no entries in it, or filters that matched none of the entries there
    are. `period` is the (from, to, All time url) window on screen, so an empty
    period names itself and offers All time. `change_fund` offers Change fund on each
    posted entry from outside. `posted` is the id of the entry just posted, whose heading
    row is marked so the reader finds it on the page.
    """
    if not rows:
        if filtered:
            return P(t("acct.no_matches"), cls="empty-state")
        return period_empty_note(period) or P(t("acct.no_journal_entries"), cls="empty-state")
    # The foreign columns appear only when the period actually holds a foreign
    # transaction, so a single-currency journal stays as narrow as it has always been.
    has_fx = any(r.get("fx_currency") for r in rows)
    params = params or {}

    body = []
    seen_entries: set[str] = set()
    for row in rows:
        # In the extended journal every row is a posting, so the entry's first row
        # stands in for it and carries the box; in the classical journal the entry
        # has a heading row of its own.
        first_of_entry = row.get("je_id", "") not in seen_entries
        seen_entries.add(row.get("je_id", ""))
        if items:
            cells = _item_cells(row, currency, has_fx)
            if select:
                cells.insert(0, _select_cell(row, first_of_entry))
            body.append(_row(cells, row, data_row=select and first_of_entry))
            continue
        if row["kind"] == "entry":
            cells = _entry_cells(row, has_fx, params if change_fund else None)
            if select:
                cells.insert(0, _select_cell(row, True))
            body.append(_row(cells, row, data_row=select, posted=bool(posted) and row.get("je_id") == posted))
            continue
        cells = _line_cells(row, currency, has_fx)
        if select:
            cells.insert(0, _select_cell(row, False))
        body.append(_row(cells, row))

    return Table(
        Thead(Tr(*_headers(items=items, has_fx=has_fx, select=select))),
        Tbody(*body),
        # On screen (where rows are selected) the header stays at the top of the scrolling rows.
        cls="data-table sticky-head" if select else "data-table", id=JOURNAL_TABLE_ID,
    )


def journal_csv_rows(data: dict, *, items: bool, currency: str = "") -> list[list]:
    """The journal as CSV rows, header first.

    The two exports carry different columns, because they are exports of two
    different books, but every figure in them is derived here so an exported column
    cannot drift from the rendered one it came from. A zero foreign amount is not a
    figure anybody typed, so it exports as a blank cell with no currency claimed for
    it and no rate.
    """
    if items:
        out = [["date", "entry_id", "source_ref", "item", "account_code", "account_name",
                "memo", "quantity", "unit_price", "debit", "credit", "fx_currency",
                "fx_debit", "fx_credit", "status"]]
    else:
        out = [["date", "entry_id", "source_ref", "memo", "account_code", "account_name",
                "debit", "credit", "currency", "fx_currency", "fx_debit", "fx_credit",
                "exchange_rate", "status"]]
    # The extended journal exports newest first, as its screen shows it: it is read
    # as the report it came from. The classical journal exports in the order the API
    # returns, oldest first, because an auditor replays a book of account forwards.
    rows = [r for r in journal_rows(data, items=items, newest_first=items)
            if r["kind"] == "line"]
    for row in rows:
        debit = to_decimal(row.get("debit"))
        credit = to_decimal(row.get("credit"))
        fx_d, fx_c = fx_line_amounts(debit, credit, row)
        fx_debit = fx_d if fx_d else ""
        fx_credit = fx_c if fx_c else ""
        has_amount = fx_debit != "" or fx_credit != ""
        fx_currency = (row.get("fx_currency") or "") if has_amount else ""
        if items:
            out.append([
                row["ts"], row.get("je_id", ""), row["source_csv"], row.get("item") or "",
                row.get("account", ""), row.get("name", ""), row.get("memo", ""),
                row.get("quantity") if row.get("quantity") else "",
                row.get("unit_price") if row.get("unit_price") else "",
                debit, credit, fx_currency, fx_debit, fx_credit, row.get("status") or "",
            ])
        else:
            rate = (row.get("fx_rate") or "") if has_amount else ""
            out.append([
                row["ts"], row.get("je_id", ""), row["source_csv"], row.get("memo", ""),
                row.get("account", ""), row.get("name", ""), debit, credit, currency,
                fx_currency, fx_debit, fx_credit, rate or "", row.get("status") or "",
            ])
    return out
