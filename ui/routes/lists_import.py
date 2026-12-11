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
from ui.components.shell import base_shell, page_header, page_title
from ui.config import get_token as _token
from ui.routes.csv_import import (
    finite_float,
    cell_number,
    CsvImportSpec,
    discard_import_csv,
    resolve_import_csv,
    _rows_to_csv,
    stash_import_csv,
    apply_column_mapping,
    apply_fixes_to_rows,
    column_mapping_form,
    error_report_response,
    import_back_link,
    import_result_panel,
    import_numbered,
    stage_tabular_upload,
    upload_form,
    validate_cell,
    validate_column_mapping,
    validation_result,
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
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await base_shell(
            page_header(
                t("lists_import.import_lists"),
                actions=[
                    import_back_link("/lists"),
                    A(t("btn.download_template"), href="/lists/import/template", cls="btn btn--secondary"),
                ],
            ),
            upload_form(
                cols=_LIST_IMPORT_SPEC.cols,
                template_href="/lists/import/template",
                preview_action="/lists/import/preview",
                has_mapping=True,
            ),
            title=page_title("lists_import.import_lists"),
            nav_active="lists",
            request=request,
        )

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

    @app.post("/lists/import/preview")
    async def lists_import_preview(request: Request):
        """Step 1: Upload CSV -> show column mapping form."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows, csv_ref, err = await stage_tabular_upload(token, form)
        if err:
            return await base_shell(
                page_header(t("lists_import.import_lists")),
                upload_form(
                    cols=_LIST_IMPORT_SPEC.cols,
                    template_href="/lists/import/template",
                    preview_action="/lists/import/preview",
                    has_mapping=True,
                    error=err,
                ),
                title=page_title("lists_import.import_lists"),
                nav_active="lists",
                request=request,
            )
        cols = list(rows[0].keys()) if rows else []
        return await base_shell(
            page_header(t("lists_import.import_lists")),
            column_mapping_form(
                csv_cols=cols,
                target_cols=_LIST_IMPORT_SPEC.cols,
                csv_ref=csv_ref,
                sample_rows=rows,
                confirm_action="/lists/import/mapped",
                back_href="/lists/import",
                required_targets=_LIST_IMPORT_SPEC.required,
            ),
            title=page_title("lists_import.import_lists"),
            nav_active="lists",
            request=request,
        )

    @app.post("/lists/import/mapped")
    async def lists_import_mapped(request: Request):
        """Step 2: Apply column mapping -> validate -> show preview."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_text = await resolve_import_csv(token, form)
        if not csv_text:
            return await base_shell(
                page_header(t("lists_import.import_lists")),
                upload_form(
                    cols=_LIST_IMPORT_SPEC.cols,
                    template_href="/lists/import/template",
                    preview_action="/lists/import/preview",
                    has_mapping=True,
                    error=t("import.csv_expired"),
                ),
                title=page_title("lists_import.import_lists"),
                nav_active="lists",
                request=request,
            )

        original_cols = list(csv.DictReader(io.StringIO(csv_text)).fieldnames or [])
        mapping_errors = validate_column_mapping(form, original_cols, core_fields=set(_LIST_IMPORT_SPEC.cols), required_targets=_LIST_IMPORT_SPEC.required)
        if mapping_errors:
            csv_ref = await stash_import_csv(token, csv_text)
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            return await base_shell(
                page_header(t("lists_import.import_lists")),
                column_mapping_form(
                    csv_cols=original_cols,
                    target_cols=_LIST_IMPORT_SPEC.cols,
                    csv_ref=csv_ref,
                    sample_rows=rows,
                    confirm_action="/lists/import/mapped",
                    back_href="/lists/import",
                    required_targets=_LIST_IMPORT_SPEC.required,
                    errors=mapping_errors,
                    form_values=dict(form),
                ),
                title=page_title("lists_import.import_lists"),
                nav_active="lists",
                request=request,
            )

        remapped_csv, remapped_cols = apply_column_mapping(form, csv_text)
        csv_ref = await stash_import_csv(token, remapped_csv)
        rows = list(csv.DictReader(io.StringIO(remapped_csv)))
        cols = remapped_cols or (list(rows[0].keys()) if rows else _LIST_IMPORT_SPEC.cols)

        return await base_shell(
            page_header(t("lists_import.import_lists")),
            validation_result(
                csv_ref=csv_ref,
                rows=rows,
                cols=cols,
                validate=lambda c, v, r: validate_cell(_LIST_IMPORT_SPEC, c, v),
                confirm_action="/lists/import/confirm",
                error_report_action="/lists/import/errors",
                back_href="/lists/import",
                revalidate_action="/lists/import/revalidate",
                has_mapping=True,
                upsert_label=t("lists_import.upsert_label"),
            ),
            title=page_title("lists_import.import_lists"),
            nav_active="lists",
            request=request,
        )

    @app.post("/lists/import/revalidate")
    async def lists_import_revalidate(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return upload_form(
                cols=_LIST_IMPORT_SPEC.cols,
                template_href="/lists/import/template",
                preview_action="/lists/import/preview",
                has_mapping=True,
                error=t("import.csv_expired"),
            )
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        cols = list(rows[0].keys()) if rows else _LIST_IMPORT_SPEC.cols
        rows = apply_fixes_to_rows(form, rows, cols)
        csv_ref = await stash_import_csv(token, _rows_to_csv(rows, cols))
        return validation_result(
            csv_ref=csv_ref,
            rows=rows, cols=cols,
            validate=lambda c, v, r: validate_cell(_LIST_IMPORT_SPEC, c, v),
            confirm_action="/lists/import/confirm",
            error_report_action="/lists/import/errors",
            back_href="/lists/import",
            revalidate_action="/lists/import/revalidate",
            has_mapping=True,
            upsert_label=t("lists_import.upsert_label"),
        )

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
