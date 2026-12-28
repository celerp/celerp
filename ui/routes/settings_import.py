# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import csv
import io

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from celerp.tax_regimes import TAX_TYPES
import ui.api_client as api
from ui.api_client import APIError
from ui.config import PAYMENT_TERMS_URL, get_token as _token
from ui.i18n import t
from ui.routes.settings import _check_permission
from ui.routes.csv_import import (
    finite_float,
    CsvImportSpec,
    serve_import_template,
    discard_import_csv,
    resolve_import_csv,
    error_report_response,
    import_result_errors,
    import_result_panel,
    import_upload_page,
    serve_mapped_import_steps,
    validate_cell,
)


_LOCATION_SPEC = CsvImportSpec(
    cols=["name", "type"],
    required={"name", "type"},
    type_map={},
)

_TAX_SPEC = CsvImportSpec(
    cols=["name", "rate", "tax_type", "is_default", "description"],
    required={"name", "rate"},
    type_map={"rate": finite_float},
)

_TERMS_SPEC = CsvImportSpec(
    cols=["name", "days", "description"],
    required={"name", "days"},
    type_map={"days": int},
)


def _loc_validate(col: str, value: str, row: dict | None = None) -> bool:
    return validate_cell(_LOCATION_SPEC, col, value)


def _tax_validate(col: str, value: str, row: dict | None = None) -> bool:
    if col == "tax_type" and value.strip():
        return value.strip() in TAX_TYPES
    if col == "is_default" and value.strip():
        return value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}
    return validate_cell(_TAX_SPEC, col, value)


def _terms_validate(col: str, value: str, row: dict | None = None) -> bool:
    return validate_cell(_TERMS_SPEC, col, value)


def _settings_records(kind: str, rows: list[dict]) -> list[dict]:
    """Wrap each CSV row in the record envelope the settings batch-import API takes."""
    return [{
        "entity_id": "company",
        "event_type": f"{kind}.import",
        "source": "csv_import",
        "idempotency_key": f"csv:{kind}:{i}:{r['name'].lower()}",
        "data": r,
    } for i, r in enumerate(rows)]


# The upload, mapping and review pages of each settings import (serve_mapped_import_steps).
_PAGES = {
    name: {"home": home, "base": f"/settings/import/{name}", "title_key": f"settings_import.{title}", "spec": spec,
           "nav_active": "settings"}
    for name, home, title, spec in (
        ("locations", "/settings/inventory?tab=locations", "hdr_locations", _LOCATION_SPEC),
        ("taxes", "/settings/sales?tab=taxes", "hdr_taxes", _TAX_SPEC),
        ("payment-terms", PAYMENT_TERMS_URL, "hdr_payment_terms", _TERMS_SPEC),
    )
}


def setup_routes(app):
    serve_import_template(app, "/companies", "/settings")
    serve_mapped_import_steps(app, **_PAGES["locations"], validate=_loc_validate)
    serve_mapped_import_steps(app, **_PAGES["taxes"], validate=_tax_validate)
    serve_mapped_import_steps(app, **_PAGES["payment-terms"], validate=_terms_validate)

    # ── Locations ───────────────────────────────────────────────

    @app.get("/settings/import/locations")
    async def import_locations_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "import_export_data")):
            return r
        return await import_upload_page(request, **_PAGES["locations"],
                                        hint=t("settings_import.hint_locations"))

    @app.get("/settings/import/locations/template")
    async def import_locations_template(request: Request):
        header = ",".join(_LOCATION_SPEC.cols) + "\n"
        return PlainTextResponse(header + "Main Store,store\n", media_type="text/csv")

    @app.post("/settings/import/locations/errors")
    async def import_locations_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        return error_report_response(rows, _LOCATION_SPEC.cols, _loc_validate, "locations_errors.csv")

    @app.post("/settings/import/locations/confirm")
    async def import_locations_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        token = _token(request)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return RedirectResponse("/settings/import/locations", status_code=302)
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        records = [{"name": (r.get("name") or "").strip(), "type": (r.get("type") or "").strip()} for r in rows]
        try:
            result = await api.batch_import(token, "/companies/me/locations/import/batch", records)
        except APIError as e:
            if e.status == 401:
                raise
            return import_result_panel(
                created=0, skipped=0, errors=[e.detail],
                entity_label=t("settings.tab_locations"),
                back_href="/settings/inventory?tab=locations",
                import_more_href="/settings/import/locations",
                has_mapping=True,
            )
        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        errors = import_result_errors(result)
        await discard_import_csv(token, form, result)
        return import_result_panel(
            created=created, skipped=skipped, errors=errors,
            entity_label=t("settings.tab_locations"),
            back_href="/settings/inventory?tab=locations",
            import_more_href="/settings/import/locations",
            has_mapping=True,
        )

    # ── Taxes ───────────────────────────────────────────────────

    @app.get("/settings/import/taxes")
    async def import_taxes_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "import_export_data")):
            return r
        return await import_upload_page(request, **_PAGES["taxes"],
                                        hint=t("settings_import.hint_taxes"))

    @app.get("/settings/import/taxes/template")
    async def import_taxes_template(request: Request):
        header = ",".join(_TAX_SPEC.cols) + "\n"
        return PlainTextResponse(header + "VAT 7%,7,both,true,Thailand standard VAT\n", media_type="text/csv")

    @app.post("/settings/import/taxes/errors")
    async def import_taxes_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows = list(csv.DictReader(io.StringIO(await resolve_import_csv(token, form))))
        return error_report_response(rows, _TAX_SPEC.cols, _tax_validate, "taxes_errors.csv")

    @app.post("/settings/import/taxes/confirm")
    async def import_taxes_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        token = _token(request)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return RedirectResponse("/settings/import/taxes", status_code=302)
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        records = [{
            "name": (r.get("name") or "").strip(),
            "rate": (r.get("rate") or "").strip(),
            "tax_type": (r.get("tax_type") or "both").strip() or "both",
            "is_default": (r.get("is_default") or "").strip(),
            "description": (r.get("description") or "").strip(),
        } for r in rows]
        try:
            result = await api.batch_import(token, "/companies/me/taxes/import/batch",
                                          _settings_records("taxes", records))
        except APIError as e:
            if e.status == 401:
                raise
            return import_result_panel(
                created=0, skipped=0, errors=[e.detail],
                entity_label=t("settings.tab_taxes"),
                back_href="/settings/sales?tab=taxes",
                import_more_href="/settings/import/taxes",
                has_mapping=True,
            )
        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        errors = import_result_errors(result)
        await discard_import_csv(token, form, result)
        return import_result_panel(
            created=created, skipped=skipped, errors=errors,
            entity_label=t("settings.tab_taxes"),
            back_href="/settings/sales?tab=taxes",
            import_more_href="/settings/import/taxes",
            has_mapping=True,
        )

    # ── Payment Terms ─────────────────────────────────────────────

    @app.get("/settings/import/payment-terms")
    async def import_terms_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "import_export_data")):
            return r
        return await import_upload_page(request, **_PAGES["payment-terms"],
                                        hint=t("settings_import.hint_terms"))

    @app.get("/settings/import/payment-terms/template")
    async def import_terms_template(request: Request):
        header = ",".join(_TERMS_SPEC.cols) + "\n"
        return PlainTextResponse(header + "Net 30,30,Due within 30 days\n", media_type="text/csv")

    @app.post("/settings/import/payment-terms/errors")
    async def import_terms_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows = list(csv.DictReader(io.StringIO(await resolve_import_csv(token, form))))
        return error_report_response(rows, _TERMS_SPEC.cols, _terms_validate, "payment_terms_errors.csv")

    @app.post("/settings/import/payment-terms/confirm")
    async def import_terms_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        token = _token(request)
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return RedirectResponse("/settings/import/payment-terms", status_code=302)
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        records = [{
            "name": (r.get("name") or "").strip(),
            "days": (r.get("days") or "").strip(),
            "description": (r.get("description") or "").strip(),
        } for r in rows]
        try:
            result = await api.batch_import(token, "/companies/me/payment-terms/import/batch",
                                          _settings_records("payment_terms", records))
        except APIError as e:
            if e.status == 401:
                raise
            return import_result_panel(
                created=0, skipped=0, errors=[e.detail],
                entity_label=t("settings.tab_terms"),
                back_href=PAYMENT_TERMS_URL,
                import_more_href="/settings/import/payment-terms",
                has_mapping=True,
            )
        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        errors = import_result_errors(result)
        await discard_import_csv(token, form, result)
        return import_result_panel(
            created=created, skipped=skipped, errors=errors,
            entity_label=t("settings.tab_terms"),
            back_href=PAYMENT_TERMS_URL,
            import_more_href="/settings/import/payment-terms",
            has_mapping=True,
        )
