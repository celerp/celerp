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
from ui.routes.import_progress import background_import
from ui.routes.csv_import import (
    finite_float,
    CsvImportSpec,
    serve_import_template,
    discard_import_csv,
    resolve_import_csv,
    import_result_errors,
    import_result_panel,
    import_upload_form,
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


def _strip(r: dict, *cols: str) -> dict:
    return {c: (r.get(c) or "").strip() for c in cols}


def _tax_record(r: dict) -> dict:
    return {**_strip(r, "name", "rate", "is_default", "description"),
            "tax_type": (r.get("tax_type") or "both").strip() or "both"}


# kind -> (batch API path, rows -> records, list label key, settings tab it lives on)
_SETTINGS_IMPORTS = {
    "locations": ("/companies/me/locations/import/batch",
                  lambda rows: [_strip(r, "name", "type") for r in rows],
                  "settings.tab_locations", "/settings/inventory?tab=locations"),
    "taxes": ("/companies/me/taxes/import/batch",
              lambda rows: _settings_records("taxes", [_tax_record(r) for r in rows]),
              "settings.tab_taxes", "/settings/sales?tab=taxes"),
    "payment-terms": ("/companies/me/payment-terms/import/batch",
                      lambda rows: _settings_records(
                          "payment_terms", [_strip(r, "name", "days", "description") for r in rows]),
                      "settings.tab_terms", PAYMENT_TERMS_URL),
}


async def _confirm_settings_import(request, kind: str):
    """Import the rows the review kept of a staged settings list (``_SETTINGS_IMPORTS[kind]``)."""
    api_path, records_of, entity_label_key, back_href = _SETTINGS_IMPORTS[kind]
    home = f"/settings/import/{kind}"
    token = _token(request)
    if not token:
        return RedirectResponse("/login", status_code=302)
    form = await request.form()
    csv_data = await resolve_import_csv(token, form)
    if not csv_data:
        return import_upload_form(home, _PAGES[kind]["spec"], error=t("import.csv_expired"))
    rows = list(csv.DictReader(io.StringIO(csv_data)))
    panel = {"back_href": back_href, "import_more_href": home, "has_mapping": True}
    try:
        result = await api.batch_import(token, api_path, records_of(rows))
    except APIError as e:
        if e.status == 401:
            raise
        return import_result_panel(entity_label=t(entity_label_key), created=0, skipped=0, errors=[e.detail], **panel)
    read = await discard_import_csv(token, form, result)
    return import_result_panel(read=read, entity_label=t(entity_label_key), created=int(result.get("created", 0) or 0),
                               skipped=int(result.get("skipped", 0) or 0), errors=import_result_errors(result),
                               uncertain=result.get("uncertain", ""), **panel)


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


# What the progress page of a running import needs of its entry above.
_RUN_PAGE = ("home", "base", "title_key", "nav_active")


def setup_routes(app):
    serve_import_template(app, "/companies", "/settings")
    serve_mapped_import_steps(app, **_PAGES["locations"], validate=_loc_validate,
                              errors_file="locations_errors.csv")
    serve_mapped_import_steps(app, **_PAGES["taxes"], validate=_tax_validate,
                              errors_file="taxes_errors.csv")
    serve_mapped_import_steps(app, **_PAGES["payment-terms"], validate=_terms_validate,
                              errors_file="payment_terms_errors.csv")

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

    @app.post("/settings/import/locations/confirm")
    @background_import(**{k: _PAGES["locations"][k] for k in _RUN_PAGE})
    async def import_locations_confirm(request: Request):
        return await _confirm_settings_import(request, "locations")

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

    @app.post("/settings/import/taxes/confirm")
    @background_import(**{k: _PAGES["taxes"][k] for k in _RUN_PAGE})
    async def import_taxes_confirm(request: Request):
        return await _confirm_settings_import(request, "taxes")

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

    @app.post("/settings/import/payment-terms/confirm")
    @background_import(**{k: _PAGES["payment-terms"][k] for k in _RUN_PAGE})
    async def import_terms_confirm(request: Request):
        return await _confirm_settings_import(request, "payment-terms")
