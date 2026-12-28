# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Reusable CSV import UI helpers.

Flow:
  upload (drag-and-drop zone) -> column mapping (optional) -> validate (server-side)
    -> errors: inline-fix panel with editable error cells, fill-down tools,
               error navigation, progress bar, and row numbers
    -> clean:  confirm panel with summary card, data preview table, and "Import All N Rows" ("Import 1 Row")

Step indicator tracks progress: Upload -> [Map Columns] -> Review -> Import.

Column mapping: after upload, the user sees every CSV header mapped to a target
field (dropdown).  Exact matches and common aliases are pre-filled.  Unmapped
columns default to "Import as attribute"; the user can also pick "Skip".
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import io
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Callable, Collection

from fasthtml.common import *
from starlette.responses import StreamingResponse
import ui.api_client as api
from celerp.services import import_stage
from ui.components.icons import icon, import_icon
from ui.i18n import get_lang, refusal_text, t
from ui.config import get_claims, get_token
from ui.import_runs import report, runs, stopping
from ui.components.table import display_unit, empty_mark, searchable_select

from celerp.importers import tabular
from celerp.middleware import body_limit
from celerp.services.csv_export import CELERP_EXPORT_FIELD, csv_unquote_rows
from celerp.output.doc_print import fmt_money
from celerp.importers.tabular import (  # re-exported for the existing CSV importers
    CsvImportSpec,
    MAPPING_ATTR_PREFIX,
    MAPPING_ATTRIBUTE,
    MAPPING_SKIP,
    SYSTEM_SKIP_COLS,
    ValidateFn,
    _IDENTIFIER_COLS,
    _row_errors,
    _rows_to_csv,
    apply_column_mapping,
    apply_fixes_to_rows,
    error_report_csv,
    finite_float,
    form_mapping,
    suggest_mapping,
    validate_cell,
    validate_column_mapping,
)
from ui.components.encode import call, js_value, safe_url
from ui.security import table_sender

logger = logging.getLogger(__name__)

# The files every spreadsheet import reads (celerp.importers.tabular._lines).
TABLE_ACCEPT = ".csv,.tsv,.txt,.xlsx,.xlsm"

async def _company_id(token: str) -> str:
    return str((await api.get_company(token)).get("id") or "")


async def _staged_for(token: str, company_id: str, ref: str) -> str:
    """Keep ``ref`` only if the caller still works in ``company_id`` once it is written.

    A company reset that committed meanwhile has already run its cleanup, so the
    stage removes itself rather than outlive the company. A reset committing after
    the check finds the stage on disk and removes it with the company's other files."""
    try:
        still = await _company_id(token)
    except BaseException:
        import_stage.delete_ref(ref)
        raise
    if still != company_id:
        import_stage.delete_ref(ref)
        raise api.APIError(401, "Session expired")
    return ref


class StagedRef(str):
    """The reference of a staged import, with what its file was read differently from how it is
    written (keyed messages), so every step that shows the import can say so."""

    notes: list[dict]


async def stash_import_csv(token: str, csv_text: str, draft: dict | None = None, *, form: Any = None) -> StagedRef:
    """Stage CSV text, and the draft state of its import, for the authenticated company; return its reference.
    ``form`` is the submitted step the text was made from: the notes of its stage stay with the import."""
    company_id = await _company_id(token)
    before = import_stage.read_draft(company_id, str(form.get("csv_ref") or "")) if form is not None else None
    if before is not None and before[1].get("notes"):
        draft = {**(draft or {}), "notes": before[1]["notes"]}
    ref = StagedRef(await _staged_for(token, company_id, import_stage.write_stage(company_id, csv_text, draft)))
    ref.notes = list((draft or {}).get("notes") or [])
    return ref


def _notes_of(csv_ref: str) -> FT | str:
    return read_notes(getattr(csv_ref, "notes", []))


def read_notes(notes: list[dict]) -> FT | str:
    """What the file was read differently from how it is written, for the person to check."""
    return Div(*[P(refusal_text(n)) for n in notes], cls="flash flash--info import-read-notes") if notes else ""


async def load_import_draft(token: str, ref: str) -> tuple[str, dict, int] | None:
    """``(csv_text, draft, revision)`` of the caller's own import draft; None if invalid, foreign, or expired."""
    return import_stage.read_draft(await _company_id(token), ref)


async def save_import_draft(token: str, ref: str, csv_text: str, draft: dict, revision: int) -> int | None:
    """Save an edit made from ``revision`` of the caller's draft; None when the draft changed since."""
    company_id = await _company_id(token)
    saved = import_stage.update_draft(company_id, ref, csv_text, draft, revision)
    if saved is not None:
        await _staged_for(token, company_id, ref)
    return saved


async def stage_tabular_upload(
    token: str, form: Any, known: Any = (),
) -> tuple[list[dict], str, str | None]:
    """Read the uploaded file and stage its rows for the authenticated company.

    Returns (rows, csv_ref, error). ``known`` holds the normalized headers the
    importer recognizes, used to find the header row. When the file needs a
    choice (its sheet, or which line is the header) the file itself is staged
    first, so the choice is made on the stored file without uploading it again;
    the error then carries the staged file's reference. The chosen sheet and
    header row are kept with the staged rows. When a stage cannot be written the
    error is a generic message; where staged files live stays in the server log.
    """
    source_ref = str(form.get("source_ref") or "")
    if source_ref:
        source = await _load_upload_source(token, source_ref)
        if source is None:
            return [], "", t("import.csv_expired")
        content, filename = source
    else:
        content, filename, err = await _upload_content(form)
        if err:
            return [], "", err
    sheet, header_row = _source_choice(form)
    encoding = str(form.get("encoding") or "") or None
    celerp_export = bool(form.get(CELERP_EXPORT_FIELD))
    notes: list[dict] = []
    rows, header_row, err = await asyncio.to_thread(
        read_tabular_source, content, filename, sheet=sheet, header_row=header_row, known=known, celerp_export=celerp_export,
        encoding=encoding, notes=notes,
    )
    try:
        if isinstance(err, UploadError) and err.asks:
            err.celerp_export = celerp_export
            err.encoding = encoding
            err.source_ref = source_ref or await _stage_upload_source(token, content, filename)
            return [], "", err
        if err:
            return rows, "", err
        cols = list(rows[0].keys()) if rows else []
        source = {"filename": filename, "sheet": sheet, "header_row": header_row}
        csv_ref = await stash_import_csv(token, await asyncio.to_thread(_rows_to_csv, rows, cols), {"source": source, **({"notes": notes} if notes else {})})
    except OSError:
        logger.exception("Could not stage an uploaded import file")
        return [], "", t("import.err_stage_unavailable")
    if source_ref:
        import_stage.delete_ref(source_ref)
    return rows, csv_ref, None


async def _stage_upload_source(token: str, content: bytes, filename: str) -> str:
    company_id = await _company_id(token)
    return await _staged_for(token, company_id, import_stage.write_stage(
        company_id, base64.b64encode(content).decode("ascii"), {"filename": filename}, kind="source",
    ))


async def _load_upload_source(token: str, ref: str) -> tuple[bytes, str] | None:
    """``(content, filename)`` of the caller's own staged upload; None if invalid, foreign, or expired."""
    staged = import_stage.read_draft(await _company_id(token), ref, kind="source")
    if staged is None:
        return None
    text, draft, _revision = staged
    try:
        return base64.b64decode(text, validate=True), str(draft.get("filename") or "upload.csv")
    except (binascii.Error, ValueError):
        return None


def _source_choice(form: Any) -> tuple[str | None, int | None]:
    """The sheet and header row the user chose, if any."""
    sheet = str(form.get("sheet") or "").strip() or None
    try:
        header_row = int(str(form.get("header_row") or ""))
    except ValueError:
        header_row = None
    return sheet, header_row if header_row is not None and header_row >= 0 else None


async def load_import_csv(token: str, ref: str) -> str | None:
    """Load a stage for the authenticated company. None if invalid, foreign, or expired."""
    if import_stage.stage_paths(ref) is None:
        return None
    return import_stage.read_stage(await _company_id(token), ref)


def cell_number(row: dict, key: str) -> float | None:
    """A figure in an imported file read as typed (api.typed_amount): a blank cell is None; text
    that is no number ("12_50", "nan") raises a refusal naming it and a figure no float keeps
    exactly raises money's own (TypedNumberRefused); both are an APIError, so the record is
    refused, never read as blank."""
    text = str(row.get(key) or "").strip()
    if not text:
        return None
    try:
        return api.typed_amount(text)
    except api.TypedNumberRefused:
        raise  # a figure no float keeps: money's refusal names it, bounded
    except ValueError:
        raise api.APIError(422, t("migration.err_export_number", where=key, value=text)) from None


def import_result_errors(result: dict) -> list[str]:
    """The messages an import result page shows for rows that were not imported.

    Batch endpoints report incomplete success one of two ways: a list of error
    messages, or only a count of failed rows. The messages are shown whenever
    there are any; the count is shown only when it is all the endpoint said.
    """
    errors = [refusal_text(e) for e in result.get("errors") or []]
    if errors:
        return errors
    failed = int(result.get("failed", 0) or 0)
    return [t("settings_import.records_failed", n=failed)] if failed else []


async def discard_import_csv(token: str, form, result: dict) -> FT | str:
    """Remove the caller's own stage once its import finished cleanly, and return what its file
    was read differently from how it is written, for the result page to say (``read``).

    ``result`` is the terminal import result. A result carrying errors (including
    an API or connection error, whose outcome on the server is unknown) or
    failed rows keeps the stage until it expires, so the user can go back and
    retry the same file.
    """
    ref = str(form.get("csv_ref", "") or "")
    try:
        found = await load_import_draft(token, ref)
    except api.APIError:
        return ""  # the import is done and its result is shown; the stage expires on its own
    if found is None:
        return ""
    if not import_result_errors(result):
        import_stage.discard_rows(ref)
    return read_notes(found[1].get("notes") or [])


def _row_numbers(value: Any) -> set[int]:
    return {int(n) for n in str(value or "").split(",") if n.isdigit()}


def reviewed_exclusions(form, before: Collection[int]) -> list[int]:
    """The rows left out after a review was submitted: those ticked, those left out ``before``
    that the review had no room to show, and every blocked row when that was the choice."""
    ticked = {int(v) for v in form.getlist("exclude") if str(v).isdigit()}
    unseen = {int(n) for n in before} - _row_numbers(form.get("shown_rows"))
    return sorted(ticked | unseen | _row_numbers(form.get("exclude_blocked")))


async def resolve_import_csv(token: str, form) -> str:
    """CSV text from the staged reference (csv_ref). Empty if missing, invalid, expired, or foreign."""
    csv_ref = str(form.get("csv_ref", "") or "")
    if not csv_ref:
        return ""
    return await load_import_csv(token, csv_ref) or ""


# ---------------------------------------------------------------------------
# Column mapping
# ---------------------------------------------------------------------------


def _import_rows_label(n: int) -> str:
    """The import button, read right for one row."""
    return t("import.import_one_row") if n == 1 else t("import.import_all_rows", n=n)


def serve_import_template(app, area: str, home: str) -> None:
    """Serve the API's import template of ``area`` at the same path under the user's
    session, so a download link the assistant answers opens in the browser. A refusal
    shows on a page with a way back to ``home``."""
    from starlette.requests import Request
    from starlette.responses import RedirectResponse

    from ui.components.shell import base_shell, flash, page_header, page_title
    from ui.config import get_token
    from ui.streaming import ClosingStreamingResponse

    @app.get(f"{area}/import/template")
    async def import_template(request: Request):
        token = get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            chunks, headers = await api.import_template(token, area)
        except api.APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            return await base_shell(
                page_header(t("btn.download_template"), import_back_link(home)),
                flash(refusal_text(e.detail)),
                title=page_title("btn.download_template"), request=request,
            )
        return ClosingStreamingResponse(chunks, media_type=headers.get("content-type", "text/csv"),
                                        headers={k.title(): v for k, v in headers.items() if k != "content-type"})


def import_back_link(home: str) -> Any:
    """An upload page's Back, to the list the import belongs to."""
    return A(t("btn.back"), href=safe_url(home), cls="btn btn--secondary")


def import_page_header(title: str, home: str, base: str | None = None) -> FT:
    """An upload page's header: Back to ``home`` and the template download under ``base``, by default ``home/import``.
    The same before and after a failed upload."""
    from ui.components.shell import page_header

    return page_header(title,
                       import_back_link(home),
                       A(t("btn.download_template"), href=safe_url(f"{base or home + '/import'}/template"),
                         cls="btn btn--secondary"))


def import_upload_form(base: str, spec: CsvImportSpec, error: str | None = None, hint: str | None = None) -> FT:
    """The upload form of a mapped CSV import whose steps are under ``base``, with ``error`` after a failed upload."""
    return upload_form(
        cols=spec.cols,
        template_href=f"{base}/template",
        preview_action=f"{base}/preview",
        has_mapping=True,
        error=error,
        hint=hint,
    )


async def running_import_note(request, base: str) -> FT | str:
    """The way back to the imports the caller started under ``base`` that are still running."""
    user = str(get_claims(request).get("sub") or "")
    mine = [r for r in list(runs.values()) if r.shown and r.user == user and r.page["base"] == base]
    try:
        company_id = await _company_id(get_token(request)) if mine else ""
    except api.APIError:
        return ""  # the upload page itself does not depend on it
    return Div(*(P(t("import.still_running"), " ", A(t("import.see_progress"), href=f"/import/progress/{r.ref}"))
                 for r in mine if r.company_id == company_id), cls="flash flash--info") \
        if any(r.company_id == company_id for r in mine) else ""


async def import_upload_page(request, title_key: str, home: str, spec: CsvImportSpec, nav_active: str,
                             *extra: Any, error: str | None = None, base: str | None = None,
                             hint: str | None = None) -> Any:
    """Step 1 of a mapped CSV import under ``home``: its header, the upload form and any ``extra`` panels,
    the same after a failed upload, which shows ``error``."""
    from ui.components.shell import base_shell, page_title

    return await base_shell(
        import_page_header(t(title_key), home, base),
        await running_import_note(request, base or f"{home}/import"),
        import_upload_form(base or f"{home}/import", spec, error, hint),
        *extra,
        title=page_title(title_key),
        nav_active=nav_active,
        request=request,
    )


def serve_mapped_import_steps(app, *, home: str, title_key: str, spec: CsvImportSpec, nav_active: str,
                              upsert_key: str | None = None, upload_extra: Any = None,
                              label_keys: dict[str, str] | None = None, review_fields: Any = None,
                              base: str | None = None, validate: Any = None, errors_file: str,
                              aliases: dict[str, str] | None = None, upload_permission: str | None = None) -> None:
    """Serve steps 1 to 3 of a mapped CSV import under ``home``: ``/import/preview`` (upload, then map
    columns), ``/import/mapped`` (apply the mapping, then validate), ``/import/revalidate`` (on-screen
    fixes) and ``/import/errors`` (the rows with a problem, downloaded as ``errors_file``). ``upload_extra()`` returns the panels shown beside the upload form; ``review_fields(token, rows,
    form)`` returns the fields asked for on the review step. ``base`` replaces ``home/import`` as the address of
    the steps, ``validate(col, value, row)`` the check of a cell against ``spec``, ``aliases`` further headings of its columns,
    ``label_keys`` the translation key of each column's name, ``upload_permission`` the permission
    checked before a file over the one body limit is read (celerp.middleware._TABLE_FILE)."""
    from starlette.requests import Request
    from starlette.responses import RedirectResponse

    import ui.config as config
    from ui.components import shell

    base = base or f"{home}/import"
    if upload_permission:
        table_sender(f"{base}/preview", upload_permission)
    validate = validate or (lambda c, v, r: validate_cell(spec, c, v))

    async def upload_page(request, error: str) -> Any:
        extra = upload_extra() if upload_extra else ()
        return await import_upload_page(request, title_key, home, spec, nav_active, *extra, error=error, base=base)

    async def step_page(request, body: Any) -> Any:
        return await shell.base_shell(shell.page_header(t(title_key)), body, title=shell.page_title(title_key),
                                      nav_active=nav_active, request=request)

    def mapping_form(csv_cols: list[str], csv_ref: str, rows: list[dict], **kw: Any) -> FT:
        return column_mapping_form(
            csv_cols=csv_cols, target_cols=spec.cols, csv_ref=csv_ref, sample_rows=rows,
            confirm_action=f"{base}/mapped", back_href=base, required_targets=spec.required,
            col_labels=translated_labels(label_keys or {}), aliases=aliases, **kw,
        )

    async def review(token: str, csv_ref: str, rows: list[dict], cols: list[str], form: Any) -> FT:
        return validation_result(
            col_labels=translated_labels(label_keys or {}), csv_ref=csv_ref, rows=rows, cols=cols, validate=validate,
            confirm_action=f"{base}/confirm", error_report_action=f"{base}/errors", back_href=base,
            revalidate_action=f"{base}/revalidate", has_mapping=True, upsert_label=t(upsert_key) if upsert_key else None,
            form_fields=await review_fields(token, rows, form) if review_fields else "",
        )

    @app.post(f"{base}/preview")
    async def import_preview(request: Request):
        """Step 1: upload a file, then map its columns."""
        token = config.get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        rows, csv_ref, err = await stage_tabular_upload(token, await request.form())
        if err:
            return await upload_page(request, err)
        return await step_page(request, mapping_form(list(rows[0].keys()) if rows else [], csv_ref, rows))

    @app.post(f"{base}/mapped")
    async def import_mapped(request: Request):
        """Step 2: apply the column mapping, then validate."""
        token = config.get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_text = await resolve_import_csv(token, form)
        if not csv_text:
            return await upload_page(request, t("import.csv_expired"))
        original_cols = list(csv.DictReader(io.StringIO(csv_text)).fieldnames or [])
        mapping_errors = validate_column_mapping(form, original_cols, core_fields=set(spec.cols),
                                                 required_targets=spec.required)
        if mapping_errors:
            csv_ref = await stash_import_csv(token, csv_text, form=form)
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            return await step_page(request, mapping_form(original_cols, csv_ref, rows, errors=mapping_errors,
                                                         form_values=dict(form)))
        remapped_csv, remapped_cols = apply_column_mapping(form, csv_text)
        csv_ref = await stash_import_csv(token, remapped_csv, form=form)
        rows = list(csv.DictReader(io.StringIO(remapped_csv)))
        cols = remapped_cols or (list(rows[0].keys()) if rows else spec.cols)
        return await step_page(request, await review(token, csv_ref, rows, cols, None))

    @app.post(f"{base}/revalidate")
    async def import_revalidate(request: Request):
        """Step 3: apply the on-screen fixes, then validate again."""
        token = config.get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return import_upload_form(base, spec, error=t("import.csv_expired"))
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        cols = list(rows[0].keys()) if rows else spec.cols
        rows = apply_fixes_to_rows(form, rows, cols)
        csv_ref = await stash_import_csv(token, _rows_to_csv(rows, cols), form=form)
        return await review(token, csv_ref, rows, cols, form)

    serve_import_errors(app, base, spec.cols, validate, errors_file,
                        lambda request: upload_page(request, t("import.csv_expired")))


def serve_import_errors(app, base: str, cols: list[str], validate: ValidateFn, filename: str,
                        expired_page: Callable) -> None:
    """Serve ``base/errors``: the rows with a problem, downloaded as ``filename``, or
    ``expired_page(request)`` when the upload is gone."""
    from starlette.requests import Request
    from starlette.responses import RedirectResponse

    import ui.config as config

    @app.post(f"{base}/errors")
    async def import_errors(request: Request):
        token = config.get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        csv_data = await resolve_import_csv(token, await request.form())
        if not csv_data:
            return await expired_page(request)
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        return error_report_response(rows, list(rows[0].keys()) if rows else cols, validate, filename)


def _mapping_js_labels() -> dict[str, str]:
    """Translated labels the mapping dropdown JS reads at render time.

    Resolved in Python and handed to the JS as a single ``json.dumps`` config
    object (``_MAP_I18N``); the JS never carries English literals of its own.
    """
    return {
        "skip_badge": t("import.js_skip_badge"),
        "skip_title": t("import.js_skip_title"),
        "custom_badge": t("import.js_custom_badge"),
        "custom_title": t("import.js_custom_title"),
        "matched_title": t("import.js_matched_title"),
        "search_placeholder": t("import.js_search_placeholder"),
        "show_matched": t("import.js_show_matched"),
        "hide_matched": t("import.js_hide_matched"),
        "category_fields": t("import.js_category_fields"),
        "core_fields": t("import.js_core_fields"),
    }


def translated_labels(label_keys: dict[str, str]) -> dict[str, str]:
    """An importer's target labels in the reader's language, from target -> translation key."""
    return {col: t(key) for col, key in label_keys.items()}


def column_label(col: str, labels: dict[str, str]) -> str:
    """A target column's name for the reader: its translated label when the importer
    names it, else the key in words."""
    return labels.get(col) or col.replace("_", " ").title()


def column_mapping_form(
    *,
    csv_cols: list[str],
    target_cols: list[str],
    csv_ref: str,
    sample_rows: list[dict],
    confirm_action: str,
    back_href: str,
    required_targets: set[str] | None = None,
    category_attrs: list[str] | None = None,
    errors: list[str] | None = None,
    form_values: dict | None = None,
    col_labels: dict[str, str] | None = None,
    mutex_groups: list[list[str]] | None = None,
    skip_cols: frozenset[str] = SYSTEM_SKIP_COLS,
    custom_fields: bool = False,
    aliases: dict[str, str] | None = None,
) -> FT:
    """Render a horizontal spreadsheet-style column mapping UI.

    Each CSV column stays as a visual column with a searchable mapping dropdown
    and 3-5 sample data rows below - matching the user's spreadsheet mental model.
    ``col_labels`` names core and category targets in the reader's language; ``skip_cols``
    are the file's columns the importer manages itself, suggested as Skip. ``custom_fields``
    is for records that hold custom fields: a column no target matches is suggested as one.
    For any other record it is suggested as Skip and custom is not offered. ``aliases`` are further header names
    suggested as their target, such as the headers of the importer's own template.
    """
    attrs = category_attrs or []
    unmatched = MAPPING_ATTRIBUTE if custom_fields else MAPPING_SKIP
    suggested = {col: unmatched if target == MAPPING_ATTRIBUTE else target for col, target in
                 suggest_mapping(csv_cols, target_cols, category_attrs=attrs, skip_cols=skip_cols,
                                 aliases=aliases).items()}
    req = required_targets or set()
    fv = form_values or {}
    preview = sample_rows[:5]
    _col_labels = col_labels or {}
    _mutex_groups = mutex_groups or []

    error_block = ""
    if errors:
        error_items = [Li(e) for e in errors]
        error_block = Div(Ul(*error_items, cls="error-list"), cls="flash flash--error")

    # Build option definitions for JS (shared across all columns)
    # Format: [{value, label, group, required}]
    import json as _json
    option_defs = []
    # Special options first (top of list)
    if custom_fields:
        option_defs.append({"value": MAPPING_ATTRIBUTE, "label": t("import.opt_import_as_custom"), "group": "action"})
    option_defs.append({"value": MAPPING_SKIP, "label": t("import.opt_skip"), "group": "action"})
    # Core fields
    for tc in target_cols:
        label = column_label(tc, _col_labels)
        if tc in req:
            label += " *"
        option_defs.append({"value": tc, "label": label, "group": "core"})
    # Category attribute fields, never a second entry for a core field
    for attr_key in attrs:
        if attr_key in target_cols:
            continue
        attr_val = f"{MAPPING_ATTR_PREFIX}{attr_key}"
        label = column_label(attr_key, _col_labels)
        option_defs.append({"value": attr_val, "label": label, "group": "category"})

    # Build per-column header cells
    mapping_cells = []
    for csv_col in csv_cols:
        target = str(fv.get(f"map__{csv_col}", "")) or suggested.get(csv_col, unmatched)
        attr_name = str(fv.get(f"attr_name__{csv_col}", "")) or csv_col
        is_custom = target == MAPPING_ATTRIBUTE

        safe_col = csv_col.replace(" ", "_").replace(".", "_")
        hidden_id = f"map-hidden-{safe_col}"
        attr_input_id = f"attr-name-{safe_col}"
        dropdown_id = f"map-dd-{safe_col}"

        mapping_cells.append(Th(
            Div(
                # Hidden input carries the actual form value
                Input(type="hidden", name=f"map__{csv_col}", id=hidden_id, value=target),
                # Custom searchable dropdown container (built by JS)
                Div(id=dropdown_id, cls="mapping-dropdown",
                    data_col=csv_col, data_value=target),
                Input(
                    type="text",
                    name=f"attr_name__{csv_col}",
                    id=attr_input_id,
                    value=attr_name,
                    placeholder=t("import.custom_field_name_placeholder"),
                    cls="form-input form-input--sm mapping-attr-input",
                    style="" if is_custom else "display:none",
                ),
                # Badge placeholder (managed by JS)
                Span(cls="mapping-badge"),
                cls="mapping-col-header",
            ),
            cls="mapping-th",
        ))

    # CSV header row (original column names, muted)
    header_cells = [Td(Span(col, cls="text-muted"), cls="cell") for col in csv_cols]

    # Data preview rows
    data_rows = []
    for row in preview:
        cells = []
        for col in csv_cols:
            val = str(row.get(col, "")).strip()
            cells.append(Td(val[:60] if val else Span("--", cls="text-muted"), cls="cell"))
        data_rows.append(Tr(*cells, cls="data-row"))

    # Warning about unmapped required fields (strip attr prefix for comparison)
    mapped_targets = set()
    for c in csv_cols:
        v = str(fv.get(f"map__{c}", "")) or suggested.get(c, unmatched)
        if v not in (MAPPING_ATTRIBUTE, MAPPING_SKIP):
            mapped_targets.add(v.removeprefix(MAPPING_ATTR_PREFIX) if v.startswith(MAPPING_ATTR_PREFIX) else v)
    missing_required = req - mapped_targets
    warning = ""
    if missing_required:
        names = ", ".join(sorted(column_label(c, _col_labels) for c in missing_required))
        warning = P(
            t("import.required_not_mapped", names=names),
            cls="flash flash--warning",
        )

    row_count = len(sample_rows)
    showing_hint = (
        P(t("import.showing_rows", n=len(preview), total=row_count), cls="import-hint")
        if row_count > 5 else ""
    )

    return Div(
        _step_indicator(2, has_mapping=True),
        H3(t("page.map_columns"), cls="settings-section-title"),
        P(
            t("import.map_intro" if custom_fields else "import.map_intro_no_custom"),
            cls="import-hint",
        ),
        error_block,
        _notes_of(csv_ref),
        warning,
        Form(
            Input(type="hidden", name="csv_ref", value=csv_ref),
            Div(
                Table(
                    Thead(Tr(*mapping_cells)),
                    Tbody(
                        Tr(*header_cells, cls="mapping-original-header"),
                        *data_rows,
                    ),
                    cls="data-table column-mapping-table",
                ),
                cls="mapping-scroll-wrapper",
            ),
            showing_hint,
            Div(
                Button(t("btn.continue_to_preview"), type="button", cls="btn btn--primary",
                       data_busy=t("import.processing"),
                       onclick="this.disabled=true;this.textContent=this.dataset.busy;this.classList.add('btn--disabled');this.form.submit()"),
                A(t("btn.cancel"), href=safe_url(back_href), cls="btn btn--secondary"),
                cls="flex-row gap-sm mt-md",
            ),
            method="post",
            action=safe_url(confirm_action),
        ),
        Template(icon("check"), id="mapping-matched-icon"),
        Script(_MAPPING_JS, data_cfg=js_value({"options": option_defs, "mutex": _mutex_groups,
                                               "labels": _mapping_js_labels()})),
        id="import-preview",
        cls="import-panel",
    )


_MAPPING_JS = """
var _MAP_CFG = JSON.parse(document.currentScript.dataset.cfg);
var _MAPPING_OPTIONS = _MAP_CFG.options;
var _MUTEX_GROUPS = _MAP_CFG.mutex;
var _MAP_I18N = _MAP_CFG.labels;
(function() {
  var ATTR = '__attr__', SKIP = '__skip__';
  var allDropdowns = [];  // track all instances for cross-column awareness

  // Collect all currently selected values across columns (excluding self)
  function getUsedValues(excludeCol) {
    var used = {};
    allDropdowns.forEach(function(dd) {
      if (dd.col === excludeCol) return;
      var v = dd.hiddenInput.value;
      if (v && v !== ATTR && v !== SKIP) used[v] = dd.col;
    });
    return used;
  }

  // Update badge for a dropdown
  function updateBadge(dd) {
    var badge = dd.container.closest('.mapping-col-header').querySelector('.mapping-badge');
    if (!badge) return;
    var v = dd.hiddenInput.value;
    badge.className = 'mapping-badge';
    badge.removeAttribute('role');
    badge.removeAttribute('aria-label');
    if (v === SKIP) {
      badge.textContent = _MAP_I18N.skip_badge; badge.classList.add('mapping-badge--skip'); badge.title = _MAP_I18N.skip_title;
    } else if (v === ATTR) {
      badge.textContent = _MAP_I18N.custom_badge; badge.classList.add('mapping-badge--attr'); badge.title = _MAP_I18N.custom_title;
    } else {
      badge.replaceChildren(document.getElementById('mapping-matched-icon').content.cloneNode(true));
      badge.classList.add('mapping-badge--matched');
      badge.title = _MAP_I18N.matched_title;
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', _MAP_I18N.matched_title);
    }
  }

  // Update column dim state
  function updateColumnDim(dd) {
    var th = dd.container.closest('.mapping-th');
    if (!th) return;
    var idx = Array.from(th.parentNode.children).indexOf(th);
    var tbody = th.closest('table').querySelector('tbody');
    if (!tbody) return;
    var isSkip = dd.hiddenInput.value === SKIP;
    tbody.querySelectorAll('tr').forEach(function(tr) {
      var td = tr.children[idx];
      if (td) td.classList.toggle('mapping-col--skipped', isSkip);
    });
  }

  // Update custom name input visibility
  function updateAttrInput(dd) {
    var safe = dd.col.replace(/ /g, '_').replace(/\\./g, '_');
    var inp = document.getElementById('attr-name-' + safe);
    if (inp) inp.style.display = (dd.hiddenInput.value === ATTR) ? '' : 'none';
  }

  // Get display label for a value
  function labelFor(val) {
    for (var i = 0; i < _MAPPING_OPTIONS.length; i++) {
      if (_MAPPING_OPTIONS[i].value === val) return _MAPPING_OPTIONS[i].label;
    }
    return val;
  }

  // Build one searchable dropdown
  function initDropdown(el) {
    var col = el.dataset.col;
    var currentVal = el.dataset.value;
    var safe = col.replace(/ /g, '_').replace(/\\./g, '_');
    var hiddenInput = document.getElementById('map-hidden-' + safe);

    var dd = { col: col, container: el, hiddenInput: hiddenInput, open: false, showMatched: false };
    allDropdowns.push(dd);

    // Trigger button (shows current selection)
    var trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'mapping-dd-trigger form-input form-input--sm';
    trigger.textContent = labelFor(currentVal);
    el.appendChild(trigger);

    // Dropdown panel
    var panel = document.createElement('div');
    panel.className = 'mapping-dd-panel';
    panel.style.display = 'none';
    el.appendChild(panel);

    // Search input
    var search = document.createElement('input');
    search.type = 'text';
    search.className = 'mapping-dd-search';
    search.placeholder = _MAP_I18N.search_placeholder;
    panel.appendChild(search);

    // Options list
    var optList = document.createElement('div');
    optList.className = 'mapping-dd-options';
    panel.appendChild(optList);

    // "Show already matched" toggle
    var toggleRow = document.createElement('div');
    toggleRow.className = 'mapping-dd-toggle-matched';
    var toggleLink = document.createElement('a');
    celerpSetUrl(toggleLink, 'href', '#');
    toggleLink.textContent = _MAP_I18N.show_matched;
    toggleRow.appendChild(toggleLink);
    panel.appendChild(toggleRow);

    function renderOptions() {
      optList.replaceChildren();
      var q = search.value.toLowerCase();
      var used = getUsedValues(col);
      var lastGroup = '';

      _MAPPING_OPTIONS.forEach(function(opt) {
        var isUsed = (opt.value !== ATTR && opt.value !== SKIP && used[opt.value]);
        // If used by another column and not showing matched, hide it
        if (isUsed && !dd.showMatched) return;
        // Search filter
        if (q && opt.label.toLowerCase().indexOf(q) === -1 && opt.value.toLowerCase().indexOf(q) === -1) return;

        // Group separator
        if (opt.group !== lastGroup && lastGroup !== '') {
          var sep = document.createElement('div');
          sep.className = 'mapping-dd-sep';
          if (opt.group === 'category') sep.textContent = _MAP_I18N.category_fields;
          else if (opt.group === 'core') sep.textContent = _MAP_I18N.core_fields;
          optList.appendChild(sep);
        }
        lastGroup = opt.group;

        var item = document.createElement('div');
        item.className = 'mapping-dd-item';
        if (opt.value === hiddenInput.value) item.classList.add('mapping-dd-item--selected');
        if (isUsed) item.classList.add('mapping-dd-item--used');

        var labelSpan = document.createElement('span');
        labelSpan.textContent = opt.label;
        item.appendChild(labelSpan);

        if (isUsed) {
          var usedBy = document.createElement('span');
          usedBy.className = 'mapping-dd-used-by';
          usedBy.textContent = '(' + used[opt.value] + ')';
          item.appendChild(usedBy);
        }

        item.addEventListener('click', function() {
          // If selecting an option used by another column, unmatch that column
          if (isUsed) {
            allDropdowns.forEach(function(other) {
              if (other.col === used[opt.value]) {
                other.hiddenInput.value = ATTR;
                other.container.querySelector('.mapping-dd-trigger').textContent = labelFor(ATTR);
                updateBadge(other);
                updateColumnDim(other);
                updateAttrInput(other);
              }
            });
          }
          hiddenInput.value = opt.value;
          trigger.textContent = opt.label;
          closePanel();
          updateBadge(dd);
          updateColumnDim(dd);
          updateAttrInput(dd);
          // Mutex groups: if selected value is in a group, set all other group members to Skip
          var SKIP = '__skip__';
          if (typeof _MUTEX_GROUPS !== 'undefined') {
            _MUTEX_GROUPS.forEach(function(group) {
              if (group.indexOf(opt.value) !== -1) {
                allDropdowns.forEach(function(other) {
                  if (other !== dd && group.indexOf(other.hiddenInput.value) !== -1) {
                    other.hiddenInput.value = SKIP;
                    other.container.querySelector('.mapping-dd-trigger').textContent = labelFor(SKIP);
                    updateBadge(other);
                    updateColumnDim(other);
                    updateAttrInput(other);
                  }
                });
              }
            });
          }
          // Re-render all other open panels to update used state
          allDropdowns.forEach(function(other) {
            if (other !== dd && other.open) other.render();
          });
        });

        optList.appendChild(item);
      });

      // Show/hide the toggle based on whether there are hidden matched items
      var hasHidden = false;
      if (!dd.showMatched) {
        _MAPPING_OPTIONS.forEach(function(opt) {
          if (opt.value !== ATTR && opt.value !== SKIP && used[opt.value]) hasHidden = true;
        });
      }
      toggleRow.style.display = hasHidden || dd.showMatched ? '' : 'none';
      toggleLink.textContent = dd.showMatched ? _MAP_I18N.hide_matched : _MAP_I18N.show_matched;
    }

    dd.render = renderOptions;

    function positionPanel() {
      var rect = trigger.getBoundingClientRect();
      panel.style.top = rect.bottom + 2 + 'px';
      panel.style.left = rect.left + 'px';
      panel.style.minWidth = Math.max(220, rect.width) + 'px';
      // If panel would overflow below viewport, open upward
      var panelH = panel.offsetHeight || 320;
      if (rect.bottom + panelH + 10 > window.innerHeight) {
        panel.style.top = Math.max(4, rect.top - panelH - 2) + 'px';
      }
    }

    function openPanel() {
      // Close all other panels first
      allDropdowns.forEach(function(other) {
        if (other !== dd && other.open) {
          other.container.querySelector('.mapping-dd-panel').style.display = 'none';
          other.open = false;
        }
      });
      panel.style.display = 'flex';
      dd.open = true;
      search.value = '';
      dd.showMatched = false;
      renderOptions();
      positionPanel();
      followAnchor(panel, trigger, positionPanel);
      search.focus();
    }

    function closePanel() {
      panel.style.display = 'none';
      dd.open = false;
    }

    trigger.addEventListener('mousedown', function(e) { e.stopPropagation(); });
    trigger.addEventListener('click', function(e) {
      e.preventDefault();
      e.stopPropagation();
      if (dd.open) closePanel(); else openPanel();
    });

    search.addEventListener('input', renderOptions);
    search.addEventListener('click', function(e) { e.stopPropagation(); });

    toggleLink.addEventListener('click', function(e) {
      e.preventDefault();
      e.stopPropagation();
      dd.showMatched = !dd.showMatched;
      renderOptions();
    });

    panel.addEventListener('click', function(e) { e.stopPropagation(); });
    panel.addEventListener('mousedown', function(e) { e.stopPropagation(); });

    // Init badge + dim
    updateBadge(dd);
    updateColumnDim(dd);
  }

  // Initialize all dropdowns
  document.querySelectorAll('.mapping-dropdown').forEach(initDropdown);

  // Close panels on an outside click. A scroll leaves an open panel open beside its button.
  document.addEventListener('mousedown', function(e) {
    allDropdowns.forEach(function(dd) {
      if (!dd.open) return;
      var panel = dd.container.querySelector('.mapping-dd-panel');
      var rect = panel.getBoundingClientRect();
      // Coordinate check: covers scrollbar clicks that don't register on the panel element
      if (e.clientX >= rect.left && e.clientX <= rect.right &&
          e.clientY >= rect.top && e.clientY <= rect.bottom) return;
      var trigger = dd.container.querySelector('.mapping-dd-trigger');
      if (trigger && trigger.contains(e.target)) return;
      panel.style.display = 'none';
      dd.open = false;
    });
  });
})();
"""



def _step_indicator(current: int, has_mapping: bool = False, *, all_done: bool = False) -> FT:
    """Render the step indicator bar.

    ``current`` is 1-indexed.  Steps without mapping: Upload, Review, Import.
    Steps with mapping: Upload, Map Columns, Review, Import.
    ``all_done`` marks every step as completed (for result panels).
    """
    steps = (
        [t("import.step_upload"), t("import.step_map_columns"), t("inv.review"), t("btn.import")]
        if has_mapping
        else [t("import.step_upload"), t("inv.review"), t("btn.import")]
    )
    parts: list[Any] = []
    for i, label in enumerate(steps, 1):
        if all_done:
            cls = "import-step import-step--done"
        elif i < current:
            cls = "import-step import-step--done"
        elif i == current:
            cls = "import-step import-step--active"
        else:
            cls = "import-step"
        number = icon("check") if (all_done or i < current) else str(i)
        parts.append(Span(
            Span(number, cls="import-step-num"),
            label,
            cls=cls,
        ))
        if i < len(steps):
            parts.append(Span("→", cls="import-step-arrow"))
    return Div(*parts, cls="import-steps")


_DROPZONE_JS = """
(function(){
  var dz=document.getElementById('import-dropzone');
  var fi=document.getElementById('csv_file');
  var info=document.getElementById('dropzone-file-info');
  var previewBtn=document.getElementById('csv-preview-btn');
  if(!dz||!fi) return;
  dz.addEventListener('click',function(){fi.click()});
  dz.addEventListener('dragover',function(e){e.preventDefault();dz.classList.add('import-dropzone--dragover')});
  dz.addEventListener('dragleave',function(){dz.classList.remove('import-dropzone--dragover')});
  dz.addEventListener('drop',function(e){
    e.preventDefault();dz.classList.remove('import-dropzone--dragover');
    if(e.dataTransfer.files.length){fi.files=e.dataTransfer.files;_showFile(fi.files[0])}
  });
  fi.addEventListener('change',function(){if(fi.files.length) _showFile(fi.files[0])});
  var big=document.getElementById('dropzone-too-big');
  fi.form.addEventListener('submit',function(e){if(big.textContent) e.preventDefault()});
  function _showFile(f){
    var mb=f.size/1048576;
    big.textContent=mb>Number(dz.dataset.maxMb)?dz.dataset.tooBig.replace('{size}',(Math.ceil(mb*10)/10).toLocaleString(document.documentElement.lang||undefined)):'';
    big.style.display=big.textContent?'':'none';
    var kb=(f.size/1024).toFixed(1);
    info.textContent=f.name+' ('+kb+' KB)';
    info.style.display='inline-flex';
    if(previewBtn){
      previewBtn.disabled=false;
      previewBtn.classList.remove('btn--disabled');
      previewBtn.classList.add('btn--ready');
      previewBtn.title='';
    }
  }
})();
"""


def _choice_picker(name: str, label: str, options: list[str | tuple[str, str]]) -> FT:
    return Label(
        label,
        searchable_select(name, options, aria_label=label),
        cls="form-label",
        style="display:block; margin-bottom: 12px;",
    )


def _header_line_label(index: int, line: list[str]) -> str:
    cells = " | ".join(c.strip() for c in line if str(c).strip()) or "--"
    return t("import.header_row_option", n=index + 1, cells=cells[:80] + ("..." if len(cells) > 80 else ""))


def source_choices(encodings: dict[str, str], sheets: list[str], header_lines: list[list[str]]) -> list[FT]:
    """A picker for each thing a file leaves open: its letters, its sheet, its header row."""
    return [
        *([_choice_picker("encoding", t("import.encoding_label"),
                          [(name, f"{sample} ({name})") for name, sample in encodings.items()])] if encodings else []),
        *([_choice_picker("sheet", t("import.sheet_label"), sheets)] if sheets else []),
        *([_choice_picker("header_row", t("import.header_row_label"),
                          [(str(i), _header_line_label(i, line)) for i, line in enumerate(header_lines)],
                          )] if header_lines else []),
    ]


def _source_choice_form(error: UploadError, preview_action: str) -> FT:
    """Choose the letters, sheet or header row of the staged file, without uploading it again."""
    return Form(
        Input(type="hidden", name="source_ref", value=error.source_ref),
        Input(type="hidden", name="sheet", value=error.sheet) if error.sheet else "",
        Input(type="hidden", name="encoding", value=error.encoding) if error.encoding else "",
        Input(type="hidden", name=CELERP_EXPORT_FIELD, value="1") if error.celerp_export else "",
        *source_choices(error.encodings, error.sheets, error.header_lines),
        Button(t("btn.continue"), cls="btn btn--primary", type="submit"),
        method="post",
        action=safe_url(preview_action),
        enctype="multipart/form-data",
        cls="import-source-choice",
    )


def upload_form(
    *,
    cols: list[str] | None = None,
    template_href: str,
    preview_action: str,
    error: str | None = None,
    hint: str | None = None,
    has_mapping: bool = False,
    max_rows: int = tabular.MAX_ROWS,
) -> FT:
    mb = min(tabular.MAX_TABLE_BYTES, body_limit(preview_action)) // (1024 * 1024)
    return Div(
        _step_indicator(1, has_mapping=has_mapping),
        P(error, cls="flash flash--error") if error else "",
        _source_choice_form(error, preview_action) if isinstance(error, UploadError) and error.asks else "",
        P(hint, cls="form-hint", style="margin:0 0 8px") if hint else "",
        Form(
            Input(type="file", id="csv_file", name="csv_file", accept=TABLE_ACCEPT,
                  required=True, style="display:none"),
            Div(
                Div(icon("file-text"), cls="import-dropzone-icon"),
                Div(t("msg.drag_your_file_here_or_click_to_browse"), cls="import-dropzone-text"),
                Div(t("msg.accepted_formats_import"), cls="import-dropzone-hint"),
                Div(t("import.limit_hint", rows=f"{max_rows:,}", mb=mb, cols=tabular.MAX_CELLS // max_rows),
                    cls="import-dropzone-hint"),
                Span(id="dropzone-file-info", cls="import-dropzone-file", style="display:none"),
                Div(
                    A(t("btn.download_template"), href=safe_url(template_href), cls="link",
                      onclick="event.stopPropagation()"),
                    cls="import-dropzone-template",
                ),
                id="import-dropzone",
                cls="import-dropzone",
                data_max_mb=str(mb),
                data_too_big=t("import.err_file_size", mb=mb, size="{size}"),
            ),
            P(id="dropzone-too-big", cls="flash flash--error", role="alert", style="display:none"),
            Label(Input(type="checkbox", name=CELERP_EXPORT_FIELD, value="1"), " " + t("import.celerp_export_label"),
                  title=t("import.celerp_export_hint"), cls="form-hint", style="display:block;margin-top:8px"),
            Button(t("btn.preview"), id="csv-preview-btn", cls="btn btn--primary btn--disabled", type="submit", disabled=True, title=t("import.upload_first_hint"), style="margin-top: 12px;"),
            method="post",
            action=safe_url(preview_action),
            enctype="multipart/form-data",
        ),
        Script(_DROPZONE_JS),
        cls="import-panel",
    )


class UploadError(str):
    """An upload error message that asks the user to choose: a sheet of the
    workbook (``sheets``) or the line of the file that holds the column names
    (``header_lines``). ``source_ref`` is the staged file the choice applies to."""

    sheets: list[str]
    header_lines: list[list[str]]
    filename: str
    sheet: str | None
    source_ref: str
    celerp_export: bool
    encodings: dict[str, str]
    encoding: str | None

    def __new__(
        cls, message: str, sheets: list[str] | None = None, *,
        header_lines: list[list[str]] | None = None, filename: str = "", sheet: str | None = None,
        encodings: dict[str, str] | None = None,
    ) -> "UploadError":
        obj = super().__new__(cls, message)
        obj.sheets = list(sheets or [])
        obj.header_lines = list(header_lines or [])
        obj.encodings = dict(encodings or {})
        obj.encoding = None
        obj.filename = filename
        obj.sheet = sheet
        obj.source_ref = ""
        obj.celerp_export = False
        return obj

    @property
    def asks(self) -> bool:
        return bool(self.sheets or self.header_lines or self.encodings)


async def _upload_content(form: Any) -> tuple[bytes, str, str | None]:
    """(content, filename, error) of the uploaded file."""
    file_obj = form.get("csv_file")
    if not file_obj or not hasattr(file_obj, "read"):
        return b"", "", t("import.err_select_file")
    filename = getattr(file_obj, "filename", None) or "upload.csv"
    try:
        return await tabular.read_upload_bytes(file_obj), filename, None
    except tabular.TabularError as exc:
        return b"", filename, t("import.err_read_file", file=filename, detail=str(exc))


def read_tabular_source(
    content: bytes, filename: str, *, sheet: str | None = None, header_row: int | None = None, known: Any = (),
    celerp_export: bool = False, encoding: str | None = None, notes: list[dict] | None = None,
) -> tuple[list[dict], int | None, str | None]:
    """Return (rows, header row, error) for the bytes of a CSV, text or workbook file.

    Both formats go through ``tabular.read_table_at_header``, so a workbook and
    the same data saved as CSV yield identical rows and choose their header row
    the same way. A workbook with several sheets that hold data, or a file whose
    header row is not clear, is never read until the user chooses; the error
    then carries what to choose from. Every message names the file, and only a
    CSV file is ever described as CSV.

    Reading takes seconds for a large file, so an async caller runs this in a thread.

    Every cell reads exactly as written, except what ``notes`` receives a message about. A text
    whose letters could be read more than one way is read in ``encoding`` once chosen. Only a CSV file the user marks as a
    Celerp export (``celerp_export``) has the quote the export put before a
    formula character taken off, so the stored value comes back; a workbook is
    never a Celerp export.
    """
    try:
        fieldnames, rows, header_row = tabular.read_table_at_header(
            content, filename, sheet=sheet, header_row=header_row, known=known, encoding=encoding, notes=notes,
        )
    except csv.Error:
        return [], None, t("import.err_parse", file=filename)
    except tabular.TabularError as exc:
        if exc.encodings:
            return [], None, UploadError(t("import.err_choose_encoding", file=filename), encodings=exc.encodings,
                                         filename=filename)
        if exc.code == "encoding":
            return [], None, str(exc)
        if exc.sheets:
            return [], None, UploadError(t("import.err_choose_sheet", file=filename), sheets=exc.sheets,
                                         filename=filename)
        if exc.header_lines:
            return [], None, UploadError(t("import.err_choose_header", file=filename),
                                         header_lines=exc.header_lines, filename=filename, sheet=sheet)
        if exc.code in ("extra_columns", "no_header", "empty"):
            return [], None, t(f"import.err_{exc.code}", file=filename)
        return [], None, t("import.err_read_file", file=filename, detail=str(exc))
    names = [str(f or "").strip() for f in fieldnames]
    if not names or "" in names:
        return [], None, t("import.err_no_header", file=filename)
    if not rows:
        return [], None, t("import.err_empty", file=filename)
    if celerp_export and not tabular.is_workbook(filename):
        csv_unquote_rows(rows)
    return rows, header_row, None


async def read_tabular_upload(form: Any, known: Any = ()) -> tuple[list[dict], str | None]:
    """Return (rows, error) for an uploaded CSV, text or workbook file (``read_tabular_source``)."""
    content, filename, err = await _upload_content(form)
    if err:
        return [], err
    sheet, header_row = _source_choice(form)
    rows, _header_row, err = await asyncio.to_thread(
        read_tabular_source, content, filename, sheet=sheet, header_row=header_row, known=known,
        celerp_export=bool(form.get(CELERP_EXPORT_FIELD)),
    )
    return rows, err


# ── Inline fix error panel ────────────────────────────────────────────────────

_INLINE_FIX_JS = """
(function() {
  window.csvFillColumn = function(col) {
    var input = document.getElementById('fill-' + col);
    if (!input) return;
    var val = input.value;
    if (!val) return;
    document.querySelectorAll('[data-col="' + col + '"]').forEach(function(el) {
      el.value = val;
      el.classList.remove('input--error');
    });
  };

  // Serialize all editable cells into fixes_json before htmx sends the form.
  // htmx does not fire the native 'submit' event; use htmx:configRequest instead.
  // This keeps the field count at 2 (csv_ref + fixes_json) regardless of
  // how many error cells exist, avoiding Starlette's max_fields=1000 limit.
  document.addEventListener('htmx:configRequest', function(e) {
    var form = e.detail.elt;
    if (!form || !form.querySelector('input[name="fixes_json"]')) return;
    var fixes = {};
    form.querySelectorAll('[data-row][data-col]').forEach(function(el) {
      fixes[el.dataset.row + '__' + el.dataset.col] = el.value;
    });
    e.detail.parameters.fixes_json = JSON.stringify(fixes);
  });
})();
"""


def _bold_count(sentence: str, n: int) -> tuple:
    """A translated sentence with its ``{n}`` placeholder as a bold count."""
    pre, _, post = sentence.partition("{n}")
    return pre, Strong(str(n)), post

_INLINE_FIX_CSS = """
.csv-fix-panel { margin-top: 12px; }
.csv-fix-summary { font-size: 13px; margin-bottom: 12px; }
.csv-fix-summary strong { color: var(--c-orange, #f59e0b); }
.csv-fill-bars { display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px;
  padding: 10px 12px; background: var(--c-bg2); border-radius: var(--radius);
  border: 1px solid var(--c-border); }
.csv-fill-bar { display: flex; align-items: center; gap: 8px; font-size: 12px; }
.csv-fill-bar label { min-width: 120px; font-weight: 500; }
.csv-fill-bar input { flex: 1; max-width: 200px; }
.csv-fix-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.csv-fix-table th { text-align: center; padding: 6px 8px; font-size: 11px;
  color: var(--c-text2); border-bottom: 1px solid var(--c-border); }
.csv-fix-table td { padding: 4px 6px; border-bottom: 1px solid var(--c-border); }
.csv-fix-table .cell-ro { color: var(--c-text2); font-size: 11px; }
.csv-fix-table input.cell-edit { width: 100%; box-sizing: border-box; padding: 3px 6px;
  font-size: 12px; border: 1px solid var(--c-border); border-radius: var(--radius); }
.csv-fix-table input.input--error { border-color: var(--c-red, #ef4444);
  background: rgba(239,68,68,0.06); }
.csv-ok-count { font-size: 12px; color: var(--c-text2); margin-top: 6px; }
.csv-fix-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 14px; }
"""


def _fix_errors_panel(
    rows: list[dict],
    cols: list[str],
    validate: ValidateFn,
    error_row_indices: list[int],
    error_cols: set[str],
    total_errors: int,
    csv_ref: str,
    revalidate_action: str,
    error_report_action: str,
    back_href: str,
    has_mapping: bool = False,
    *,
    col_labels: dict[str, str],
    notes: Any = "",
) -> FT:
    """Inline-fix error panel: editable error cells + fill-all bars."""
    ok_count = len(rows) - len(error_row_indices)
    visible_cols = [c for c in cols if c in _IDENTIFIER_COLS or c in error_cols]
    review_step = 3 if has_mapping else 2

    # Progress bar percentage
    pct = round(ok_count / len(rows) * 100) if rows else 0

    # Per-column error counts
    col_error_counts: dict[str, int] = {}
    for col in cols:
        if col not in error_cols:
            continue
        col_error_counts[col] = sum(
            1 for ri in error_row_indices
            if not validate(col, str(rows[ri].get(col, "")), rows[ri])
        )

    # Fill-all bars for error columns with many errors (>1 error row)
    fill_bars = []
    for col in cols:
        if col not in error_cols:
            continue
        col_error_count = col_error_counts.get(col, 0)
        if col_error_count > 1:
            label = column_label(col, col_labels)
            fill_widget = Input(
                type="text", id=f"fill-{col}",
                placeholder=t("import.fill_placeholder", label=label),
                cls="form-input form-input--sm",
            )
            fill_bars.append(Div(
                Label(f"{label} " + t("import.n_rows_paren", n=col_error_count), _for=f"fill-{col}"),
                fill_widget,
                Button(t("btn.apply"),
                    type="button",
                    onclick=call('csvFillColumn', col),
                    cls="btn btn--secondary btn--xs",
                ),
                cls="csv-fill-bar",
            ))

    fill_section = ""
    if fill_bars:
        fill_section = Details(
            Summary(t("msg.bulk_fix_tools")),
            Div(
                P(t("msg.fill_entire_columns_at_once"), cls="form-hint", style="margin:0 0 6px"),
                *fill_bars,
                cls="csv-fill-bars",
            ),
            cls="mt-sm",
        )

    # Table: identifier cols read-only, error cols editable
    # Row number + error badge headers
    _COL_TOOLTIPS: dict[str, str] = {
        "name": t("import.tooltip_name"),
        "sell_by": t("import.tooltip_sell_by"),
    }

    header_cells = [Th("#", cls="csv-th")]
    for col in visible_cols:
        label = column_label(col, col_labels)
        is_err_col = col in error_cols
        n_err = col_error_counts.get(col, 0)
        badge = (" " + t("import.n_errors_paren_one" if n_err == 1 else "import.n_errors_paren_many", n=n_err)
                 if is_err_col else "")
        tooltip = _COL_TOOLTIPS.get(col)
        th_content: Any = (
            Span(
                f"{label}{badge}",
                title=tooltip,
                style="cursor:help;border-bottom:1px dotted currentColor",
            )
            if tooltip
            else f"{label}{badge}"
        )
        header_cells.append(Th(th_content, cls="csv-th--error" if is_err_col else ""))

    body_rows = []
    for err_idx, ri in enumerate(error_row_indices):
        row = rows[ri]
        bad = set(_row_errors(row, cols, validate))
        cells = [Td(str(ri + 1), cls="cell-ro")]  # 1-indexed row number
        for col in visible_cols:
            val = str(row.get(col, ""))
            if col in error_cols:
                is_bad = col in bad
                err_cls = f"cell-edit{'  input--error' if is_bad else ''}"
                cells.append(Td(Input(
                    type="text",
                    value=val,
                    data_col=col,
                    data_row=str(ri),
                    cls=err_cls,
                )))
            else:
                cells.append(Td(val, cls="cell-ro"))
        body_rows.append(Tr(*cells, cls="data-row"))

    # Error navigation JS. The "{pos} of {total}" counter text comes from the
    # label's data-fmt attribute (translated in Python), never spliced into JS.
    err_nav_js = """
(function(){
  var pos=0,rows=document.querySelectorAll('.csv-fix-table .data-row');
  var total=rows.length,lbl=document.getElementById('err-pos-label');
  var fmt=(lbl&&lbl.dataset.fmt)||'{pos} of {total}';
  function fmtLabel(p,n){return fmt.replace('{pos}',p).replace('{total}',n)}
  function go(d){if(!total)return;pos=((pos+d)%total+total)%total;rows[pos].scrollIntoView({block:'center'});if(lbl)lbl.textContent=fmtLabel(pos+1,total)}
  window.errPrev=function(){go(-1)};window.errNext=function(){go(1)};
  if(lbl) lbl.textContent=fmtLabel(1,total);
})();
"""

    return Div(
        Style(_INLINE_FIX_CSS),
        _step_indicator(review_step, has_mapping=has_mapping),
        Div(
            notes,
            P(
                # The count is bolded inside the one translated sentence.
                *_bold_count(t("import.cells_need_fixing_one" if total_errors == 1 else "import.cells_need_fixing_many",
                               n="{n}", rows=len(error_row_indices), total=len(rows)), total_errors),
                cls="csv-fix-summary",
            ),
            Div(
                Div(style=f"width:{pct}%", cls="import-progress-fill"),
                cls="import-progress",
            ),
            P(t("import.rows_valid", ok=ok_count, total=len(rows)), cls="csv-ok-count"),
            Div(
                Span(id="err-pos-label", cls="import-err-pos", data_fmt=t("import.err_pos_fmt")),
                Button(t("btn.prev"), type="button", onclick="errPrev()", cls="btn btn--ghost btn--xs"),
                Button(t("btn.next"), type="button", onclick="errNext()", cls="btn btn--ghost btn--xs"),
                cls="import-err-nav",
            ) if error_row_indices else "",
            fill_section,
            Form(
                Input(type="hidden", name="csv_ref", value=csv_ref),
                Input(type="hidden", name="fixes_json", value=""),
                Table(
                    Thead(Tr(*header_cells)),
                    Tbody(*body_rows),
                    cls="csv-fix-table data-table",
                ),
                Div(
                    Button(import_icon(), t("btn.fix_import"),
                        type="submit",
                        cls="btn btn--primary",
                        hx_disabled_elt="this",
                    ),
                    A(t("msg.download_error_report"), href="#",
                      onclick="document.getElementById('csv-err-dl').submit(); return false",
                      cls="btn btn--secondary btn--sm"),
                    A(t("btn.cancel"), href=safe_url(back_href), cls="btn btn--ghost btn--sm"),
                    cls="csv-fix-actions",
                ),
                hx_post=revalidate_action,
                hx_target="#import-preview",
                hx_swap="outerHTML",
            ),
            # Hidden form for error report download (separate from fix form)
            Form(
                Input(type="hidden", name="csv_ref", value=csv_ref),
                id="csv-err-dl",
                method="post",
                action=safe_url(error_report_action),
                style="display:none",
            ),
            cls="csv-fix-panel",
        ),
        Script(_INLINE_FIX_JS),
        Script(err_nav_js),
        id="import-preview",
        cls="import-panel",
    )


def rows_have_errors(rows: list[dict], cols: list[str], validate: ValidateFn) -> bool:
    """True when any cell fails ``validate`` (the fix-errors panel would show)."""
    return any(_row_errors(row, cols, validate) for row in rows)


def validation_result(
    *,
    rows: list[dict],
    cols: list[str],
    validate: ValidateFn,
    csv_ref: str,
    confirm_action: str,
    error_report_action: str,
    back_href: str,
    revalidate_action: str = "",
    has_mapping: bool = False,
    upsert_label: str | None = None,
    notes: Any = "",
    ready: int | None = None,
    col_labels: dict[str, str] | None = None,
    form_fields: Any = "",
) -> FT:
    """Return the post-upload panel: inline-fix error panel or clean confirm panel.

    If ``revalidate_action`` is provided and there are errors, users can fix
    cells on-screen and submit to that endpoint. Otherwise falls back to
    download-only error report.

    If ``upsert_label`` is provided, a checkbox is shown above the import
    button letting users opt-in to updating existing records. ``notes`` are shown
    on the confirm panel above the preview table; ``ready`` is how many rows the
    import will add, when the server's preview says fewer than every row.
    ``form_fields`` are controls submitted with the import (inside its form).
    """
    error_pairs = [(i, _row_errors(row, cols, validate)) for i, row in enumerate(rows)]
    error_row_indices = [i for i, errs in error_pairs if errs]
    total_errors = sum(len(errs) for _, errs in error_pairs)
    error_cols: set[str] = {col for _, errs in error_pairs for col in errs}


    if error_row_indices:
        return _fix_errors_panel(
            rows=rows,
            cols=cols,
            validate=validate,
            error_row_indices=error_row_indices,
            error_cols=error_cols,
            total_errors=total_errors,
            csv_ref=csv_ref,
            revalidate_action=revalidate_action or error_report_action,
            error_report_action=error_report_action,
            back_href=back_href,
            has_mapping=has_mapping,
            col_labels=col_labels or {},
            notes=_notes_of(csv_ref),
        )

    # Clean - confirm panel with preview table
    return _confirm_panel(
        rows=rows,
        cols=cols,
        hidden={"csv_ref": csv_ref},
        confirm_action=confirm_action,
        back_href=back_href,
        has_mapping=has_mapping,
        upsert_control=_upsert_control(upsert_label) if upsert_label else "",
        notes=Div(_notes_of(csv_ref), notes),
        ready=ready,
        col_labels=col_labels or {},
        form_fields=form_fields,
    )


def _preview_table(rows: list[dict], cols: list[str], col_labels: dict[str, str]) -> FT:
    """First 5 rows, values truncated to 40 chars, with a 'showing n of total' note."""
    n = len(rows)
    preview_rows = rows[:5]
    if not preview_rows:
        return ""
    return Div(
        Table(
            Thead(Tr(*[Th(column_label(c, col_labels)) for c in cols])),
            Tbody(*[Tr(*[Td(str(row.get(c, ""))[:40]) for c in cols]) for row in preview_rows]),
            cls="data-table import-preview-table",
        ),
        P(t("import.showing_rows", n=len(preview_rows), total=n), cls="import-hint") if n > 5 else "",
    )


def _upsert_control(upsert_label: str, *, checked: bool = False, review_action: str = "") -> FT:
    """The 'Update existing records' checkbox and its matching hint.

    With ``review_action`` a change submits the review form, which saves the
    choice and re-runs the review, so the confirmation always matches what will
    be imported.
    """
    review_attrs = {"onchange": "htmx.trigger(this.form,'submit')"} if review_action else {}
    return Div(
        Label(
            Input(type="checkbox", name="upsert", value="1", checked=checked, **review_attrs),
            " ",
            t("import.update_existing_records"),
            cls="flex-row gap-sm",
            style="align-items:center;cursor:pointer;",
        ),
        Span(
            t("import.upsert_hint", label=upsert_label),
            cls="import-hint",
            style="display:block;margin-top:4px;",
        ),
        cls="mt-sm mb-sm",
    )


def _confirm_panel(
    *,
    rows: list[dict],
    cols: list[str],
    hidden: dict[str, str],
    confirm_action: str,
    back_href: str,
    has_mapping: bool,
    upsert_control: Any = "",
    notes: Any = "",
    ready: int | None = None,
    col_labels: dict[str, str],
    form_fields: Any = "",
) -> FT:
    """Rows-ready summary, preview table, and the single import button."""
    review_step = 3 if has_mapping else 2
    n = len(rows) if ready is None else ready
    return Div(
        _step_indicator(review_step, has_mapping=has_mapping),
        Div(
            Div(
                Div(
                    Div(f"{n}", cls="import-card-value"),
                    Div(t("msg.rows_ready"), cls="import-card-label"),
                    cls="import-card import-card--success",
                ),
                cls="import-summary-cards",
            ),
            notes,
            _preview_table(rows, cols, col_labels),
            Form(
                *[Input(type="hidden", name=k, value=v) for k, v in hidden.items()],
                form_fields,
                upsert_control,
                Button(
                    import_icon(),
                    _import_rows_label(n),
                    cls="btn btn--primary",
                    type="submit",
                    hx_post=confirm_action,
                    hx_target="#import-preview",
                    hx_swap="outerHTML",
                    hx_disabled_elt="this",
                    hx_indicator="#import-spinner",
                ),
                Span(
                    Div(cls="spinner"),
                    " ",
                    t("import.importing"),
                    id="import-spinner",
                    cls="htmx-indicator import-spinner-label",
                ),
                A(t("btn.cancel"), href=safe_url(back_href), cls="btn btn--secondary"),
                cls="flex-row gap-sm mt-md",
            ),
            cls="import-panel",
        ),
        id="import-preview",
    )


_REVIEW_ROW_LIMIT = 200
_REVIEW_CLEAN_ROWS = 20


def _review_counters(counts: dict) -> FT:
    cards = [
        ("create", "import.count_create", "import-card--success"),
        ("update", "import.count_update", "import-card--info"),
        ("excluded", "import.count_excluded", "import-card--warning"),
        ("blocked", "import.count_blocked", "import-card--error"),
    ]
    return Div(*[
        Div(Div(str(int(counts.get(key, 0) or 0)), cls="import-card-value"), Div(t(label), cls="import-card-label"),
            cls=f"import-card {cls}", data_count=key)
        for key, label, cls in cards if key in ("create", "blocked") or counts.get(key)
    ], cls="import-summary-cards")


def reviewed_decisions(form, decisions: dict) -> dict:
    """The row decisions a submitted review makes, over the draft's saved ``decisions``."""
    return {
        "exclude": reviewed_exclusions(form, decisions.get("exclude") or []),
        "import_summary": form.getlist("import_summary"),
        "separate_lots": form.getlist("separate_lots"),
        "sell_by": question_answers(form, "unit"),
        "zero_quantity": form.get("zero_quantity") == "1",
    }


# The most words of one column a review asks about, so its form stays inside the field limit of a
# request. More than this is a column mapped to the wrong field; the rows are named instead.
MAX_QUESTIONS = 100


def question_answers(form, field: str) -> dict[str, str]:
    """What the person chose for each word import_question asked about in ``field``."""
    return dict(zip(form.getlist(f"{field}_written"), form.getlist(f"{field}_chosen")))


def import_question(field: str, word: str, said: str, options: list[tuple[str, str]], value: str, **attrs: Any) -> FT:
    """One question of the review: what the rows with ``word`` in ``field`` mean, blank included.
    The form carries it as ``<field>_written`` and ``<field>_chosen``; nothing chosen is "--"."""
    return Div(
        Span(said), Input(type="hidden", name=f"{field}_written", value=word),
        searchable_select(f"{field}_chosen", [("", "--"), *options], value=value, aria_label=said, **attrs),
        cls="import-decision flex-row gap-sm",
    )


def _unit_decision(choice: dict, units: list[str], review_action: str) -> FT:
    """The unit to sell by for every row that states none, or one the company has not set up."""
    said = t("import.unit_unknown_decision", unit=choice["unit"], n=len(choice["rows"])) if choice["unit"] \
        else t("import.unit_missing_decision", n=len(choice["rows"]))
    return import_question("unit", choice["unit"], said, [(u, display_unit(u)) for u in units],
                           choice.get("chosen") or "", hx_post=review_action, hx_trigger="change",
                           hx_target="#import-preview", hx_swap="outerHTML")


def _review_decisions(plan: dict, units: list[str], review_action: str) -> FT | str:
    """The control for each decision the plan is waiting on, set when already made."""
    decisions = plan.get("decisions") or {}
    items = [
        Label(Input(type="checkbox", name="import_summary", value=str(row),
                    checked=row in (decisions.get("import_summary") or []),
                    onchange="htmx.trigger(this.form,'submit')"),
              " ", t("import.summary_decision", row=row), cls="import-decision")
        for row in plan.get("summary_rows") or []
    ] + [
        Label(Input(type="checkbox", name="separate_lots", value=g["sku"],
                    checked=g["sku"] in (decisions.get("separate_lots") or []),
                    onchange="htmx.trigger(this.form,'submit')"),
              " ", t("import.lots_decision", n=len(g["rows"]), sku=g["sku"], qty=f"{float(g['quantity']):g}"),
              cls="import-decision")
        for g in plan.get("duplicate_groups") or [] if not g.get("conflict")
    ] + [_unit_decision(choice, units, review_action) for choice in (plan.get("unit_choices") or [])[:MAX_QUESTIONS]]
    if blank := plan.get("blank_quantity_rows"):
        items.append(Label(
            Input(type="checkbox", name="zero_quantity", value="1", checked=bool(decisions.get("zero_quantity")),
                  onchange="htmx.trigger(this.form,'submit')"),
            " ", t("import.zero_quantity_decision", n=len(blank)), cls="import-decision"))
    return Div(*items, cls="import-decisions") if items else ""


def _review_amount(value: str, currency: str | None) -> str:
    """An amount as the books show it, read by the one money reader; a value that is not a
    money number stays as typed."""
    from celerp.services.money import money_number

    number = money_number(str(value or ""))
    return fmt_money(number, currency) if number is not None else (value or "--")


def plan_review_panel(
    *,
    rows: list[dict],
    cols: list[str],
    col_labels: dict[str, str],
    csv_ref: str,
    revision: int,
    plan: dict,
    review_action: str,
    confirm_action: str,
    error_report_action: str,
    cancel_action: str,
    upload_href: str,
    upsert: bool = False,
    upsert_label: str = "",
    notice: str = "",
    extra: Any = "",
    money_cols: Collection[str] = (),
    currency: str | None = None,
    units: Collection[str] = (),
) -> FT:
    """The review of an import, read entirely from the server's plan of its rows.

    Every blocker the plan reports is shown against its row and cell: a cell
    can be corrected in place, a row excluded, and a total row, a SKU shared
    by several rows, a unit not stated or not among the company's ``units`` or a
    blank quantity settled by the decision offered for it. Any change saves
    the draft at ``revision`` and checks it again; the import button appears
    only when the plan has no blocker, and carries the plan's hash. While rows
    are blocked, one button leaves all of them out and imports the others. An import
    that can update existing records names them in ``upsert_label``, which
    offers the choice; ``extra`` is what else the importer shows above the rows.
    Each of ``money_cols`` reads as an amount in ``currency``, right-aligned.
    """
    errors = list(plan.get("errors") or [])
    excluded = set((plan.get("decisions") or {}).get("exclude") or [])
    by_row: dict[int, list[dict]] = {}
    for e in errors:
        by_row.setdefault(int(e.get("row") or 0), []).append(e)
    shown_cols = list(dict.fromkeys([
        *(c for c in cols if c in col_labels),
        *(str(e.get("field")) for e in errors if e.get("row") and str(e.get("field")) in cols),
    ]))
    blocked = [n for n in sorted(by_row) if n]
    flagged = [*blocked, *sorted(excluded - by_row.keys())][:_REVIEW_ROW_LIMIT]
    other_rows = [n for n in range(1, len(rows) + 1) if n not in by_row and n not in excluded][:_REVIEW_CLEAN_ROWS]
    shown_rows = sorted({*flagged, *other_rows})
    body = []
    for n in shown_rows:
        row = rows[n - 1]
        bad = {str(e.get("field")): str(e.get("message") or "") for e in by_row.get(n, [])}
        cells = [
            Td(str(n), cls="cell-ro cell--number"),
            Td(Input(type="checkbox", name="exclude", value=str(n), checked=n in excluded,
                     aria_label=t("import.col_exclude"), onchange="htmx.trigger(this.form,'submit')")),
        ]
        for col in shown_cols:
            value = str(row.get(col, "") or "")
            if col in bad and n not in excluded:
                cells.append(Td(Input(type="text", value=value, data_col=col, data_row=str(n - 1),
                                      title=bad[col], aria_label=f"{col_labels.get(col, col)} {n}",
                                      cls="cell-edit input--error")))
            elif col in money_cols:
                cells.append(Td(_review_amount(value, currency), cls="cell-ro cell--number"))
            else:
                cells.append(Td(value or "--", cls="cell-ro"))
        problem = "; ".join(e["message"] for e in by_row.get(n, [])) if n not in excluded else ""
        cells.append(Td(problem or empty_mark(), cls="import-problem"))
        body.append(Tr(*cells, cls="data-row" + (" import-row--excluded" if n in excluded else "")))
    file_errors = by_row.get(0, [])
    counts = plan.get("counts") or {}
    ready = int(counts.get("create", 0) or 0) + int(counts.get("update", 0) or 0)
    without_problems = len(rows) - len(excluded.union(blocked))
    locations = list(plan.get("locations_to_create") or [])
    return Div(
        Style(_INLINE_FIX_CSS),
        _step_indicator(3, has_mapping=True),
        Div(
            P(notice, cls="flash flash--warning") if notice else "",
            _review_counters(counts),
            extra,
            read_notes(plan.get("notes") or []),
            *[P(e.get("message", ""), cls="flash flash--error") for e in file_errors],
            P(t("import.review_fix_here"), cls="import-hint") if errors else "",
            P(t("import.locations_to_create", names=", ".join(locations)), cls="import-hint") if locations else "",
            P(A(t("import.open_units_settings"), href="/settings/inventory?tab=units&from_import=1",
                target="_blank", rel="noopener"), cls="import-hint")
            if any(e.get("code") == "sell_by_invalid" for e in errors) else "",
            Form(
                Input(type="hidden", name="csv_ref", value=csv_ref),
                Input(type="hidden", name="revision", value=str(revision)),
                Input(type="hidden", name="fixes_json", value=""),
                Input(type="hidden", name="shown_rows", value=",".join(map(str, shown_rows))),
                Input(type="hidden", name="preview_hash", value=str(plan.get("preview_hash") or ""))
                if not errors else "",
                _upsert_control(upsert_label, checked=upsert, review_action=review_action) if upsert_label else "",
                _review_decisions(plan, list(units), review_action),
                Div(Table(
                    Thead(Tr(Th(t("import.col_row"), cls="cell--number"), Th(t("import.col_exclude")),
                             *[Th(column_label(c, col_labels), cls="cell--number" if c in money_cols else None)
                               for c in shown_cols],
                             Th(t("import.col_problem")))),
                    Tbody(*body),
                    cls="csv-fix-table data-table import-preview-table",
                ), cls="table-scroll-wrap"),
                P(t("import.showing_rows", n=len(body), total=len(rows)), cls="import-hint")
                if len(body) < len(rows) else "",
                Div(
                    Button(t("import.btn_recheck"), type="submit", cls="btn btn--secondary", hx_disabled_elt="this")
                    if errors else "",
                    Button(import_icon(), _import_rows_label(ready), type="button", cls="btn btn--primary",
                           hx_post=confirm_action, hx_target="#import-preview", hx_swap="outerHTML",
                           hx_disabled_elt="this", hx_indicator="#import-spinner")
                    if not errors else "",
                    # One field for all the rows: a form takes at most 1,000 fields.
                    Button(t("import.leave_out_and_import", ok=without_problems, bad=len(blocked)), type="button",
                           name="exclude_blocked", value=",".join(map(str, blocked)), cls="btn btn--primary",
                           hx_post=confirm_action, hx_target="#import-preview", hx_swap="outerHTML",
                           hx_disabled_elt="this", hx_indicator="#import-spinner")
                    if blocked and without_problems and not file_errors else "",
                    Span(Div(cls="spinner"), " ", t("import.importing"), id="import-spinner",
                         cls="htmx-indicator import-spinner-label"),
                    A(t("msg.download_error_report"), href="#", cls="btn btn--ghost btn--sm",
                      onclick="document.getElementById('import-err-dl').submit(); return false")
                    if errors else "",
                    A(t("import.upload_corrected_file"), href=safe_url(upload_href), cls="btn btn--ghost btn--sm"),
                    Button(t("btn.cancel"), type="button", hx_post=cancel_action, cls="btn btn--ghost btn--sm"),
                    cls="csv-fix-actions flex-row gap-sm mt-md",
                ),
                hx_post=review_action,
                hx_target="#import-preview",
                hx_swap="outerHTML",
            ),
            Form(Input(type="hidden", name="csv_ref", value=csv_ref), id="import-err-dl",
                 method="post", action=safe_url(error_report_action), style="display:none"),
            cls="import-panel",
        ),
        Script(_INLINE_FIX_JS),
        id="import-preview",
    )


def plan_error_report_response(rows: list[dict], cols: list[str], errors: list[dict],
                               filename: str = "import_errors.csv") -> StreamingResponse:
    """Download the rows the server's plan blocks, each with its problems in an ``_errors`` column."""
    by_row: dict[int, list[str]] = {}
    for e in errors:
        if e.get("row"):
            by_row.setdefault(int(e["row"]), []).append(f"{e.get('field')}: {e.get('message')}")
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=[*cols, "_errors"], extrasaction="ignore")
    writer.writeheader()
    for n in sorted(by_row):
        writer.writerow({**rows[n - 1], "_errors": "; ".join(by_row[n])})
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def error_report_response(
    rows: list[dict],
    cols: list[str],
    validate: ValidateFn,
    filename: str = "import_errors.csv",
) -> StreamingResponse:
    """StreamingResponse that downloads the error report CSV."""
    content = error_report_csv(rows, cols, validate)
    return StreamingResponse(
        iter([content]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def import_abort_panel(
    *,
    message: str,
    import_more_href: str,
    back_href: str,
    has_mapping: bool = False,
) -> FT:
    """Step-aware error panel for hard aborts (e.g. missing sell_by, location conflicts).

    Keeps the journey map visible and gives the user a way forward.
    ``back_href`` links to the entity list so the user can return without importing more.
    """
    review_step = 3 if has_mapping else 2
    return Div(
        _step_indicator(review_step, has_mapping=has_mapping),
        P(message, cls="flash flash--error"),
        Div(
            A(import_icon(), t("msg.import_more"), href=safe_url(import_more_href), cls="btn btn--secondary"),
            A(t("btn.cancel"), href=safe_url(back_href), cls="btn btn--ghost"),
            cls="flex-row gap-sm mt-md",
        ),
        id="import-preview",
    )


async def import_numbered(token: str, resource: str, records: list[dict], number_field: str, prefix: str,
                          *, upsert: bool) -> dict:
    """Send ``records`` to the ``resource`` batch import, each under the id of the one existing
    record with exactly its number, or a new id when there is none, so a re-imported row updates
    the record it matched. A row whose number several records already share is reported as an
    error and not sent. A record's ``fund_choices`` ({"document": choice, "lines": {line number:
    choice}}) go with the batch under the id it is sent with.

    A record that carries ``own_key`` is told apart by its contact too: it matches only a
    record of its ``contact_name``. Where another contact's record has the number it is sent
    under ``own_key``, the import key that names the contact, and a new one is named in the
    result's ``beside``."""
    sendable: list[dict] = []
    errors: list[str] = []
    beside: list[str] = []
    fund_choices: dict = {"records": {}, "lines": {}}
    for i, rec in enumerate(records):
        report("checking", i, len(records))
        if stopping():
            break
        chosen = rec.pop("fund_choices", None) or {}
        own_key = rec.pop("own_key", None)
        number = rec["data"][number_field]
        ids = await api.numbered_ids(token, resource, number, rec["data"].get("doc_type"))
        if ids and own_key:
            contact = rec["data"]["contact_name"]
            own = await api.numbered_ids(token, resource, number, rec["data"].get("doc_type"), contact=contact)
            if own != ids:
                rec["idempotency_key"] = own_key
            if not own:
                beside.append(t("docs_import.number_of_another_contact", number=number, contact=contact))
            ids = own
        if len(ids) > 1:
            errors.append(t("msg.import_number_shared", number=number, count=len(ids)))
            continue
        rec["entity_id"] = ids[0] if ids else f"{prefix}:{uuid.uuid4()}"
        if chosen.get("document"):
            fund_choices["records"][rec["entity_id"]] = chosen["document"]
        fund_choices["lines"].update({f"{rec['entity_id']}:{n}": v for n, v in (chosen.get("lines") or {}).items()})
        sendable.append(rec)
    result = (await api.batch_import(token, f"/{resource}/import/batch", sendable, upsert=upsert,
                                     fund_choices=fund_choices if any(fund_choices.values()) else None)
              if sendable or stopping() else {"created": 0, "skipped": 0})
    return {**result, "errors": errors + list(result.get("errors") or []), "beside": beside}


def import_notes(title_key: str, notes: list[str], cls: str = "flash--info") -> FT | str:
    """What the review or the result says about the records of a file, under one heading that
    counts them. A note on several records is shown once."""
    notes = list(dict.fromkeys(notes))
    return Div(Details(Summary(t(title_key, n=len(notes))), *(P(n) for n in notes), open=True),
               cls=f"flash {cls} mt-sm") if notes else ""


def import_result_panel(
    *,
    created: int,
    skipped: int,
    errors: list[str | dict],
    entity_label: str,
    back_href: str,
    import_more_href: str,
    error_details: list[str] | None = None,
    has_mapping: bool = False,
    extra: Any = "",
    updated: int = 0,
    left_out: Collection[int] = (),
    uncertain: str = "",
    read: Any = "",
) -> FT:
    """Shared import result panel with summary cards.

    ``read`` is what the file was read differently from how it is written, rows left out
    included (discard_import_csv).

    ``left_out`` are the file's row numbers the review left out of the import: counted
    on a card and named, so they are corrected and imported later.

    ``uncertain`` is the one of ``errors`` that says the outcome of some records is unknown
    (api.import_uncertain): it is shown above the counts, and a count of 0 is left out, since
    it is not known to be 0.

    ``extra`` is an optional FT element inserted after the summary cards
    (e.g. schema-merge info for inventory).
    ``updated`` shows a blue "Updated" card when > 0 (upsert mode).
    """
    errors = [e for e in errors if not uncertain or e != uncertain]
    cards = []
    if created or not uncertain:
        cards.append(Div(
            Div(str(created), cls="import-card-value"),
            Div(t("msg.created"), cls="import-card-label"),
            cls="import-card import-card--success",
        ))
    if updated > 0:
        cards.append(Div(
            Div(str(updated), cls="import-card-value"),
            Div(t("msg.updated"), cls="import-card-label"),
            cls="import-card import-card--info",
        ))
    if skipped or not uncertain:
        cards.append(Div(
            Div(str(skipped), cls="import-card-value"),
            Div(t("msg.skipped"), cls="import-card-label"),
            cls="import-card import-card--warning",
        ))
    if left_out:
        cards.append(Div(
            Div(str(len(left_out)), cls="import-card-value"),
            Div(t("import.count_excluded"), cls="import-card-label"),
            cls="import-card import-card--warning", data_count="excluded",
        ))
    if errors:
        cards.append(Div(
            Div(str(len(errors)), cls="import-card-value"),
            Div(t("msg.errors"), cls="import-card-label"),
            cls="import-card import-card--error",
        ))

    details = error_details or errors
    error_block: Any = ""
    if details:
        error_block = Details(
            Summary(t("import.error_details", n=len(details))),
            *(P(refusal_text(e)) for e in details),
            cls="mt-sm",
        )

    label_title = entity_label.title()
    return Div(
        _step_indicator(1, has_mapping=has_mapping, all_done=True),
        P(uncertain, cls="flash flash--warning") if uncertain else "",
        Div(*cards, cls="import-summary-cards"),
        P(t("import.left_out_one" if len(left_out) == 1 else "import.left_out_many",
            n=len(left_out), rows=", ".join(map(str, sorted(left_out)))),
          cls="flash flash--warning") if left_out else "",
        read,
        extra,
        error_block,
        Div(
            A(t("import.view_entity", label=label_title), href=safe_url(back_href), cls="btn btn--primary"),
            A(import_icon(), t("msg.import_more"), href=safe_url(import_more_href), cls="btn btn--secondary"),
            cls="flex-row gap-sm mt-md",
        ),
        id="import-preview",
    )
