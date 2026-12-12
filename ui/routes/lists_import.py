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
from ui.config import get_token as _token
from ui.routes.csv_import import (
    finite_float,
    cell_number,
    CsvImportSpec,
    discard_import_csv,
    resolve_import_csv,
    error_report_response,
    import_upload_page,
    serve_mapped_import_steps,
    import_result_panel,
    import_numbered,
    validate_cell,
)
from ui.i18n import t, get_lang
from celerp.services.list_behavior import LIST_STATUSES


_LIST_IMPORT_SPEC = CsvImportSpec(
    cols=["ref_id", "status", "total", "total_weight", "notes"],
    required={"ref_id"},
    type_map={"total": finite_float, "total_weight": finite_float},
)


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
                              nav_active="lists", upsert_key="lists_import.upsert_label")

    @app.post("/lists/import/errors")
    async def lists_import_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows = list(csv.DictReader(io.StringIO(await resolve_import_csv(token, form))))
        cols = list(rows[0].keys()) if rows else _LIST_IMPORT_SPEC.cols
        return error_report_response(rows, cols, lambda c, v: validate_cell(_LIST_IMPORT_SPEC, c, v), "lists_errors.csv")

    @app.post("/lists/import/confirm")
    async def lists_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        upsert = form.get("upsert") == "1"
        csv_data = await resolve_import_csv(token, form)
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        records: list[dict] = []
        refused: list[str] = []
        for r in rows:
            ref_id = str(r.get("ref_id", "")).strip()
            if not ref_id:
                continue
            status = (str(r.get("status", "")).strip() or "draft").lower()
            if status not in LIST_STATUSES:
                refused.append(t("lists_import.status_not_importable", ref=ref_id, status=status,
                                 allowed=", ".join(sorted(LIST_STATUSES))))
                continue

            try:
                data = {
                    "ref_id": ref_id,
                    "status": status,
                    "total": cell_number(r, "total") or 0.0,
                    "total_weight": cell_number(r, "total_weight") or 0.0,
                    "notes": str(r.get("notes", "")).strip() or None,
                }
            except APIError as e:  # a figure the books cannot keep as typed: the list is refused
                refused.append(t("import.record_refused", entity_id=ref_id, refusal=api.error_message(e)))
                continue
            records.append({
                "event_type": "list.created",
                "data": data,
                "source": "csv_import",
                "idempotency_key": f"csv:list:{ref_id}".lower(),
            })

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

        await discard_import_csv(token, form, {**result, "errors": errors})
        return import_result_panel(
            created=created,
            skipped=skipped,
            updated=updated,
            errors=errors,
            entity_label=t("lists_import.entity_lists"),
            back_href="/lists",
            import_more_href="/lists/import",
            has_mapping=True,
        )
