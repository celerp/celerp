# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Documents CSV import (Invoices, POs, Quotes, etc.)."""

from __future__ import annotations

import csv
import io
from collections import Counter, OrderedDict
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from celerp.services.money import document_line_amount, money_total, round_money, to_decimal, to_stored_float
from ui.api_client import APIError
from ui.components.shell import base_shell, page_header, page_title
from ui.components.table import EMPTY, breadcrumbs, display_enum, doc_href, fmt_money, format_value, searchable_select
from ui.config import get_token as _token
from ui.routes.import_progress import background_import
from ui.routes.csv_import import (
    MAX_QUESTIONS,
    finite_float,
    CsvImportSpec,
    cell_number,
    discard_import_csv,
    import_upload_form,
    resolve_import_csv,
    import_result_panel,
    import_notes,
    import_numbered,
    import_upload_page,
    serve_mapped_import_steps,
)
from ui.i18n import get_lang, refusal_text, t
from celerp.services.auto_je import IMPORTED_ISSUE_STATUSES, SUPPLIER_NUMBERED
from ui.components.encode import safe_url
from ui.components.funds import fund_options


_DOC_IMPORT_SPEC = CsvImportSpec(
    cols=[
        "doc_type", "doc_number", "date", "due_date",
        "contact_name", "total", "amount_outstanding", "status",
        "line_sku", "line_barcode", "line_stone_type",
        "line_weight_ct", "line_qty", "line_unit_price", "line_total_price", "line_cost_basis",
    ],
    required={"doc_type", "doc_number"},
    type_map={"total": finite_float, "amount_outstanding": finite_float, "line_total_price": finite_float,
               "line_unit_price": finite_float, "line_weight_ct": finite_float, "line_qty": finite_float},
)
# The translated name of each document import target.
_DOC_IMPORT_LABEL_KEYS = {
    "doc_type": "import.field.doc_type", "doc_number": "field.doc_number", "date": "field.issue_date",
    "due_date": "field.due_date", "contact_name": "field.contact_name", "total": "field.total",
    "amount_outstanding": "field.amount_outstanding", "status": "field.status",
    **{col: f"import.field.{col}" for col in (
        "line_sku", "line_barcode", "line_stone_type", "line_weight_ct",
        "line_qty", "line_unit_price", "line_total_price", "line_cost_basis")},
}


def _group_documents(rows: list[dict], currency: str | None) -> tuple[OrderedDict, dict]:
    """The documents in the spreadsheet, keyed by (doc_type, doc_number): one row per line
    item, the document's own fields taken from its first row; and, by the same key, the notes
    on each document something was filled in or read differently on (_settle_document). Rows with one number and different contacts are
    different documents: the first has the plain key, each later one its contact after the
    number. A row without a contact belongs to the document above it with its number."""
    doc_map: OrderedDict = OrderedDict()
    contacts: dict[tuple, dict[str, tuple]] = {}  # each number's keys, by contact
    above: dict[tuple, tuple] = {}
    for r in rows:
        doc_type = str(r.get("doc_type", "")).strip().lower()
        doc_number = str(r.get("doc_number", "")).strip()
        if not doc_type or not doc_number:
            continue
        numbered = key = (doc_type, doc_number)
        named = contacts.setdefault(numbered, {})
        if contact := _contact_key(r.get("contact_name")):
            key = named.setdefault(contact, (doc_type, f"{doc_number}:{contact}") if named else numbered)
        else:
            key = above.get(numbered, numbered)
        above[numbered] = key
        try:
            _group_row(doc_map, key, r)
        except APIError as e:
            _refuse_figure(doc_map, key, doc_number, e)
    notes: dict = {}
    for key, doc in doc_map.items():
        try:
            if "refusal" not in doc and (said := _settle_document(doc, currency)):
                notes[key] = said
        except APIError as e:
            _refuse_figure(doc_map, key, doc["doc_number"], e)
    for (doc_type, doc_number), named in contacts.items():
        if len(named) > 1 and doc_type in SUPPLIER_NUMBERED:
            said = t("docs_import.number_shared", number=doc_number, n=len(named),
                     contacts=", ".join(str(doc_map[key].get("contact_name") or EMPTY) for key in named.values()))
            for key in named.values():
                notes.setdefault(key, []).append(said)
    return doc_map, notes


def _contact_key(name) -> str:
    """A contact's name as documents with one number are told apart by it."""
    return " ".join(str(name or "").split()).lower()


def _refuse_figure(doc_map: OrderedDict, key: tuple, doc_number: str, e: APIError) -> None:
    """Refuse the document a figure the books cannot keep belongs to, naming the figure."""
    doc_type = key[0]
    doc_map.setdefault(key, {"doc_type": doc_type, "doc_number": doc_number, "line_items": []})
    doc_map[key]["refusal"] = t("import.record_refused", entity_id=doc_number, refusal=api.error_message(e))


def _settle_document(doc: dict, currency: str | None) -> list[str]:
    """Fill in what the file leaves out of a document and settle what it contradicts, as the
    review shows it and the import sends it: the notes saying so. A document whose figures
    cannot stand gets its ``refusal`` instead."""
    written = doc["status"]
    notes = [_settle_quantities(doc), _settle_status(doc), _settle_total(doc, currency),
             _settle_owed(doc, written, currency)]
    return [] if "refusal" in doc else [n for n in notes if n]


def _as_draft(doc: dict) -> None:
    """Bring a document in as a draft, which books nothing and owes nothing yet."""
    doc["status"] = "draft"
    doc.pop("amount_outstanding", None)


def _settle_quantities(doc: dict) -> str | None:
    """Fill in the quantity of each line the file gives none: the line's amount over its unit
    price where that comes out exactly, else 1. The note says on how many lines."""
    missing = [line for line in doc["line_items"] if line["quantity"] is None]
    for line in missing:
        amount, price = (to_decimal(line.get(k) or 0) for k in ("line_total", "unit_price"))
        quantity = round(amount / price, 3) if price else 0
        line["quantity"] = float(quantity) if quantity > 0 and quantity * price == amount else 1.0
    return t("docs_import.quantity_filled_in", number=doc["doc_number"], n=len(missing)) if missing else None


def _settle_total(doc: dict, currency: str | None) -> str | None:
    """Check the document's total against its lines, as the file gives both. A total the file
    leaves blank is taken from the lines when every line has an amount, else from what an unpaid
    document still owes; with neither, the document comes in at 0 and as a draft, so the books
    never hold an issued document of an unknown amount. A total the lines contradict is kept as
    the file gives it. The note says so, for the review and the result. No note when the lines
    agree with the total, or when some line has no amount to add up."""
    given = doc["total"]
    amounts = [document_line_amount(line, currency) for line in doc["line_items"]]
    lines = money_total(amounts, currency) if amounts and None not in amounts else None
    if given is None and lines is not None:
        doc["total"] = to_stored_float(lines, what="field.total")
        return t("docs_import.total_from_lines", number=doc["doc_number"], lines=fmt_money(lines, currency))
    if given is None:
        status = _STATUS_ALIASES.get(doc["status"], doc["status"])
        if status in _OPEN_STATUSES and (owed := doc.get("amount_outstanding")):
            doc["total"] = owed
            return t("docs_import.total_from_outstanding", number=doc["doc_number"],
                     outstanding=fmt_money(owed, currency))
        doc["total"] = 0.0
        if status in IMPORTED_ISSUE_STATUSES.get(doc["doc_type"], ()):
            _as_draft(doc)
        return t("docs_import.total_unknown", number=doc["doc_number"], status=display_enum(doc["status"]))
    if lines is None or (total := round_money(given, currency)) == lines:
        return None
    return t("docs_import.total_differs", number=doc["doc_number"], total=fmt_money(total, currency),
             lines=fmt_money(lines, currency), difference=fmt_money(abs(total - lines), currency))


# A document line's fields and the file columns they come from: what names it, and its figures.
_LINE_NAMES = {"sku": "line_sku", "barcode": "line_barcode", "description": "line_stone_type"}
_LINE_FIGURES = {"weight": "line_weight_ct", "quantity": "line_qty", "unit_price": "line_unit_price",
                 "line_total": "line_total_price", "cost_basis": "line_cost_basis"}


def _group_row(doc_map: OrderedDict, key: tuple, r: dict) -> None:
    """Add one spreadsheet row to its document in ``doc_map``."""
    if key not in doc_map:
        doc_map[key] = {
            "doc_type": key[0],
            "doc_number": str(r["doc_number"]).strip(),
            "issue_date": str(r.get("date", "")).strip() or None,
            "due_date": str(r.get("due_date", "")).strip() or None,
            "contact_name": str(r.get("contact_name", "")).strip() or None,
            "total": cell_number(r, "total"),
            "status": str(r.get("status", "")).strip().lower() or "draft",
            "line_items": [],
        }
        outstanding = cell_number(r, "amount_outstanding")
        if outstanding is not None:
            doc_map[key]["amount_outstanding"] = outstanding
    elif not doc_map[key].get("contact_name"):
        doc_map[key]["contact_name"] = str(r.get("contact_name", "")).strip() or None
    names = {field: text for field, col in _LINE_NAMES.items() if (text := str(r.get(col) or "").strip())}
    figures = {field: value for field, col in _LINE_FIGURES.items() if (value := cell_number(r, col)) is not None}
    if names or any(figures.values()):  # a line of zeros alone, with nothing named, says nothing
        doc_map[key]["line_items"].append({"quantity": None, **names, **figures})


# Document types whose money the import books (receivable or payable), and the statuses a
# file may give each: not issued, or issued in a status the file's columns can back. Goods
# received on a bill come in through Receive Goods, which the file cannot carry.
_SETTLED_DOC_TYPES = ("invoice", "credit_note", "bill")
_GOODS_STATUSES = frozenset({"received", "partially_received"})
_OPEN_STATUSES = frozenset({"sent", "final", "awaiting_payment"})
_FILE_STATUSES: dict[str, frozenset[str]] = {
    doc_type: frozenset({"draft", "void"}) | (IMPORTED_ISSUE_STATUSES[doc_type] - _GOODS_STATUSES)
    for doc_type in _SETTLED_DOC_TYPES
}
# Statuses other systems export for an open document, read as the open status they mean:
# the whole total is still owed. Overdue is never stored; the app reads it from the due date.
_STATUS_ALIASES = {"unpaid": "awaiting_payment", "overdue": "awaiting_payment"}


def _settle_status(doc: dict) -> str | None:
    """Read the status the file gives a document that posts: unpaid and overdue as awaiting
    payment (_STATUS_ALIASES), and one the file's columns cannot back as a draft, named in the
    note. What such a document still owes does not say which status was meant: a cancelled one
    owing nothing was not paid."""
    allowed = _FILE_STATUSES.get(doc["doc_type"])
    if allowed is None:
        return None
    written = doc["status"]
    doc["status"] = _STATUS_ALIASES.get(written, written)
    if doc["status"] in allowed:
        return None
    _as_draft(doc)
    return t("docs_import.status_as_draft", number=doc["doc_number"], status=display_enum(written))


def _settle_owed(doc: dict, written: str, currency: str | None) -> str | None:
    """Fill in what an issued document owes and has been paid. Paid means nothing is outstanding,
    partial means part of the total is, and an open status owes the whole total (a blank amount
    outstanding is read that way). Where the amount outstanding contradicts the status, it decides
    which of the three the document is, and the note names the status ``written`` in the file; a
    part-paid document that does not say what it owes comes in as a draft. An amount outstanding
    below 0 or above the total refuses the document."""
    from celerp.services.auto_je import imported_issue_kind

    if doc["doc_type"] not in _FILE_STATUSES or imported_issue_kind(doc) is None:
        return None
    status, number, given = doc["status"], doc["doc_number"], doc.get("amount_outstanding")
    if status == "partial" and given is None:
        _as_draft(doc)
        return t("docs_import.partial_unknown", number=number, status=display_enum(written))
    total = to_decimal(doc["total"])
    outstanding = to_decimal(given) if given is not None else (Decimal(0) if status == "paid" else total)
    # a NaN never compares
    if not (total.is_finite() and outstanding.is_finite() and 0 <= outstanding <= total):
        doc["refusal"] = t("doc_import.status_figures_disagree", number=number, outstanding=given, total=doc["total"])
        return None
    try:  # the paid figure is worked out, so it is stored only as it is (money.to_stored_float)
        doc["amount_paid"] = to_stored_float(total - outstanding, what="label.paid")
    except HTTPException as e:
        doc["refusal"] = t("import.record_refused", entity_id=number, refusal=refusal_text(e.detail))
        return None
    doc["amount_outstanding"] = to_stored_float(outstanding)
    proved = "paid" if outstanding == 0 else "partial" if outstanding < total else "awaiting_payment"
    if status == proved or (proved == "awaiting_payment" and status in _OPEN_STATUSES):
        return None
    doc["status"] = proved
    return t("docs_import.status_from_outstanding", number=number, status=display_enum(written),
             outstanding=fmt_money(outstanding, currency), total=fmt_money(total, currency),
             read_as=display_enum(proved))


def _settled(doc: dict) -> bool:
    """Whether an issued document reads paid or part paid. The file does not say when or into which
    account that was paid, so it cannot be recorded now: the import could only book the whole total
    as still owed, or a payment that never happened."""
    from celerp.services.auto_je import imported_issue_kind

    return doc["status"] in ("paid", "partial") and imported_issue_kind(doc) in _SETTLED_DOC_TYPES


def _settled_record_now(doc: dict, treatment: str) -> str | None:
    """Why a paid or part-paid document cannot enter the books as chosen, or None."""
    if not _settled(doc) or (treatment or ("" if doc["doc_type"] == "bill" else "record_now")) != "record_now":
        return None
    return t("doc_import.settled_record_now", number=doc["doc_number"], status=doc["status"])


# The form field carrying a document's treatment, and the treatments the import accepts.
# ``ref`` is the document's place in _group_documents: its number, with its contact when the
# file has the number for more than one.
_TREATMENT_FIELD = "treatment:{doc_type}:{ref}"
# Past MAX_QUESTIONS documents, one field carries the treatment of every further document of one
# type, one settled state and one treatment offered; the opening balance date it was offered by
# travels along, so Import finds the same groups the review showed.
_TREATMENT_REST_FIELD = "treatment_rest:{doc_type}:{settled}:{offered}"
_TREATMENT_OPENING_FIELD = "treatment_opening"
_TREATMENTS = (("opening_balances", "docs_import.treatment_opening"),
               ("record_now", "docs_import.treatment_record_now"))


def _iso_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _prefilled(data: dict, opening: date | None) -> str:
    """The treatment offered for a document that posts: by its date against the opening
    balance date when both are known. A date the file gives but that cannot be read leaves
    any document to be chosen. With no date to compare, none for a bill (the import refuses
    it until one is chosen) and Record it now for an invoice or credit note, as the import
    does when it is not told. Never Record it now for a paid or part-paid one (_settled)."""
    given = data.get("issue_date")
    dated = _iso_date(given)
    if given and dated is None:
        return ""
    if opening is not None and dated is not None and dated <= opening:
        return "opening_balances"
    if _settled(data) or (data["doc_type"] == "bill" and (opening is None or dated is None)):
        return ""
    return "record_now"


def _rest_field(doc: dict, opening: date | None) -> str:
    return _TREATMENT_REST_FIELD.format(doc_type=doc["doc_type"], settled="settled" if _settled(doc) else "open",
                                        offered=_prefilled(doc, opening) or "ask")


def _chosen_treatment(form, doc: dict) -> str:
    """The treatment ``form`` gives a document: its own choice, or its group's when the review
    did not list it."""
    field = _TREATMENT_FIELD.format(**doc)
    if field not in form:
        field = _rest_field(doc, _iso_date(form.get(_TREATMENT_OPENING_FIELD)))
    return str(form.get(field) or "")


def _newest_first(docs: list[dict]) -> list[dict]:
    return sorted(docs, key=lambda d: (_iso_date(d.get("issue_date")) is not None, _iso_date(d.get("issue_date")) or date.min),
                  reverse=True)


def _treatment_choice(docs: list[dict], opening: date | None, submitted) -> FT | str:
    """Per document that posts (a bill, invoice or credit note), newest first, how it enters
    the books: what the user already chose when the review is shown again (``submitted``),
    otherwise pre-filled from the company's opening balance date. Only the newest MAX_QUESTIONS
    are listed; the others are chosen by group (_rest_field). Empty when none posts."""
    from celerp.services.auto_je import imported_issue_kind

    docs = [d for d in docs if imported_issue_kind(d) in ("bill", "invoice", "credit_note")]
    if not docs:
        return ""
    known = {"", *(value for value, _ in _TREATMENTS)}

    def _row(d: dict, field: str, name: str, dated: str) -> FT:
        chosen = submitted.get(field) if submitted.get(field) in known else _prefilled(d, opening)
        return Tr(
            Td(display_enum(d["doc_type"])),
            Td(name),
            Td(dated or EMPTY),
            Td(Select(
                Option(EMPTY, value="", selected=chosen == ""),
                *[Option(t(key), value=value, selected=chosen == value) for value, key in _TREATMENTS],
                name=field,
                cls="form-input cell-input--select",
            ), P(t("docs_import.settled_choice"), cls="import-hint") if _settled(d) else ""),
        )

    docs = _newest_first(docs)
    rest: dict[str, list[dict]] = {}
    for d in docs[MAX_QUESTIONS:]:
        rest.setdefault(_rest_field(d, opening), []).append(d)

    def _group_row(field: str, group: list[dict]) -> FT:
        dates = list(dict.fromkeys(d.get("issue_date") or EMPTY for d in (group[-1], group[0])))
        return _row(group[0], field, t("docs_import.treatment_rest", n=f"{len(group):,}"), " - ".join(dates))

    hint = (t("docs_import.treatment_hint_dated", date=opening.isoformat()) if opening is not None
            else t("docs_import.treatment_hint_undated"))
    return Div(
        H3(t("docs_import.treatment_title")),
        P(hint, cls="import-hint"),
        P(t("docs_import.treatment_note"), cls="import-hint"),
        *([P(t("docs_import.treatment_rest_note", shown=MAX_QUESTIONS), cls="import-hint"),
           Input(type="hidden", name=_TREATMENT_OPENING_FIELD, value=opening.isoformat() if opening else "")]
          if rest else []),
        Table(
            Thead(Tr(Th(t("th.document_type")), Th(t("th.number")), Th(t("th.date")),
                     Th(t("docs_import.treatment_column")))),
            Tbody(*[_row(d, _TREATMENT_FIELD.format(**d), d["doc_number"], d.get("issue_date"))
                    for d in docs[:MAX_QUESTIONS]],
                  *[_group_row(field, group) for field, group in rest.items()]),
            cls="data-table",
        ),
        cls="mt-sm mb-sm",
    )


# The form fields carrying the fund every imported document takes and a line's own fund.
_FUND_ALL_FIELD = "fund_all"
_FUND_LINE_FIELD = "fund_line:{doc_type}:{ref}:{line}"


def _fund_fields(form, doc_type: str, ref: str, data: dict) -> dict | None:
    """The fund choices ``form`` makes for one document, as the import sends them: the
    document's (Set all imported documents) and each line's own by line number. None when
    nothing is chosen."""
    lines = {str(n): value for n in range(1, len(data["line_items"]) + 1)
             if (value := str(form.get(_FUND_LINE_FIELD.format(doc_type=doc_type, ref=ref,
                                                                 line=n)) or ""))}
    document = str(form.get(_FUND_ALL_FIELD) or "") or None
    return {"document": document, "lines": lines} if document or lines else None


async def _fund_choice(token: str, docs: list[dict], company: dict, submitted) -> FT | str:
    """With funds on, the fund the imported documents take (Set all imported documents) and
    a Fund per document line, newest document first; a line left at -- takes its document's, and
    so does a line past the first MAX_QUESTIONS, which are the only ones listed.
    The options are Unrestricted and the active funds; a choice already made survives the
    review being shown again. Empty with funds off, nothing to import, or no funds to read."""
    from celerp.services.journal_accounts import funds_enabled

    if not any(d["line_items"] for d in docs) or not funds_enabled(company.get("settings") or {}):
        return ""
    try:
        funds = (await api.list_funds(token)).get("items") or []
    except APIError:
        return ""
    options = [("", EMPTY), *fund_options(funds)]
    known = {value for value, _ in options}

    def _select(field: str, label: str) -> FT:
        value = submitted.get(field)
        return searchable_select(field, options, value=value if value in known else "", placeholder=EMPTY,
                                 aria_label=label)

    lines = [(d, n, line) for d in _newest_first(docs) for n, line in enumerate(d["line_items"], 1)]

    def _row(d: dict, n: int, line: dict) -> FT:
        return Tr(
            Td(display_enum(d["doc_type"])),
            Td(d["doc_number"]),
            Td(str(n)),
            Td(line.get("description") or line.get("sku") or EMPTY),
            Td(fmt_money(document_line_amount(line, d.get("currency") or company.get("currency")),
                         company.get("currency")), cls="cell--number"),
            Td(_select(_FUND_LINE_FIELD.format(line=n, **d), t("th.fund"))),
        )

    return Div(
        H3(t("docs_import.fund_title")),
        P(t("docs_import.fund_hint"), cls="import-hint"),
        P(t("docs_import.fund_rest_note", shown=MAX_QUESTIONS, n=f"{len(lines) - MAX_QUESTIONS:,}",
            field=t("docs_import.fund_set_all")), cls="import-hint") if len(lines) > MAX_QUESTIONS else "",
        Label(t("docs_import.fund_set_all"), _select(_FUND_ALL_FIELD, t("docs_import.fund_set_all")),
              cls="form-label"),
        Table(
            Thead(Tr(Th(t("th.document_type")), Th(t("th.number")), Th(t("th.line")), Th(t("th.item")),
                     Th(t("label.amount"), cls="cell--number"), Th(t("th.fund")))),
            Tbody(*[_row(*line) for line in lines[:MAX_QUESTIONS]]),
            cls="data-table",
        ),
        cls="mt-sm mb-sm",
    )


async def _review_fields(token: str, rows: list[dict], form=None) -> FT | str:
    """The choices the review asks for inside the import form: how each document that posts
    enters the books and, with funds on, the fund of each document and line."""
    try:
        company = await api.get_company(token)
    except APIError:
        company = {}
    doc_map, notes = _group_documents(rows, company.get("currency"))
    docs = [{**d, "ref": ref} for (_, ref), d in doc_map.items() if "refusal" not in d]
    submitted = form or {}
    refused = [d["refusal"] for d in doc_map.values() if "refusal" in d]
    parts = [part for part in (import_notes("docs_import.left_out", refused, cls="flash--warning"),
                               import_notes("docs_import.documents_to_check",
                                            [n for said in notes.values() for n in said]),
                               _treatment_choice(docs, _iso_date(company.get("opening_balance_date")), submitted),
                               await _fund_choice(token, docs, company, submitted)) if part]
    return Div(*parts) if parts else ""


# The address free-tier share links are published under.
_FREE_SHARE_HOST = "share.celerp.com"


def parse_share_link(link: str) -> str | None:
    """Return the share page URL for a Celerp share link, or None.

    Accepts every form a sender can pass on: the celerp.com accept link
    (``...accept?link=<share page>``, or the older ``?src=<url>&token=<token>``),
    the sender's own share page (``<url>/share/<token>``), and a free-tier
    ``share.celerp.com`` link.
    """
    parts = urlsplit(link.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return None
    query = parse_qs(parts.query)
    if query.get("link"):
        if query.get("src") or query.get("token"):
            return None
        inner = query["link"][0]
        return None if "link=" in urlsplit(inner).query else parse_share_link(inner)
    if query.get("src") and query.get("token"):
        return parse_share_link(f"{query['src'][0].rstrip('/')}/share/{query['token'][0]}")
    path = parts.path.rstrip("/")
    base, sep, share_token = path.partition("/share/")
    if sep and share_token and "/" not in share_token:
        return f"{parts.scheme}://{parts.netloc}{path}"
    segment = path.lstrip("/")
    if parts.hostname == _FREE_SHARE_HOST and segment and "/" not in segment:
        return f"{parts.scheme}://{parts.netloc}/{segment}"
    return None


def shared_import_panel(*, error: str | None = None, link: str = "") -> FT:
    """Import a document someone shared: paste the link, or upload the .celerp file."""
    return Div(
        H2(t("docs_import.shared_title"), cls="section-title"),
        P(t("docs_import.shared_hint"), cls="text-muted"),
        P(error, cls="flash flash--error") if error else "",
        Form(
            Div(
                Label(t("docs_import.share_link_label"), For="share-link", cls="form-label"),
                Input(type="url", id="share-link", name="link", value=link, required=True, cls="form-input"),
                cls="form-group",
            ),
            Button(t("btn.import"), cls="btn btn--primary", type="submit"),
            method="post",
            action="/docs/import/shared",
        ),
        P(t("docs_import.celerp_file_hint"), cls="text-muted", style="margin-top: 16px;"),
        Form(
            Div(
                Label(t("docs_import.celerp_file_label"), For="celerp-file", cls="form-label"),
                Input(type="file", id="celerp-file", name="bundle", accept=".celerp,application/json,.xml,application/xml,text/xml",
                      required=True),
                cls="form-group",
            ),
            Button(t("btn.import"), cls="btn btn--secondary", type="submit"),
            method="post",
            action="/docs/import/shared-file",
            enctype="multipart/form-data",
        ),
        cls="import-panel",
        id="shared-import",
        style="margin-top: 32px;",
    )


# Revision states that leave the booked draft alone and need a person to look.
_RECEIVED_NOTICES = {
    "not_bookable": "received.notice_not_bookable",
    "needs_reconciliation": "received.notice_needs_reconciliation",
    "source_changed": "received.notice_source_changed",
    "review_only": "received.notice_review_only",
}


def _external_link(url: str | None) -> FT | str:
    """The sender's original page, opened in a new tab. Only web addresses are linked."""
    if not url or urlsplit(url).scheme not in ("http", "https"):
        return EMPTY
    return A(t("received.open_original"), href=safe_url(url), target="_blank", rel="noopener noreferrer", cls="table-link")


def _state_badge(state: str) -> FT:
    return format_value(state, "badge", domain="received_state")


def received_table(items: list[dict]) -> FT:
    """Received documents, newest first (the API sorts them)."""
    def _row(r: dict) -> FT:
        return Tr(
            Td(format_value(r.get("last_received_at"), "date")),
            Td(A(r.get("sender_name") or EMPTY, href=f"/docs/received/{r['id']}", cls="table-link")),
            Td(format_value(r.get("doc_type"), "badge", domain="doc_type")),
            Td(r.get("sender_doc_number") or EMPTY),
            Td(format_value(r.get("issue_date"), "date")),
            Td(format_value(r.get("due_date"), "date")),
            Td(format_value(r.get("total"), "money", r.get("currency")), cls="cell--number"),
            Td(_state_badge(r.get("revision_state") or "")),
            cls="data-row",
        )

    head = Tr(
        Th(t("received.th_received")), Th(t("received.th_sender")), Th(t("received.th_type")),
        Th(t("received.th_sender_number")), Th(t("received.th_issue_date")), Th(t("received.th_due_date")),
        Th(t("received.th_total"), cls="cell--number"), Th(t("received.th_state")),
    )
    body = (Tbody(*[_row(r) for r in items]) if items
            else Tbody(Tr(Td(t("received.empty"), colspan="8", cls="empty-state-msg"))))
    return Div(Table(Thead(head), body, cls="data-table sticky-head", id="received-table"), cls="table-scroll-wrap")


def _received_actions(r: dict) -> FT:
    """What can be done with a received document in its current state."""
    state = r.get("revision_state")
    rid = r["id"]
    parts: list = []
    if state in _RECEIVED_NOTICES:
        parts.append(P(t(_RECEIVED_NOTICES[state]), cls="flash flash--warning"))
    if state == "unbooked":
        target = r.get("book_target") or {}
        parts.append(P(t("received.book_hint", target=display_enum(target.get("type") or "", domain="doc_type")), cls="text-muted"))
        parts.append(Form(Button(t("received.book"), cls="btn btn--primary", type="submit"),
                          method="post", action=f"/docs/received/{rid}/book"))
    elif state == "update_available":
        parts.append(P(t("received.update_hint"), cls="text-muted"))
        parts.append(Form(Button(t("received.update_draft"), cls="btn btn--primary", type="submit"),
                          method="post", action=f"/docs/received/{rid}/update-draft"))
    elif state in ("needs_reconciliation", "source_changed"):
        parts.append(P(t("received.reconcile_hint"), cls="text-muted"))
        parts.append(Form(Button(t("received.mark_reconciled"), cls="btn btn--secondary", type="submit"),
                          method="post", action=f"/docs/received/{rid}/mark-reconciled"))
    if r.get("booked_id"):
        parts.append(P(A(t("received.open_booked"), href=safe_url(doc_href(r["booked_id"], r.get("booked_kind"))), cls="table-link")))
    return Div(*parts, cls="received-actions", style="margin: 16px 0;")


def _lines_table(document: dict) -> FT:
    lines = document.get("line_items") or []
    head = Tr(Th(t("received.th_item")), Th(t("received.th_quantity"), cls="cell--number"),
              Th(t("received.th_unit_price"), cls="cell--number"), Th(t("received.th_line_total"), cls="cell--number"))
    cur = document.get("currency")

    def _row(li: dict) -> FT:
        return Tr(
            Td(li.get("name") or li.get("description") or EMPTY),
            Td(format_value(li.get("quantity"), "number"), cls="cell--number"),
            Td(format_value(li.get("unit_price"), "money", cur), cls="cell--number"),
            Td(format_value(li.get("line_total"), "money", cur), cls="cell--number"),
        )

    body = (Tbody(*[_row(li) for li in lines]) if lines
            else Tbody(Tr(Td(t("received.no_lines"), colspan="4", cls="empty-state-msg"))))
    return Table(Thead(head), body, cls="data-table", id="received-lines")


def _revisions_table(revisions: list[dict], currency: str | None) -> FT:
    """Every revision the sender sent, newest first; the audit trail is kept, never edited."""
    rows = [
        Tr(
            Td(format_value(rv.get("received_at"), "date")),
            Td(rv.get("doc_number") or EMPTY),
            Td(str(rv["sender_revision"]) if rv.get("sender_revision") is not None else EMPTY, cls="cell--number"),
            Td(format_value(rv.get("total"), "money", currency), cls="cell--number"),
        )
        for rv in revisions
    ]
    head = Tr(Th(t("received.th_received")), Th(t("received.th_sender_number")),
              Th(t("received.th_revision"), cls="cell--number"), Th(t("received.th_total"), cls="cell--number"))
    return Table(Thead(head), Tbody(*rows), cls="data-table", id="received-revisions")


def received_detail(r: dict, *, error: str | None = None, error_link: FT | None = None) -> list:
    doc = r.get("document") or {}
    facts = [
        (t("received.th_sender"), r.get("sender_name") or EMPTY),
        (t("received.th_type"), format_value(r.get("doc_type"), "badge", domain="doc_type")),
        (t("received.th_sender_number"), r.get("sender_doc_number") or EMPTY),
        (t("received.th_issue_date"), format_value(r.get("issue_date"), "date")),
        (t("received.th_due_date"), format_value(r.get("due_date"), "date")),
        (t("received.th_total"), format_value(r.get("total"), "money", r.get("currency"))),
        *([(t("received.th_stated_paid"), format_value(r["stated_paid"], "money", r.get("currency")))]
          if r.get("stated_paid") else []),
        (t("received.th_state"), _state_badge(r.get("revision_state") or "")),
        (t("received.th_first_received"), format_value(r.get("first_received_at"), "date")),
        (t("received.th_original"), _external_link(r.get("source_link"))),
    ]
    return [
        P(error, *([" ", error_link] if error_link is not None else []), cls="flash flash--error") if error else "",
        Table(Tbody(*[Tr(Th(label), Td(value)) for label, value in facts]), cls="detail-table", id="received-facts"),
        _received_actions(r),
        H2(t("received.lines_title"), cls="section-title"),
        _lines_table(doc),
        H2(t("received.revisions_title"), cls="section-title", style="margin-top: 24px;"),
        _revisions_table(r.get("revisions") or [], r.get("currency")),
    ]


def setup_routes(app):

    async def _import_page(request: Request, *, shared_error: str | None = None, link: str = ""):
        return await import_upload_page(request, "docs_import.import_documents", "/docs", _DOC_IMPORT_SPEC, "docs",
                                        shared_import_panel(error=shared_error, link=link))

    @app.get("/docs/import")
    async def docs_import_page(request: Request, link: str = ""):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        # A link handed over from the accept page fills the field; importing it stays a click.
        return await _import_page(request, link=link)

    @app.get("/docs/received")
    async def received_list_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            items = await api.list_received(token)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            return await base_shell(
                page_header(t("received.title")),
                P(str(e.detail), cls="flash flash--error"),
                title=page_title("received.title"), nav_active="docs", request=request,
            )
        return await base_shell(
            page_header(
                t("received.title"),
                A(t("received.import_shared"), href="/docs/import#shared-import", cls="btn btn--primary"),
            ),
            P(t("received.hint"), cls="text-muted"),
            received_table(items),
            title=page_title("received.title"),
            nav_active="docs",
            request=request,
        )

    async def _received_page(request: Request, token: str, rid: str, *, error: str | None = None,
                             error_link: FT | None = None):
        try:
            r = await api.get_received(token, rid)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            return RedirectResponse("/docs/received", status_code=302)
        title = r.get("sender_doc_number") or r.get("sender_name") or t("received.title")
        return await base_shell(
            breadcrumbs([(t("received.title"), "/docs/received"), (title, None)]),
            page_header(title),
            *received_detail(r, error=error, error_link=error_link),
            title=page_title("received.title"),
            nav_active="docs",
            request=request,
        )

    @app.get("/docs/received/{rid}")
    async def received_detail_page(request: Request, rid: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await _received_page(request, token, rid)

    async def _received_action(request: Request, rid: str, call):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            result = await call(token, rid)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            # A document a quotation cannot total as sent is entered as a new quotation by hand.
            link = (Button(t("page.new_quotation"), hx_post="/lists/create-blank", hx_swap="none",
                           cls="btn btn--secondary btn--sm")
                    if isinstance(e.data, dict) and e.data.get("code") == "received_list_total" else None)
            return await _received_page(request, token, rid, error=str(e.detail), error_link=link)
        return RedirectResponse(doc_href(result["id"], result.get("kind")), status_code=303)

    @app.post("/docs/received/{rid}/book")
    async def received_book(request: Request, rid: str):
        """Create a local draft from a received document."""
        return await _received_action(request, rid, api.book_received)

    @app.post("/docs/received/{rid}/update-draft")
    async def received_update_draft(request: Request, rid: str):
        """Bring the untouched booked draft up to the latest received revision."""
        return await _received_action(request, rid, api.update_received_draft)

    @app.post("/docs/received/{rid}/mark-reconciled")
    async def received_mark_reconciled(request: Request, rid: str):
        """Record that the booked draft was brought in line with the latest revision by hand."""
        return await _received_action(request, rid, api.mark_received_reconciled)

    @app.post("/docs/import/shared")
    async def docs_import_shared(request: Request):
        """Import a document another Celerp shared, from its share link."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        link = str((await request.form()).get("link") or "").strip()
        share_page = parse_share_link(link)
        if share_page is None:
            return await _import_page(request, shared_error=t("docs_import.invalid_share_link"), link=link)
        try:
            doc_path = await api.import_shared_doc(token, share_page)
        except APIError as e:
            return await _import_page(request, shared_error=str(e.detail), link=link)
        return RedirectResponse(doc_path, status_code=303)

    @app.post("/docs/import/shared-file")
    async def docs_import_shared_file(request: Request):
        """Import a document from a downloaded .celerp file, or a supplier's e-invoice (.xml)."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        upload = (await request.form()).get("bundle")
        if not getattr(upload, "size", None):
            return await _import_page(request, shared_error=t("docs_import.no_celerp_file"))
        try:
            # Streamed on to the API, which enforces the size limit.
            if (upload.filename or "").lower().endswith(".xml"):
                doc_path = await api.import_einvoice(token, upload.filename, upload.file)
            else:
                doc_path = await api.import_doc_bundle(token, upload.filename or "shared.celerp", upload.file)
        except APIError as e:
            api.raise_if_signed_out(e)
            return await _import_page(request, shared_error=str(e.detail))
        return RedirectResponse(doc_path, status_code=303)

    @app.get("/docs/import/template")
    async def docs_import_template(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=_DOC_IMPORT_SPEC.cols)
        w.writeheader()
        w.writerow({
            "doc_type": "invoice",
            "doc_number": "INV-0001",
            "date": "2026-01-31",
            "due_date": "2026-02-28",
            "contact_name": "Acme Corp",
            "total": "1500",
            "amount_outstanding": "1500",
            "status": "awaiting_payment",
            "line_sku": "SKU-001",
            "line_barcode": "",
            "line_stone_type": "Emerald",
            "line_weight_ct": "2.5",
            "line_qty": "1",
            "line_unit_price": "1500",
            "line_total_price": "1500",
            "line_cost_basis": "800",
        })
        from starlette.responses import Response
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=documents_template.csv"},
        )

    serve_mapped_import_steps(app, home="/docs", title_key="docs_import.import_documents", spec=_DOC_IMPORT_SPEC,
                              errors_file="documents_errors.csv", nav_active="docs", upsert_key="docs_import.upsert_label",
                              upload_extra=lambda: (shared_import_panel(),),
                              label_keys=_DOC_IMPORT_LABEL_KEYS, review_fields=_review_fields,
                              upload_permission="edit_documents")

    @app.post("/docs/import/confirm")
    @background_import(home="/docs", base="/docs/import", title_key="docs_import.import_documents", nav_active="docs")
    async def docs_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        upsert = form.get("upsert") == "1"
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return import_upload_form("/docs/import", _DOC_IMPORT_SPEC, error=t("import.csv_expired"))
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        try:
            currency = (await api.get_company(token)).get("currency")
        except APIError:
            currency = None
        doc_map, notes = _group_documents(rows, currency)
        records: list[dict] = []
        refused: list[str] = []
        flagged: list[str] = []
        shared = Counter((data["doc_type"], data["doc_number"]) for data in doc_map.values())
        for (doc_type, ref), data in doc_map.items():
            doc_number = data["doc_number"]
            chosen = "" if "refusal" in data else _chosen_treatment(form, {**data, "ref": ref})
            refusal = data.get("refusal") or _settled_record_now(data, chosen)
            if refusal:
                refused.append(refusal)
                continue
            if chosen:
                data["import_treatment"] = chosen
            flagged += notes.get((doc_type, ref), [])
            plain_key = f"csv:doc:{doc_type}:{doc_number}".lower()
            contact = _contact_key(data.get("contact_name"))
            in_file = shared[doc_type, doc_number] > 1
            own_key = f"{plain_key}:{contact}" if contact and (in_file or doc_type in SUPPLIER_NUMBERED) else None
            records.append({
                "event_type": "doc.created",
                "data": data,
                "source": "csv_import",
                "idempotency_key": own_key if own_key and in_file else plain_key,
                "own_key": own_key,
                "fund_choices": _fund_fields(form, doc_type, ref, data),
            })

        try:
            result = await import_numbered(token, "docs", records, "doc_number", "doc", upsert=upsert)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            result = {"created": 0, "skipped": 0, "errors": [e.detail]}

        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        updated = int(result.get("updated", 0) or 0)
        errors = [*refused, *(result.get("errors", []) or [])]

        read = await discard_import_csv(token, form, {**result, "errors": errors})
        # Documents the opening balances hold post nothing, so the only way to know the
        # opening journal agrees with them is the check; offer it where they were imported.
        opening = created + updated > 0 and any(
            r["data"].get("import_treatment") == "opening_balances" for r in records)
        return import_result_panel(
            read=read,
            created=created,
            skipped=skipped,
            updated=updated,
            errors=errors,
            uncertain=result.get("uncertain", ""),
            entity_label=t("docs_import.entity_documents"),
            back_href="/docs",
            import_more_href="/docs/import",
            has_mapping=True,
            extra=Div(import_notes("docs_import.documents_to_check",
                                   flagged + (result.get("beside") or [])) if created + updated > 0 else "",
                      P(A(t("docs_import.check_opening"), href="/reports/opening-tie-out",
                          cls="drilldown-link"), cls="mt-md") if opening else ""),
        )
