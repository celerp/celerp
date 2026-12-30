# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Subscriptions CSV import."""

from __future__ import annotations

import asyncio
import csv
import io
from collections import Counter

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from celerp.services.list_behavior import SUPPLIER_DOC_TYPES
from ui.api_client import APIError
from ui.components.table import display_enum
from ui.config import get_token as _token
from ui.import_runs import report, stopping
from ui.routes.csv_import import (
    finite_float,
    cell_number,
    CsvImportSpec,
    discard_import_csv,
    MAX_QUESTIONS,
    question_answers,
    import_upload_form,
    resolve_import_csv,
    import_upload_page,
    serve_mapped_import_steps,
    import_result_panel,
    import_notes,
    import_question,
)
from ui.routes.import_progress import background_import
from ui.routes.subscriptions import _FREQUENCIES, _all_agreements
from ui.i18n import t


_SUB_IMPORT_SPEC = CsvImportSpec(
    cols=[
        "name",
        "doc_type",
        "frequency",
        "start_date",
        "end_date",
        "contact_id",
        "payment_terms",
        "shipping",
        "discount",
        "tax",
    ],
    required={"name", "start_date"},
    type_map={"shipping": finite_float, "discount": finite_float, "tax": finite_float},
)


# Headings people give the columns, beside the ones of the template.
_SUB_IMPORT_ALIASES = {
    **dict.fromkeys(("contact", "contact name", "customer", "customer name", "supplier", "email"), "contact_id"),
    **dict.fromkeys(("direction", "type"), "doc_type"),
    **dict.fromkeys(("billing frequency", "billing cycle", "billing period", "interval"), "frequency"),
}

_DIRECTIONS = {
    "sales": "subscription_invoice",
    "purchasing": "subscription_po",
    "subscription_invoice": "subscription_invoice",
    "subscription_po": "subscription_po",
}

_FREQUENCY_WORDS = {
    **{f: f for f in _FREQUENCIES},
    **dict.fromkeys(("week", "every week", "per week"), "weekly"),
    **dict.fromkeys(("fortnightly", "every 2 weeks", "every two weeks"), "biweekly"),
    **dict.fromkeys(("month", "every month", "per month"), "monthly"),
    **dict.fromkeys(("quarter", "every quarter", "every 3 months", "every three months"), "quarterly"),
    **dict.fromkeys(("annual", "yearly", "year", "every year", "per year"), "annually"),
}

_CONTACT_PAGE = 500
# What a file can name a contact by, the surest first.
_CONTACT_KEYS = ("id", "email", "name", "company_name")
# Histories read at once: few enough that none waits too long for a connection to the API.
_HISTORIES_AT_ONCE = 4


def _plain(value) -> str:
    """Text as it is compared: letter case and extra spaces do not count."""
    return " ".join(str(value or "").split()).casefold()


async def _contacts(token: str, rows: list[dict]) -> list[dict]:
    """The company's contacts when the file names any; none when they cannot be read, so the
    names are kept as text."""
    found: list[dict] = []
    if not any(_plain(r.get("contact_id")) for r in rows):
        return found
    try:
        while True:
            page = await api.list_contacts(token, {"limit": _CONTACT_PAGE, "offset": len(found), "exclude_self": True})
            found += page["items"]
            if not page["items"] or len(found) >= page["total"]:
                return found
    except APIError as e:
        api.raise_if_signed_out(e)
        return []


async def _agreements(token: str) -> list[dict]:
    """The company's subscriptions; none when they cannot be read, where the key of a row already
    imported still keeps it from coming in twice."""
    try:
        return await _all_agreements(token)
    except APIError as e:
        api.raise_if_signed_out(e)
        return []


def _same_contact(a: dict, b: dict) -> bool:
    """Whether two subscriptions name one contact: by its id when both are linked, else by name."""
    if a.get("contact_id") and b.get("contact_id"):
        return a["contact_id"] == b["contact_id"]
    return _plain(a.get("contact_name")) == _plain(b.get("contact_name"))


async def _made_as(token: str, agreement: dict, turn: asyncio.Semaphore) -> dict | None:
    """The subscription as its first event made it, before anyone changed it; None when its history
    cannot tell."""
    try:
        async with turn:
            page = await api.list_ledger(token, {"entity_id": agreement["id"], "after": 0, "limit": 1})
    except APIError as e:
        api.raise_if_signed_out(e)
        return None
    return page["items"][0]["data"] if page["items"] else None


def _is_row(agreement: dict, record: dict, written: str) -> bool:
    """Whether ``agreement`` is the subscription of a row naming its contact as ``written``: by its
    contact now, or by any key of the one it was made with: a person may have chosen another since,
    or corrected it in the directory. One whose history was read and cannot tell counts as the
    row's, so no customer is billed twice."""
    if _same_contact(agreement, record):
        return True
    if "made_as" not in agreement:
        return False
    made = agreement["made_as"]
    return made is None or _same_contact(made, record) or bool(_plain(written)) and _plain(written) in {
        _plain(made.get(f"contact_{key}")) for key in _CONTACT_KEYS}


def _named_alike(subscription: dict) -> tuple[str, str]:
    return str(subscription.get("name") or "").lower(), str(subscription.get("start_date") or "")


def _repeated(row: int, record: dict, written: str) -> str:
    direction = "subscriptions.type_purchasing" if record["doc_type"] == "subscription_po" else "subscriptions.type_sales"
    return t("subscriptions_import.repeated", row=row, subscription=", ".join(
        filter(None, (record["name"], record["start_date"], t(direction), written))))


def _contact_finder(contacts: list[dict]):
    """The contact an id, email, name or company name fits, when it fits exactly one."""
    known: dict[str, dict[str, dict]] = {}
    for field in _CONTACT_KEYS:
        for c in contacts:
            if value := _plain(c.get(field)):
                known.setdefault(f"{field}:{value}", {})[c["id"]] = c

    def find(text: str) -> dict | None:
        for field in _CONTACT_KEYS:
            if fits := known.get(f"{field}:{_plain(text)}"):
                return next(iter(fits.values())) if len(fits) == 1 else None
        return None

    return find


def _answers(rows: list[dict], form, field: str, known: dict[str, str], assumed: str = "") -> tuple[dict, dict]:
    """What each word the file uses in ``field`` means, and the words the review asks about with
    their number of rows. ``assumed`` is the answer offered when no row states the field."""
    words = {_plain(r.get(field)): str(r.get(field) or "").strip() for r in rows}
    counts = Counter(_plain(r.get(field)) for r in rows)
    chosen = question_answers(form, field) if form else {}
    offered = assumed if set(words) == {""} else ""
    meaning = {w: known.get(w) or chosen.get(w, offered) for w in words}
    # Only an answer the picker offers counts.
    meaning = {w: m if m in known.values() else "" for w, m in meaning.items()}
    return meaning, {w: (words[w], counts[w]) for w in [w for w in words if w not in known][:MAX_QUESTIONS]}


def _subscription_records(rows: list[dict], contacts: list[dict], agreements: list[dict], directions: dict,
                          frequencies: dict) -> tuple[list[tuple[dict, str]], list[str], list[str], list[str]]:
    """The subscriptions in the spreadsheet as the import sends them, each with what is said when
    Celerp answers that it has it already; why each one left out is; the rows that repeat a
    subscription in the file or in ``agreements``; and the notes on those whose contact is not
    linked: a name that fits no single contact, or a contact who cannot be on the row's side
    (contact_accepts), both carried as text."""
    from celerp_contacts.references import contact_accepts

    find = _contact_finder(contacts)
    records: list[dict] = []
    if_there: list[str] = []
    refused: list[str] = []
    repeated: list[str] = []
    notes: list[str] = []
    taken: dict[tuple[str, str], list[dict]] = {}
    for a in agreements:
        taken.setdefault(_named_alike(a), []).append(a)
    imported = set(taken)
    told_apart: list[tuple[str, str]] = []
    for number, r in enumerate(rows, 1):
        name = str(r.get("name") or "").strip()
        start_date = str(r.get("start_date") or "").strip()
        if not name or not start_date:
            continue
        doc_type = directions[_plain(r.get("doc_type"))]
        frequency = frequencies[_plain(r.get("frequency"))]
        if not doc_type:
            refused.append(t("subscriptions_import.left_out_direction", name=name))
            continue
        if not frequency:
            refused.append(t("subscriptions_import.left_out_frequency", name=name))
            continue
        try:
            figures = {field: cell_number(r, field) or 0.0 for field in _SUB_IMPORT_SPEC.type_map}
        except APIError as e:  # a figure the books cannot keep as typed: the subscription is refused
            refused.append(t("import.record_refused", entity_id=name, refusal=api.error_message(e)))
            continue
        written = str(r.get("contact_id") or "").strip()
        contact = find(written)
        side = "vendor" if doc_type in SUPPLIER_DOC_TYPES else "customer"
        written_as = written
        if contact and not contact_accepts(contact, side):
            # A contact who cannot be on this side is carried as an unknown name is: as text.
            written_as = contact.get("name") or written
            notes.append(t(f"subscriptions_import.contact_not_{side}", name=name, contact=written_as))
            contact = None
        elif written and not contact:
            notes.append(t("subscriptions_import.contact_unmatched", name=name, contact=written))
        record = {
            "name": name,
            "doc_type": doc_type,
            "frequency": frequency,
            "custom_interval_days": None,
            "start_date": start_date,
            "end_date": str(r.get("end_date") or "").strip() or None,
            "contact_id": contact["id"] if contact else None,
            "contact_name": contact.get("name") if contact else written_as or None,
            "payment_terms": str(r.get("payment_terms") or "").strip() or None,
            **figures,
            "line_items": [],
            "idempotency_key": f"csv:sub:{name}:{start_date}".lower(),
        }
        alike = taken.setdefault(_named_alike(record), [])
        if any(a.get("doc_type") == doc_type and _is_row(a, record, written) for a in alike):
            repeated.append(_repeated(number, record, written))
            continue
        alike.append(record)
        if_there.append(_repeated(number, record, written))
        told_apart.append((doc_type, _plain(written)))
        records.append(record)
    # Subscriptions of one name and start date are told apart by direction and contact. The first
    # in that order keeps the plain key, unless one imported before has it, so the order of the
    # rows in the file changes no key.
    first: dict[str, tuple[str, str]] = {}
    for record, own in zip(records, told_apart):
        key = record["idempotency_key"]
        first[key] = min(first.get(key, own), own)
    for record, own in zip(records, told_apart):
        if own != first[record["idempotency_key"]] or _named_alike(record) in imported:
            record["idempotency_key"] += ":" + ":".join(own)
    return list(zip(records, if_there)), refused, repeated, notes


async def _read_rows(token: str, rows: list[dict], form):
    """The records, what is left out, what is repeated, the notes and the two readings of one file."""
    directions = _answers(rows, form, "doc_type", _DIRECTIONS, assumed="subscription_invoice")
    frequencies = _answers(rows, form, "frequency", _FREQUENCY_WORDS)
    contacts, agreements = await _contacts(token, rows), await _agreements(token)
    read = _subscription_records(rows, contacts, agreements, directions[0], frequencies[0])
    # A row about to come in beside a subscription of its name and start date may be that very one,
    # its contact changed since: only what the subscription was made with tells.
    new = {(_named_alike(record), record["doc_type"]) for record, _ in read[0]}
    if alike := [a for a in agreements if (_named_alike(a), a.get("doc_type")) in new]:
        turn = asyncio.Semaphore(_HISTORIES_AT_ONCE)
        for a, made in zip(alike, await asyncio.gather(*(_made_as(token, a, turn) for a in alike))):
            a["made_as"] = made
        read = _subscription_records(rows, contacts, agreements, directions[0], frequencies[0])
    return (*read, directions, frequencies)


async def _review_fields(token: str, rows: list[dict], form=None) -> FT | str:
    """What the review asks and says about the subscriptions before they are imported."""
    (_, refused, repeated, notes, (directions, ask_direction),
     (frequencies, ask_frequency)) = await _read_rows(token, rows, form)
    asked = [
        import_question("doc_type", w, t("subscriptions_import.direction_unknown", word=word, n=n) if word
                  else t("subscriptions_import.direction_missing", n=n),
                  [("subscription_invoice", t("subscriptions.type_sales")),
                   ("subscription_po", t("subscriptions.type_purchasing"))], directions[w])
        for w, (word, n) in ask_direction.items()
    ] + [
        import_question("frequency", w, t("subscriptions_import.frequency_unknown", word=word, n=n) if word
                  else t("subscriptions_import.frequency_missing", n=n),
                  [(f, display_enum(f, "subscription_frequency")) for f in _FREQUENCIES if f != "custom"], frequencies[w])
        for w, (word, n) in ask_frequency.items()
    ]
    parts = [part for part in (Div(*asked, cls="import-decisions") if asked else "",
                               import_notes("docs_import.left_out", refused + repeated, cls="flash--warning"),
                               import_notes("subscriptions_import.to_check", notes)) if part]
    return Div(*parts) if parts else ""


def setup_routes(app):

    @app.get("/subscriptions/import")
    async def subs_import_page(request: Request):
        if not _token(request):
            return RedirectResponse("/login", status_code=302)
        return await import_upload_page(
            request, "subscriptions_import.hdr_import", "/subscriptions", _SUB_IMPORT_SPEC, "subscriptions")

    @app.get("/subscriptions/import/template")
    async def subs_import_template(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=_SUB_IMPORT_SPEC.cols)
        w.writeheader()
        w.writerow({
            "name": "Monthly Retainer",
            "doc_type": "subscription_invoice",
            "frequency": "monthly",
            "start_date": "2026-01-01",
            "end_date": "",
            "contact_id": "",
            "payment_terms": "",
            "shipping": "0",
            "discount": "0",
            "tax": "0",
        })
        from starlette.responses import Response
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=subscriptions_template.csv"},
        )

    serve_mapped_import_steps(app, home="/subscriptions", title_key="subscriptions_import.hdr_import",
                              spec=_SUB_IMPORT_SPEC, nav_active="subscriptions", errors_file="subscriptions_errors.csv",
                              upsert_key="subscriptions_import.upsert_label",
                              label_keys={"contact_id": "th.contact"}, aliases=_SUB_IMPORT_ALIASES,
                              review_fields=_review_fields)

    @app.post("/subscriptions/import/confirm")
    @background_import(home="/subscriptions", base="/subscriptions/import", title_key="subscriptions_import.hdr_import",
                       nav_active="subscriptions")
    async def subs_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return import_upload_form("/subscriptions/import", _SUB_IMPORT_SPEC, error=t("import.csv_expired"))
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        records, errors, repeated, notes, *_ = await _read_rows(token, rows, form)
        created, skipped = 0, len(rows) - len(records) - len(errors)
        uncertain = ""

        for i, (record, if_there) in enumerate(records):
            report("saving", i, len(records))
            if stopping():
                errors.append(uncertain := api.import_stopped(i, len(records)))
                break
            try:
                # Only the answer to a record already imported carries its version.
                if "version" in await api.create_doc(token, record):
                    skipped += 1
                    repeated.append(if_there)
                else:
                    created += 1
            except APIError as e:
                if not i:
                    api.raise_if_signed_out(e)
                if api.signed_out(e):  # the records before this one are in: say so, and how many are left
                    errors.append(t("import.group_refused", n=len(records) - i, total=len(records),
                                    reason=api.error_message(e)))
                    break
                if uncertain := api.import_uncertain(e, len(records) - i, len(records)):
                    errors.append(uncertain)
                    break
                if isinstance(e.data, dict) and e.data.get("message_key") == "documents.err_already_submitted":
                    skipped += 1
                    repeated.append(if_there)
                    continue
                errors.append(f"{record['name']}: {api.error_message(e)}")

        read = discard_import_csv(form, {"errors": errors})
        return import_result_panel(
            read=read,
            created=created,
            skipped=skipped,
            updated=0,
            errors=errors,
            uncertain=uncertain,
            entity_label=t("nav.subscriptions"),
            back_href="/subscriptions",
            import_more_href="/subscriptions/import",
            has_mapping=True,
            extra=(import_notes("subscriptions_import.not_imported", repeated, cls="flash--warning"),
                   import_notes("subscriptions_import.to_check", notes) if created else ""),
        )
