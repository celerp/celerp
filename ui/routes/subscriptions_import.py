# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Subscriptions CSV import."""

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
    validate_cell,
)
from ui.i18n import t, get_lang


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
    required={"name", "frequency", "start_date"},
    type_map={"shipping": finite_float, "discount": finite_float, "tax": finite_float},
)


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
                              spec=_SUB_IMPORT_SPEC, nav_active="subscriptions",
                              upsert_key="subscriptions_import.upsert_label")

    @app.post("/subscriptions/import/errors")
    async def subs_import_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows = list(csv.DictReader(io.StringIO(await resolve_import_csv(token, form))))
        cols = list(rows[0].keys()) if rows else _SUB_IMPORT_SPEC.cols
        return error_report_response(rows, cols, lambda c, v: validate_cell(_SUB_IMPORT_SPEC, c, v), "subscriptions_errors.csv")

    @app.post("/subscriptions/import/confirm")
    async def subs_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        created = skipped = 0
        errors: list[str] = []

        for r in rows:
            name = str(r.get("name", "")).strip()
            # Map user-facing direction to internal subscription doc_type
            _DOC_TYPE_MAP = {
                "sales": "subscription_invoice",
                "purchasing": "subscription_po",
                "subscription_invoice": "subscription_invoice",
                "subscription_po": "subscription_po",
            }
            raw_doc_type = str(r.get("doc_type", "")).strip().lower()
            doc_type = _DOC_TYPE_MAP.get(raw_doc_type, "subscription_invoice")
            frequency = str(r.get("frequency", "")).strip() or "monthly"
            start_date = str(r.get("start_date", "")).strip()
            if not name or not start_date:
                skipped += 1
                continue

            try:
                payload = {
                    "name": name,
                    "doc_type": doc_type,
                    "frequency": frequency,
                    "custom_interval_days": None,
                    "start_date": start_date,
                    "end_date": str(r.get("end_date", "")).strip() or None,
                    "contact_id": str(r.get("contact_id", "")).strip() or None,
                    "payment_terms": str(r.get("payment_terms", "")).strip() or None,
                    "shipping": cell_number(r, "shipping") or 0.0,
                    "discount": cell_number(r, "discount") or 0.0,
                    "tax": cell_number(r, "tax") or 0.0,
                    "line_items": [],
                    "idempotency_key": f"csv:sub:{name}:{start_date}".lower(),
                }
                await api.create_doc(token, payload)
                created += 1
            except APIError as e:
                api.raise_if_signed_out(e)
                if len(errors) < 10:
                    errors.append(f"{name}: {api.error_message(e)}")

        await discard_import_csv(token, form, {"errors": errors})
        return import_result_panel(
            created=created,
            skipped=skipped,
            updated=0,
            errors=errors,
            entity_label=t("nav.subscriptions"),
            back_href="/subscriptions",
            import_more_href="/subscriptions/import",
            has_mapping=True,
        )
