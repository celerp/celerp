# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An ended session sends the browser to sign in, from every route behind the tax settings cells, the
tax CSV import, the document editor's own requests, the Payments page's cells and the Stripe connector
card's buttons: never a cell error, an import failure, a refused save or a save reported as done.

The API answers an ended session with 401. Each of these routes lets it reach the app's handler
(ui.app._401_redirect), which clears the session cookies and answers a page navigation with a 302 to
/login and an htmx or editor request with HX-Redirect. The editor's requests go through celerpFetch
(ui/components/shell.py), which follows that redirect as htmx does, so its callers never read the
reply as a saved or refused edit.
"""
from __future__ import annotations

import re
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from test_helpers import with_versions
from test_ui import _authed, _mock_get_company, _mock_get_modules, ui_client  # noqa: F401  (fixtures)
from ui.api_client import APIError

_ENDED = APIError(401, "Token expired")
_HX = {"HX-Request": "true", "HX-Current-URL": "http://ui/docs/doc%3AINV-1"}
[_TAX] = with_versions([{"name": "VAT 7%", "rate": 7.0, "tax_type": "both", "is_default": True, "description": ""}])
_DOC = {"id": "doc:INV-1", "doc_type": "invoice", "status": "draft", "currency": "USD", "version": 3,
        "line_items": [], "total": 0}
_BANK = "7f3c2f0e-5b1a-4c58-9d55-0a4c1f6f2b11"
_OPENING_PRESS = {"bank_id": _BANK, "amount": "12.50", "key": "k1"}
_OPENING = {"date": "2026-03-01", "balances": [{"bank_id": _BANK, "bank_name": "Stripe", "amount": "12.50"}]}


def _ended_after(n: int, value):
    """A mock answering ``value`` for its first ``n`` calls, then an ended session."""
    calls = iter([value] * n)

    async def _call(*_a, **_k):
        try:
            return next(calls)
        except StopIteration:
            raise _ENDED from None
    return AsyncMock(side_effect=_call)


def _ended():
    return AsyncMock(side_effect=_ENDED)


def _allowed():
    return AsyncMock(return_value=None)


_SALES_ALLOW = "ui.routes.settings_sales._check_permission"


# (method, url, request kwargs, the API calls the route makes as {name: mock}; a dotted name is patched where
# it stands, e.g. a page's permission check)
_CASES = {
    "tax-cell-edit": ("GET", "/settings/taxes/0/rate/edit", {}, {"get_taxes": _ended}),
    "tax-cell-display": ("GET", "/settings/taxes/0/rate/display", {}, {"get_taxes": _ended}),
    "purchase-tax-cell-edit": ("GET", "/settings/purchasing-taxes/0/rate/edit", {},
                               {"get_purchasing_taxes": _ended}),
    "tax-cell-patch-read": ("PATCH", "/settings/taxes/0/rate", {"data": {"value": "8"}}, {"get_taxes": _ended}),
    "tax-cell-patch-write": ("PATCH", "/settings/taxes/0/rate", {"data": {"value": "8"}},
                             {"get_taxes": lambda: AsyncMock(return_value=[dict(_TAX)]), "patch_taxes": _ended}),
    "tax-cell-patch-reread": ("PATCH", "/settings/taxes/0/rate", {"data": {"value": "8"}},
                              {"get_taxes": lambda: _ended_after(1, [dict(_TAX)]),
                               "patch_taxes": lambda: AsyncMock(return_value=None)}),
    "tax-csv-preview": ("POST", "/settings/import/taxes/preview",
                        {"files": {"csv_file": ("taxes.csv", b"name,rate\nVAT 7%,7\n", "text/csv")}},
                        {"get_company": _ended}),
    "tax-csv-confirm": ("POST", "/settings/import/taxes/confirm", {"data": {"csv_ref": "r"}},
                        {"batch_import": _ended}),
    "doc-lines-save": ("POST", "/docs/doc:INV-1/lines", {"json": {"line_items": [], "expected_version": 3}},
                       {"patch_doc": _ended}),
    "doc-lines-reread": ("POST", "/docs/doc:INV-1/lines", {"json": {"line_items": [], "expected_version": 3}},
                         {"patch_doc": lambda: AsyncMock(return_value={"version": 4}), "get_doc": _ended}),
    "list-lines-save": ("POST", "/lists/list:Q-1/lines",
                        {"json": {"line_items": [], "offset": 0, "original_count": 0, "expected_version": 3}},
                        {"patch_list_line_page": _ended}),
    "doc-reprice": ("POST", "/docs/doc:INV-1/reprice", {"json": {"price_list": "Retail", "expected_version": 3}},
                    {"reprice_doc": _ended}),
    "doc-items-csv": ("POST", "/docs/doc:INV-1/items/csv",
                      {"files": {"file": ("lines.csv", b"sku,quantity\nA1,1\n", "text/csv")}}, {"get_doc": _ended}),
    "doc-scan": ("POST", "/docs/doc:INV-1/scan", {"data": {"barcode": "A1"}}, {"scan_codes": _ended}),
    "list-set-scanned": ("POST", "/lists/list:Q-1/set-scanned", {"data": {"scanned": "1", "line_id": "ln-1"}},
                         {"set_scanned": _ended}),
    "doc-page": ("GET", "/docs/doc:INV-1", {}, {"get_doc": _ended}),
    "list-page": ("GET", "/lists/list:Q-1", {}, {"get_list_page": _ended}),
    "tax-upgrade-dismiss": ("POST", "/settings/taxes/upgrade-notice/dismiss", {},
                            {"dismiss_tax_upgrade_notice": _ended}),
    "tax-upgrade-undo": ("POST", "/settings/taxes/upgrade-notice/undo", {}, {"dismiss_tax_upgrade_notice": _ended}),
    "localization-preview": ("POST", "/settings/sales/localization/preview", {}, {"localization_preview": _ended}),
    "withholding-corrections-post": ("POST", "/settings/taxes/withholding-corrections/post",
                                     {"data": {"selected": "doc:BILL-1", "date": "2026-01-05"}},
                                     {"withholding_correct": _ended}),
    "numbering-confirm-read": ("POST", "/settings/numbering/invoice/confirm", {"data": {"next": "5"}},
                               {_SALES_ALLOW: _allowed, "get_doc_sequences": _ended}),
    "numbering-confirm-write": ("POST", "/settings/numbering/invoice/confirm", {"data": {"next": "5"}},
                                {_SALES_ALLOW: _allowed, "get_doc_sequences": lambda: AsyncMock(return_value=[]),
                                 "patch_doc_sequence": _ended}),
    "location-country-edit": ("GET", "/settings/locations/loc-1/country/edit", {}, {"get_locations": _ended}),
    "location-subdivision-edit": ("GET", "/settings/locations/loc-1/subdivision/edit", {},
                                  {"get_locations": lambda: AsyncMock(return_value={"items": []}),
                                   "get_company": _ended}),
    "compliance-cell-edit": ("GET", "/settings/tax-compliance/obligation/module/edit", {},
                             {"compliance_obligation": _ended}),
    "compliance-cell-save": ("PATCH", "/settings/tax-compliance/obligation/module", {"data": {"value": "m"}},
                             {"compliance_obligation": _ended}),
    "pack-field-display": ("GET", "/docs/doc:INV-1/pack-fields/k/display", {}, {"get_doc": _ended}),
    "pack-field-edit": ("GET", "/docs/doc:INV-1/pack-fields/k/edit", {}, {"get_doc": _ended}),
    "pack-field-patch-read": ("PATCH", "/docs/doc:INV-1/pack-fields/k", {"data": {"value": "v"}}, {"get_doc": _ended}),
    "doc-shipping-tax": ("PATCH", "/docs/doc:INV-1/field/shipping_taxes", {"data": {"value": "tc-1"}},
                         {"patch_doc": _ended}),
    "doc-tax-versions": ("POST", "/docs/doc:INV-1/tax-versions", {}, {"get_doc": _ended}),
    "contact-address-delete": ("DELETE", "/contacts/c-1/addresses/a-1", {},
                               {"get_contact": lambda: AsyncMock(return_value={"addresses": []}),
                                "remove_contact_address": _ended}),
    "list-field-edit": ("GET", "/lists/list:Q-1/field/notes/edit", {},
                        {"get_company": lambda: AsyncMock(return_value={"settings": {}}), "get_list": _ended}),
    "purchasing-terms-read": ("GET", "/settings/purchasing?tab=terms-conditions", {},
                              {"get_company": lambda: AsyncMock(return_value={"current_role": "owner", "settings": {}}),
                               "get_purchasing_taxes": lambda: AsyncMock(return_value=[]),
                               "get_terms_conditions": _ended}),
    "sales-taxes-read": ("GET", "/settings/sales", {},
                         {"get_company": lambda: AsyncMock(return_value={"current_role": "owner", "settings": {}}),
                          "get_taxes": _ended}),
    "payment-paid-on-save": ("PATCH", "/settings/payments/unmatched/ch_1/paid-on", {"data": {"value": "2026-03-01"}},
                             {"set_unmatched_paid_date": _ended}),
    "payment-invoice-edit": ("GET", "/settings/payments/unmatched/ch_1/invoice/edit", {},
                             {"get_unmatched_invoices": _ended}),
    "payment-invoice-save": ("PATCH", "/settings/payments/unmatched/ch_1/invoice", {"data": {"value": "doc:INV-1"}},
                             {"record_unmatched_payment": _ended}),
    "payment-invoice-display": ("GET", "/settings/payments/unmatched/ch_1/invoice/display", {},
                                {"get_unmatched_payments": _ended}),
    "refund-invoice-edit": ("GET", "/settings/payments/unmatched-refunds/re_1/1/invoice/edit", {},
                            {"get_unmatched_refund_invoices": _ended}),
    "refund-invoice-save": ("PATCH", "/settings/payments/unmatched-refunds/re_1/1/invoice",
                            {"data": {"value": "doc:INV-1"}}, {"apply_unmatched_refund": _ended}),
    "refund-undo": ("POST", "/settings/payments/unmatched-refunds/re_1/1/undo", {},
                    {"unapply_unmatched_refund": _ended}),
    "payment-books-edit": ("GET", "/settings/payments/books/stripe_deposit_account/edit", {}, {"get_company": _ended}),
    "payment-books-display": ("GET", "/settings/payments/books/stripe_deposit_account/display", {},
                              {"get_company": _ended}),
    "payment-books-save-read": ("PATCH", "/settings/payments/books/stripe_deposit_account", {"data": {"value": "1111"}},
                                {"get_bank_accounts": _ended}),
    "payment-books-save-write": ("PATCH", "/settings/payments/books/stripe_deposit_account", {"data": {"value": "1111"}},
                                 {"get_bank_accounts": lambda: AsyncMock(return_value={"items": []}),
                                  "patch_company": _ended}),
    "stripe-connect": ("POST", "/settings/connectors/stripe/connect", {}, {"connect_stripe": _ended}),
    "stripe-opening-read": ("POST", "/settings/connectors/stripe/opening-balance", {"data": _OPENING_PRESS},
                            {"stripe_opening_balance": _ended}),
    "stripe-opening-set": ("POST", "/settings/connectors/stripe/opening-balance", {"data": _OPENING_PRESS},
                           {"stripe_opening_balance": lambda: AsyncMock(return_value=dict(_OPENING)),
                            "set_bank_opening": _ended}),
    "stripe-opening-undo": ("POST", "/settings/connectors/stripe/opening-balance/undo", {"data": _OPENING_PRESS},
                            {"stripe_opening_balance": lambda: AsyncMock(return_value=dict(_OPENING)),
                             "set_bank_opening": _ended}),
    "stripe-move-reconciled": ("POST", "/settings/connectors/stripe/attention/txn_1/reconciled",
                               {"data": {"signature": "s"}}, {"set_stripe_balance_move_reconciled": _ended}),
    "stripe-payment-reconciled": ("POST", "/settings/connectors/stripe/attention/pi_1/reconciled",
                                  {"data": {"signature": "s"}}, {"set_stripe_payment_reconciled": _ended}),
}


async def _send(ui_client, case: str, headers: dict):
    method, url, kwargs, mocks = _CASES[case]
    with ExitStack() as stack:
        for name, make in mocks.items():
            stack.enter_context(patch(name if "." in name else f"ui.api_client.{name}", new=make()))
        if case == "tax-csv-confirm":
            stack.enter_context(patch("ui.routes.settings_import.resolve_import_csv",
                                      new=AsyncMock(return_value="name,rate\nVAT 7%,8\n")))
        ui_client.cookies.update(_authed())
        return await ui_client.request(method, url, headers=headers, **kwargs)


def _cleared(r) -> bool:
    cookies = r.headers.get_list("set-cookie")
    return any(re.match(r'celerp_token="?"?;', c) for c in cookies)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_CASES))
async def test_an_htmx_or_editor_request_with_an_ended_session_goes_to_sign_in(ui_client, case):
    r = await _send(ui_client, case, _HX)
    assert r.status_code == 200, r.text
    assert r.headers.get("HX-Redirect", "").startswith("/login?reason=expired"), r.headers
    assert _cleared(r)
    assert '"ok"' not in r.text and "cell-error" not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_CASES))
async def test_a_page_request_with_an_ended_session_goes_to_sign_in(ui_client, case):
    r = await _send(ui_client, case, {})
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith("/login?reason=expired")
    assert _cleared(r)


@pytest.mark.asyncio
async def test_the_editor_returns_to_its_document_after_signing_in(ui_client):
    r = await _send(ui_client, "doc-lines-save", _HX)
    assert r.headers["HX-Redirect"] == "/login?reason=expired&next=%2Fdocs%2Fdoc%253AINV-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("url", "kwargs"), [
    ("/settings/taxes/0/rate/edit", {}),
    ("/docs/doc:INV-1/lines", {"json": {"line_items": []}}),
])
async def test_a_request_with_no_session_goes_to_sign_in(ui_client, url, kwargs):
    method = "POST" if kwargs else "GET"
    r = await ui_client.request(method, url, headers=_HX, **kwargs)
    assert r.headers.get("HX-Redirect", "").startswith("/login?reason=expired")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 422])
async def test_a_refused_line_save_keeps_the_refusals_own_status(ui_client, status):
    with patch("ui.api_client.patch_doc", new=AsyncMock(side_effect=APIError(status, "Refused"))):
        ui_client.cookies.update(_authed())
        r = await ui_client.post("/docs/doc:INV-1/lines", json={"line_items": [], "expected_version": 3}, headers=_HX)
    assert r.status_code == status and r.json() == {"error": "Refused"}


@pytest.mark.asyncio
async def test_a_tax_cell_refusal_stays_in_the_cell(ui_client):
    with patch("ui.api_client.get_taxes", new=AsyncMock(side_effect=APIError(503, "Unavailable"))):
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings/taxes/0/rate/edit", headers=_HX)
    assert r.status_code == 200 and "cell-error" in r.text and "Unavailable" in r.text


def test_every_editor_request_follows_the_sign_in_redirect():
    """Class guard: the document editor calls its own routes only through celerpFetch, so a reply
    to an ended session is followed to sign in rather than read as a saved or refused edit."""
    import inspect

    import ui.routes.documents as documents

    source = inspect.getsource(documents)
    bare = [m.group(0) for m in re.finditer(r"(?<![\w.])fetch\(", source)]
    assert bare == [], f"{len(bare)} editor request(s) bypass celerpFetch"


# The tax, localization and statutory surfaces and the document, settings and contact routes that
# reach them: every API refusal they catch lets an ended session through to sign in.
_SIGN_IN_GUARDED = {
    "default_modules/celerp-docs/celerp_docs/routes_share.py": {"import_einvoice"},
    "ui/components/pack_fields.py": {"pack_field_patch"},
    "ui/routes/contacts.py": {
        "company_details", "contact_address_create", "contact_address_delete", "contact_address_make_primary",
        "contact_address_update", "contact_field_edit", "contact_field_patch", "crm_import_contacts_confirm",
        "tax_id_patch", "tax_id_remove"},
    "ui/routes/dashboard.py": {"dashboard"},
    "ui/routes/docs_import.py": {"docs_import_shared_file"},
    "ui/routes/documents.py": {
        "_apply_note", "_line_action_proxy", "_proxy_reprice", "add_items_to_doc", "add_items_to_list",
        "bulk_accounting_sync_route", "bulk_delete_drafts_route", "bulk_payment_route", "bulk_shipment_route",
        "create_doc_from_items", "create_list_from_items", "create_share_link_route", "delete_payment_route",
        "doc_action", "doc_detail", "doc_edit_note", "doc_field_patch", "doc_items_import_csv", "doc_li_field_patch",
        "doc_receive_return", "invoice_lines_preview_route", "invoice_lines_route", "list_action",
        "list_audit_set_count", "list_create_audit", "list_detail", "list_edit_note", "list_field_edit",
        "list_field_patch", "list_set_scanned", "memo_tax_rate_preview",
        "receive_po_route", "record_doc_payment", "refund_credit_route", "refund_payment_route",
        "return_goods_route", "save_doc_lines", "save_list_lines", "void_payment_route"},
    "ui/routes/modules_page.py": {"modules_page"},
    "ui/routes/settings.py": {
        "add_version", "backup_import", "backup_import_continue", "cloud_activate", "cloud_send_otp",
        "company_field_edit", "company_field_patch", "company_reset_ui", "create_row", "invite_user_submit",
        "location_field_patch", "price_list_field_edit", "price_list_field_patch", "settings_category_create",
        "tax_field_patch", "tc_field_patch", "version_field_patch"},
    "ui/routes/settings_inventory.py": {"settings_inventory_page"},
    "ui/routes/settings_purchasing.py": {"settings_purchasing_page"},
    "ui/routes/settings_sales.py": {
        "_corrections_bulk", "_localization_call", "line_identifier_patch", "numbering_confirm",
        "numbering_field_patch", "settings_sales_page"},
    "ui/routes/tax_compliance.py": {
        "_cell_save", "_upload", "compliance_outcome_record", "compliance_record_add",
        "tax_compliance_branch_add", "tax_compliance_obligation_add"},
    "ui/routes/tax_returns.py": {"tax_return_amend", "tax_return_file", "tax_return_lines"},
}


def _signed_out_helpers(root):
    """{(module, function)} whose body raises an ended session again: raise_if_signed_out itself and every
    function that calls one of these, resolved through each module's own imports (never by name alone)."""
    import ast
    from pathlib import Path

    def modname(p):
        rel = p.relative_to(root)
        parts = rel.with_suffix("").parts
        return ".".join(parts[2:] if parts[0] == "default_modules" else parts)

    from shipped_sources import MODULE_ROOT, UI_ROOT, shipped_sources

    files = [p for rel, p in shipped_sources((UI_ROOT, MODULE_ROOT)) if rel.startswith(UI_ROOT) or "/celerp_" in rel]
    mods = {}
    for p in files:
        tree = ast.parse(Path(p).read_text())
        names, aliases = {}, {}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
                for a in n.names:
                    names[a.asname or a.name] = (n.module, a.name)
                    aliases[a.asname or a.name] = f"{n.module}.{a.name}"
            elif isinstance(n, ast.Import):
                for a in n.names:
                    aliases[a.asname or a.name] = a.name
        defs = {f.name: f for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
        mods[modname(p)] = (defs, names, aliases, p)

    def target(mod, call):
        _, names, aliases, _ = mods[mod]
        f = call.func
        if isinstance(f, ast.Name):
            return names.get(f.id, (mod, f.id))
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in aliases:
            return aliases[f.value.id], f.attr
        return None

    sealed = {("ui.api_client", "raise_if_signed_out")}
    while True:
        new = {(m, name) for m, (defs, _, _, _) in mods.items() for name, fn in defs.items()
               if (m, name) not in sealed
               and any(isinstance(c, ast.Call) and target(m, c) in sealed for c in ast.walk(fn))}
        if not new:
            return sealed, mods, target
        sealed |= new


def test_every_api_refusal_caught_on_a_tax_surface_lets_an_ended_session_through():
    """Class guard: each listed route catches an API refusal only to show it, never to swallow an ended
    session. Every `except APIError` in it raises again or calls a helper that sends a 401 on to sign in.
    A try that awaits nothing reads a typed figure (api.typed_amount), which never reaches the API."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sealed, mods, target = _signed_out_helpers(root)
    by_path = {str(p.relative_to(root)): m for m, (_, _, _, p) in mods.items()}
    swallowing, handlers = [], 0
    for path, funcs in _SIGN_IN_GUARDED.items():
        m = by_path[path]
        defs = mods[m][0]
        assert funcs <= set(defs), f"{path}: no longer defines {sorted(funcs - set(defs))}"
        for name in sorted(funcs):
            tries = [n for n in ast.walk(defs[name]) if isinstance(n, ast.Try)
                     and any(isinstance(a, ast.Await) for part in n.body for a in ast.walk(part))]
            for h in (h for n in tries for h in n.handlers):
                if not (h.type is not None and "APIError" in ast.unparse(h.type)):
                    continue
                handlers += 1
                reraises = any(isinstance(r, ast.Raise) and (r.exc is None or (isinstance(r.exc, ast.Name) and r.exc.id == h.name))
                               for r in ast.walk(h))
                if not (reraises or any(isinstance(c, ast.Call) and target(m, c) in sealed for c in ast.walk(h))):
                    swallowing.append(f"{path}:{h.lineno} {name}")
    assert handlers >= 40, handlers
    assert swallowing == [], swallowing
