# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Lists CSV import."""

from __future__ import annotations

import csv
import io

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.table import display_enum
from ui.config import get_token as _token
from ui.routes.import_progress import background_import
from ui.routes.csv_import import (
    finite_float,
    cell_number,
    CsvImportSpec,
    discard_import_csv,
    import_upload_form,
    resolve_import_csv,
    import_upload_page,
    serve_mapped_import_steps,
    import_result_panel,
    import_notes,
    import_numbered,
)
from ui.i18n import t, get_lang
from celerp.services.list_behavior import LIST_STATUSES


_LIST_IMPORT_SPEC = CsvImportSpec(
    cols=["ref_id", "status", "total", "total_weight", "notes"],
    required={"ref_id"},
    type_map={"total": finite_float, "total_weight": finite_float},
)


def _list_records(rows: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """The lists in the spreadsheet as the import sends them, why each one left out is, and the
    notes on those brought in as a draft because Celerp has no such list status."""
    records: list[dict] = []
    refused: list[str] = []
    notes: list[str] = []
    for r in rows:
        ref_id = str(r.get("ref_id", "")).strip()
        if not ref_id:
            continue
        status = (str(r.get("status", "")).strip() or "draft").lower()
        try:
            data = {
                "ref_id": ref_id,
                "status": status if status in LIST_STATUSES else "draft",
                "total": cell_number(r, "total") or 0.0,
                "total_weight": cell_number(r, "total_weight") or 0.0,
                "notes": str(r.get("notes", "")).strip() or None,
            }
        except APIError as e:  # a figure the books cannot keep as typed: the list is refused
            refused.append(t("import.record_refused", entity_id=ref_id, refusal=api.error_message(e)))
            continue
        if status not in LIST_STATUSES:
            notes.append(t("docs_import.status_as_draft", number=ref_id, status=display_enum(status)))
        records.append({
            "event_type": "list.created",
            "data": data,
            "source": "csv_import",
            "idempotency_key": f"csv:list:{ref_id}".lower(),
        })
    return records, refused, notes


async def _review_fields(token: str, rows: list[dict], form=None) -> FT | str:
    """What the review says about the lists before they are imported."""
    _, refused, notes = _list_records(rows)
    parts = [part for part in (import_notes("docs_import.left_out", refused, cls="flash--warning"),
                               import_notes("lists_import.to_check", notes)) if part]
    return Div(*parts) if parts else ""


def setup_routes(app):

    @app.get("/lists/import")
    async def lists_import_page(request: Request):
        if not _token(request):
            return RedirectResponse("/login", status_code=302)
        return await import_upload_page(request, "lists_import.import_lists", "/lists", _LIST_IMPORT_SPEC, "lists")

    @app.get("/lists/import/template")
    async def lists_import_template(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=_LIST_IMPORT_SPEC.cols)
        w.writeheader()
        w.writerow({"ref_id": "L-0001", "status": "draft", "total": "0", "total_weight": "0", "notes": ""})
        from starlette.responses import Response
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=lists_template.csv"},
        )

    serve_mapped_import_steps(app, home="/lists", title_key="lists_import.import_lists", spec=_LIST_IMPORT_SPEC,
                              errors_file="lists_errors.csv", nav_active="lists", upsert_key="lists_import.upsert_label",
                              review_fields=_review_fields, upload_permission="edit_documents")

    @app.post("/lists/import/confirm")
    @background_import(home="/lists", base="/lists/import", title_key="lists_import.import_lists", nav_active="lists")
    async def lists_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        upsert = form.get("upsert") == "1"
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return import_upload_form("/lists/import", _LIST_IMPORT_SPEC, error=t("import.csv_expired"))
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        records, refused, notes = _list_records(rows)

        try:
            result = await import_numbered(token, "lists", records, "ref_id", "list", upsert=upsert)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            result = {"created": 0, "skipped": 0, "errors": [e.detail]}

        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        updated = int(result.get("updated", 0) or 0)
        errors = [*refused, *(result.get("errors", []) or [])]

        read = await discard_import_csv(token, form, {**result, "errors": errors})
        return import_result_panel(
            read=read,
            created=created,
            skipped=skipped,
            updated=updated,
            errors=errors,
            uncertain=result.get("uncertain", ""),
            entity_label=t("lists_import.entity_lists"),
            back_href="/lists",
            import_more_href="/lists/import",
            has_mapping=True,
            extra=import_notes("lists_import.to_check", notes) if created + updated > 0 else "",
        )
