# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import csv
import io
from typing import Any

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.shell import base_shell, page_header, page_title
from ui.config import get_token as _token
from ui.i18n import t
from ui.routes.import_progress import background_import
from ui.routes.csv_import import (
    CsvImportSpec,
    serve_import_template,
    discard_import_csv,
    resolve_import_csv,
    _rows_to_csv,
    stash_import_csv,
    apply_column_mapping,
    apply_fixes_to_rows,
    column_mapping_form,
    serve_import_errors,
    import_result_errors,
    import_result_panel,
    rows_have_errors,
    stage_tabular_upload,
    running_import_note,
    upload_form,
    validate_cell,
    validate_column_mapping,
    validation_result,
)


# The accounting API owns this list (celerp_accounting.chart_rules.ACCOUNT_TYPES) and
# validates against it; the two run in separate processes, so a test asserts they
# still match.
ACCOUNT_TYPES = ("asset", "liability", "equity", "revenue", "cogs", "expense", "other")

_CHART_SPEC = CsvImportSpec(
    cols=["code", "name", "account_type", "parent_code", "is_active"],
    required={"code", "name", "account_type"},
    type_map={},
)


def _chart_validate(col: str, value: str, row: dict | None = None) -> bool:
    if col == "account_type" and value.strip():
        return value.strip() in ACCOUNT_TYPES
    if col == "is_active" and value.strip():
        return value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}
    return validate_cell(_CHART_SPEC, col, value)


def _chart_upload_form(error: str | None = None) -> FT:
    return upload_form(
        cols=_CHART_SPEC.cols,
        template_href="/accounting/import/chart/template",
        preview_action="/accounting/import/chart/preview",
        has_mapping=True,
        hint=t("accounting_import.chart_hint"),
        error=error,
    )


async def _chart_expired_page(request: Request) -> FT:
    """The upload page again, for a file that is no longer there."""
    return await base_shell(
        page_header(t("accounting_import.header_chart")),
        _chart_upload_form(error=t("import.csv_expired")),
        title=page_title("accounting_import.title_chart"),
        nav_active="accounting",
        request=request,
    )


def _chart_records(rows: list[dict]) -> list[dict]:
    return [
        {
            "code": (r.get("code") or "").strip(),
            "name": (r.get("name") or "").strip(),
            "account_type": (r.get("account_type") or "").strip(),
            "parent_code": (r.get("parent_code") or "").strip() or None,
            "is_active": (r.get("is_active") or "").strip(),
        }
        for r in rows
    ]


def _kept_codes_note(kept: list[str]) -> FT | str:
    return Div(
        P(t("accounting_import.chart_hint")),
        P(f"{t('msg.skipped')}: {', '.join(kept)}"),
        cls="mt-sm",
    ) if kept else ""


def _chart_api_error_panel(e: APIError) -> FT:
    return import_result_panel(
        created=0,
        skipped=0,
        errors=[e.detail],
        entity_label=t("accounting_import.entity_accounts"),
        back_href="/settings/accounting?tab=chart",
        import_more_href="/accounting/import/chart",
        has_mapping=True,
    )


async def _chart_review(token: str, csv_ref: str, rows: list[dict], cols: list[str]) -> FT:
    """Cell fixes first; once every cell is valid, the import's own preview of
    which rows it would refuse and which codes it would keep."""
    notes: Any = ""
    ready: int | None = None
    if not rows_have_errors(rows, cols, _chart_validate):
        try:
            preview = await api.batch_import(token, "/accounting/accounts/import/preview", _chart_records(rows))
        except APIError as e:
            return _chart_api_error_panel(e)
        errors = import_result_errors(preview)
        ready = int(preview.get("created", 0) or 0)
        notes = Div(
            Div(
                P(f"{len(errors)} {t('import.rows_need_changes')}"),
                Details(Summary(t("import.error_details", n=len(errors))), *(P(e) for e in errors), open=True),
                cls="flash flash--warning",
            ) if errors else "",
            _kept_codes_note([str(c) for c in preview.get("skipped_codes") or []]),
        )
    return validation_result(
        csv_ref=csv_ref,
        rows=rows,
        cols=cols,
        validate=_chart_validate,
        confirm_action="/accounting/import/chart/confirm",
        error_report_action="/accounting/import/chart/errors",
        back_href="/accounting/import/chart",
        revalidate_action="/accounting/import/chart/revalidate",
        has_mapping=True,
        notes=notes,
        ready=ready,
    )


def asset_register_target() -> dict | None:
    """The module that imports an opening asset register, when one is loaded."""
    from celerp.modules.slots import get as get_slot

    return next((e for e in get_slot("import_target") if e.get("kind") == "fixed_asset_register"), None)


def setup_routes(app):
    serve_import_template(app, "/accounting", "/accounting")

    @app.get("/import/asset-register")
    async def import_asset_register_page(request: Request):
        """Where an asset register is imported: the module's own import page, or how to turn it on."""
        from celerp.modules.registry import uses_module
        from ui.config import get_role
        from ui.routes.modules_page import turn_on_action

        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        target = asset_register_target()
        if target is None:
            return RedirectResponse("/settings/accounting?tab=chart", status_code=302)
        try:
            settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            raise
        if uses_module(settings, target["_module"]):
            return RedirectResponse(target["href"], status_code=303)
        action = turn_on_action(get_role(request), settings, target["_module"],
                                t("accounting_import.turn_on_fixed_assets"),
                                t("accounting_import.ask_admin_fixed_assets"), target["href"], primary=True)
        return await base_shell(
            page_header(t("accounting_import.header_asset_register")),
            Div(action, cls="settings-card"),
            title=page_title("accounting_import.header_asset_register"),
            nav_active="accounting",
            request=request,
        )

    @app.get("/accounting/import/chart")
    async def import_chart_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await base_shell(
            page_header(t("accounting_import.header_chart")),
            await running_import_note(request, "/accounting/import/chart"),
            _chart_upload_form(),
            title=page_title("accounting_import.title_chart"),
            nav_active="accounting",
            request=request,
        )

    @app.get("/accounting/import/chart/template")
    async def import_chart_template(request: Request):
        _ = _token(request)
        header = ",".join(_CHART_SPEC.cols) + "\n"
        example = "1000,Assets,asset,,true\n"
        return PlainTextResponse(header + example, media_type="text/csv")

    @app.post("/accounting/import/chart/preview")
    async def import_chart_preview(request: Request):
        """Step 1: Upload CSV -> show column mapping form."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows, csv_ref, err = await stage_tabular_upload(token, form)
        if err:
            return await base_shell(
                page_header(t("accounting_import.header_chart")),
                _chart_upload_form(error=err),
                title=page_title("accounting_import.title_chart"),
                nav_active="accounting",
                request=request,
            )
        cols = list(rows[0].keys()) if rows else []
        return await base_shell(
            page_header(t("accounting_import.header_chart")),
            column_mapping_form(
                csv_cols=cols,
                target_cols=_CHART_SPEC.cols,
                csv_ref=csv_ref,
                sample_rows=rows,
                confirm_action="/accounting/import/chart/mapped",
                back_href="/accounting/import/chart",
                required_targets=_CHART_SPEC.required,
            ),
            title=page_title("accounting_import.title_chart"),
            nav_active="accounting",
            request=request,
        )

    @app.post("/accounting/import/chart/mapped")
    async def import_chart_mapped(request: Request):
        """Step 2: Apply column mapping -> validate -> show preview."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_text = await resolve_import_csv(token, form)
        if not csv_text:
            return await _chart_expired_page(request)

        original_cols = list(csv.DictReader(io.StringIO(csv_text)).fieldnames or [])
        mapping_errors = validate_column_mapping(form, original_cols, core_fields=set(_CHART_SPEC.cols), required_targets=_CHART_SPEC.required)
        if mapping_errors:
            csv_ref = await stash_import_csv(token, csv_text, form=form)
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            return await base_shell(
                page_header(t("accounting_import.header_chart")),
                column_mapping_form(
                    csv_cols=original_cols,
                    target_cols=_CHART_SPEC.cols,
                    csv_ref=csv_ref,
                    sample_rows=rows,
                    confirm_action="/accounting/import/chart/mapped",
                    back_href="/accounting/import/chart",
                    required_targets=_CHART_SPEC.required,
                    errors=mapping_errors,
                    form_values=dict(form),
                ),
                title=page_title("accounting_import.title_chart"),
                nav_active="accounting",
                request=request,
            )

        remapped_csv, remapped_cols = apply_column_mapping(form, csv_text)
        csv_ref = await stash_import_csv(token, remapped_csv, form=form)
        rows = list(csv.DictReader(io.StringIO(remapped_csv)))
        cols = remapped_cols or (list(rows[0].keys()) if rows else _CHART_SPEC.cols)

        return await base_shell(
            page_header(t("accounting_import.header_chart")),
            await _chart_review(token, csv_ref, rows, cols),
            title=page_title("accounting_import.title_chart"),
            nav_active="accounting",
            request=request,
        )

    @app.post("/accounting/import/chart/revalidate")
    async def import_chart_revalidate(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return _chart_upload_form(error=t("import.csv_expired"))
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        cols = list(rows[0].keys()) if rows else _CHART_SPEC.cols
        rows = apply_fixes_to_rows(form, rows, cols)
        csv_ref = await stash_import_csv(token, _rows_to_csv(rows, cols), form=form)
        return await _chart_review(token, csv_ref, rows, cols)

    serve_import_errors(app, "/accounting/import/chart", _CHART_SPEC.cols, _chart_validate,
                        "chart_errors.csv", _chart_expired_page)

    @app.post("/accounting/import/chart/confirm")
    @background_import(home="/accounting", base="/accounting/import/chart", title_key="accounting_import.header_chart",
                       nav_active="accounting")
    async def import_chart_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return _chart_upload_form(error=t("import.csv_expired"))

        rows = list(csv.DictReader(io.StringIO(csv_data)))
        try:
            result = await api.batch_import(token, "/accounting/accounts/import/batch", _chart_records(rows))
        except APIError as e:
            return _chart_api_error_panel(e)

        read = await discard_import_csv(token, form, result)
        return import_result_panel(
            read=read,
            created=int(result.get("created", 0) or 0),
            skipped=int(result.get("skipped", 0) or 0),
            errors=import_result_errors(result),
            uncertain=result.get("uncertain", ""),
            extra=_kept_codes_note([str(c) for c in result.get("skipped_codes") or []]),
            entity_label=t("accounting_import.entity_accounts"),
            back_href="/settings/accounting?tab=chart",
            import_more_href="/accounting/import/chart",
            has_mapping=True,
        )
