# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A create door says why it could not create, and an ended session at any door opens the
sign-in page with the session cookies cleared. A read a door depends on never turns into an
invented empty value: a failed location read is not "no locations", a failed duplicate check
does not make a second placeholder, a failed settings read is not "no permission"."""
from __future__ import annotations

import html
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from test_helpers import authed_cookies, patch_item_reads
from ui.api_client import APIError, error_message
from ui.components.shell import no_access_text
from ui.i18n import t

pytestmark = pytest.mark.asyncio

_COMPANY = {"id": "co:door", "name": "Door Co", "currency": "USD", "settings": {}}
_LOCATIONS = {"items": [{"id": "loc:1", "name": "Main store"}], "total": 1}


@pytest.fixture(autouse=True)
def _reads():
    with patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)), \
         patch("ui.api_client.get_modules", new=AsyncMock(return_value=[])):
        yield


async def _ui(method: str, path: str, role: str = "owner", **kw):
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui", follow_redirects=False) as ui:
        ui.cookies.update(authed_cookies(role))
        return await getattr(ui, method)(path, **kw)


def _signed_out(r) -> bool:
    """The app's 401 answer: the sign-in page, with the session cookie deleted."""
    target = r.headers.get("HX-Redirect") or r.headers.get("location") or ""
    cleared = any(c.startswith("celerp_token=") and ("Max-Age=0" in c or "expires=" in c.lower())
                  for c in r.headers.get_list("set-cookie"))
    return target.startswith("/login") and cleared


# ── New audit (J3) ─────────────────────────────────────────────────────────


async def test_audit_create_answers_hx_redirect():
    with patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        page = await _ui("get", "/lists/new-audit")
    assert page.status_code == 200
    assert 'hx-post="/lists/new-audit"' in page.text
    with patch("ui.api_client.create_audit", new=AsyncMock(return_value={"id": "list:A1"})):
        r = await _ui("post", "/lists/new-audit", data={"location_id": "loc:1"}, headers={"HX-Request": "true"})
    assert r.status_code == 204, r.text
    assert r.headers["HX-Redirect"] == "/lists/list:A1"


async def test_audit_create_refusal_is_shown():
    refusal = "You need the Edit documents permission to do this."
    with patch("ui.api_client.create_audit", new=AsyncMock(side_effect=APIError(403, refusal))):
        r = await _ui("post", "/lists/new-audit", data={"location_id": "loc:1"}, headers={"HX-Request": "true"})
    assert r.status_code == 403
    assert r.text == refusal


async def test_audit_create_without_location_is_told():
    create = AsyncMock(return_value={"id": "list:A1"})
    with patch("ui.api_client.create_audit", new=create):
        r = await _ui("post", "/lists/new-audit", data={"location_id": ""}, headers={"HX-Request": "true"})
    assert r.status_code == 400
    assert r.text == t("flash.no_location_selected")
    create.assert_not_called()


async def test_audit_page_sends_ended_session_to_sign_in():
    with patch("ui.api_client.get_locations", new=AsyncMock(side_effect=APIError(401, "Session expired"))):
        r = await _ui("get", "/lists/new-audit")
    assert _signed_out(r), (r.status_code, dict(r.headers))


async def test_audit_page_shows_a_failed_location_load():
    with patch("ui.api_client.get_locations", new=AsyncMock(side_effect=APIError(500, "The location store is unavailable."))):
        r = await _ui("get", "/lists/new-audit")
    body = html.unescape(r.text)
    assert "The location store is unavailable." in body
    assert 'class="flash flash--error"' in r.text
    assert t("documents.audit_no_locations") not in body


# ── Contact create duplicate check (X4a) ───────────────────────────────────


async def test_contact_create_shows_a_failed_duplicate_check():
    create = AsyncMock(return_value={"entity_id": "contact:new"})
    with patch("ui.api_client.list_contacts", new=AsyncMock(side_effect=APIError(500, "Contacts could not be read."))), \
         patch("ui.api_client.create_contact", new=create):
        r = await _ui("post", "/contacts/create?type=customer", headers={"HX-Request": "true"})
    assert r.status_code == 500
    assert r.text == "Contacts could not be read."
    create.assert_not_called()
    with patch("ui.api_client.list_contacts", new=AsyncMock(side_effect=APIError(401, "Session expired"))), \
         patch("ui.api_client.create_contact", new=create):
        r = await _ui("post", "/contacts/create?type=customer", headers={"HX-Request": "true"})
    assert _signed_out(r), (r.status_code, dict(r.headers))
    create.assert_not_called()


# ── Journal form settings read (X4b) ───────────────────────────────────────


def _journal_reads(company):
    return (patch("ui.api_client.get_company", new=company),
            patch("ui.api_client.get_chart", new=AsyncMock(return_value={"items": []})),
            patch("ui.api_client.list_contacts", new=AsyncMock(return_value={"items": [], "total": 0})))


async def test_journal_form_sends_ended_session_to_sign_in():
    a, b, c = _journal_reads(AsyncMock(side_effect=APIError(401, "Session expired")))
    with a, b, c:
        r = await _ui("get", "/accounting/journal/new?ts=2026-11-01")
    assert _signed_out(r), (r.status_code, dict(r.headers))


async def test_journal_form_says_when_settings_cannot_be_read():
    reason = "Company settings could not be read."
    for role in ("owner", "viewer"):
        # Only the form's settings read fails; later reads (currency, page chrome) answer.
        a, b, c = _journal_reads(AsyncMock(side_effect=[APIError(500, reason)] + [_COMPANY] * 5))
        with a, b, c:
            r = await _ui("get", "/accounting/journal/new?ts=2026-11-01", role=role)
        body = html.unescape(r.text)
        assert (role, reason in body) == (role, True)
        # A permission that was never checked is never claimed missing.
        missing = html.unescape(no_access_text(permission="manage_accounting"))
        assert (role, missing in body) == (role, False)


# ── Bulk duplicate (J4) ────────────────────────────────────────────────────


async def test_bulk_duplicate_names_each_refusal():
    items = {"item:a": {"id": "item:a", "sku": "SKU-A", "name": "Alpha"},
             "item:b": {"id": "item:b", "sku": "SKU-B", "name": "Bravo"}}

    async def _create(token, data):
        if data.get("name") == "Bravo":
            raise APIError(409, "Bravo is archived and cannot be copied.")
        return {"id": "item:copy", "event_id": "e1"}

    with patch("ui.api_client.get_item", new=AsyncMock(side_effect=lambda token, eid: items[eid])), \
         patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": [], "total": 0})), \
         patch("ui.api_client.create_item", new=_create):
        r = await _ui("post", "/api/items/bulk/duplicate",
                      content=b"selected=item%3Aa&selected=item%3Ab",
                      headers={"content-type": "application/x-www-form-urlencoded"})
    body = html.unescape(r.text + json.dumps(dict(r.headers)))
    assert t("inventory.bulk_duplicated_partial", ok=1, failed=1) in body
    assert t("inventory.bulk_duplicate_refusals", items="SKU-B: Bravo is archived and cannot be copied.") in body


# ── Work center (J5) ───────────────────────────────────────────────────────


async def test_work_center_refusal_is_shown():
    refusal = "A work center called New work center already exists."
    with patch("ui.api_client.create_work_center", new=AsyncMock(side_effect=APIError(409, refusal))), \
         patch("ui.api_client.list_work_centers", new=AsyncMock(return_value={"items": []})), \
         patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        r = await _ui("post", "/manufacturing/work-centers/new", headers={"HX-Request": "true"})
    assert refusal in json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"]
    assert 'id="wc-table"' in r.text
    # A failed table read says why where the table was, never an empty table.
    with patch("ui.api_client.create_work_center", new=AsyncMock(return_value={"id": "wc:1"})), \
         patch("ui.api_client.list_work_centers", new=AsyncMock(side_effect=APIError(500, "Work centers could not be read."))), \
         patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        r = await _ui("post", "/manufacturing/work-centers/new", headers={"HX-Request": "true"})
    assert 'id="wc-table"' in r.text and "Work centers could not be read." in html.unescape(r.text)
    assert 'class="flash flash--error"' in r.text
    for status in (401,):
        with patch("ui.api_client.create_work_center", new=AsyncMock(side_effect=APIError(status, "Session expired"))):
            r = await _ui("post", "/manufacturing/work-centers/new", headers={"HX-Request": "true"})
        assert _signed_out(r), (r.status_code, dict(r.headers))


@pytest.mark.parametrize("field,typed,sent", [
    ("labor_rate", "1234567.89", 1234567.89), ("labor_rate", "", None), ("labor_rate", " 7.5 ", 7.5),
    ("capacity", "2.5", 2.5), ("capacity", "1,250", 1250.0), ("hours_per_day", "-0", None), ("capacity", "-0", 0.0), ("hours_per_day", "7.5", 7.5), ("hours_per_day", "0", None),
    ("hours_per_day", "-1", None), ("name", "Bench 2", "Bench 2"), ("notes", "", None), ("name", "", "unsent"),
])
async def test_work_center_inline_edit_sends_each_field_as_entered(field, typed, sent):
    """A cell edit sends its field to the API: numbers read from their text (the labor rate as
    a typed amount), a working day of zero or less unset, a blank name not sent at all."""
    patch_wc = AsyncMock(return_value={})
    with patch("ui.api_client.patch_work_center", new=patch_wc), \
         patch("ui.api_client.list_work_centers", new=AsyncMock(return_value={"items": []})), \
         patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        r = await _ui("post", f"/manufacturing/work-centers/wc:1/save/{field}", data={"value": typed})
    assert r.status_code == 200 and 'id="wc-table"' in r.text
    assert [c.args[1:] for c in patch_wc.await_args_list] == ([] if sent == "unsent" else [("wc:1", {field: sent})])


@pytest.mark.parametrize("field", ["labor_rate", "capacity", "hours_per_day"])
@pytest.mark.parametrize("typed", ["12_50", "1_0.5", "nan", "inf", "1e3", "abc", "\uff15"])
async def test_work_center_number_cell_that_is_no_number_is_refused_naming_it(field, typed):
    """A work-center number cell is read by money's one reader: text that is no number is refused
    naming the field and the text, nothing is sent, and the stored value is never cleared."""
    patch_wc = AsyncMock(return_value={})
    with patch("ui.api_client.patch_work_center", new=patch_wc), \
         patch("ui.api_client.list_work_centers", new=AsyncMock(return_value={"items": []})), \
         patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        r = await _ui("post", f"/manufacturing/work-centers/wc:1/save/{field}", data={"value": typed})
    assert r.status_code == 200 and patch_wc.await_count == 0
    said = json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"]
    assert said == t("migration.err_export_number", where=t(f"field.{field}"), value=typed)


async def test_work_center_labor_rate_no_float_keeps_is_refused_naming_it():
    patch_wc = AsyncMock(return_value={})
    with patch("ui.api_client.patch_work_center", new=patch_wc), \
         patch("ui.api_client.list_work_centers", new=AsyncMock(return_value={"items": []})), \
         patch("ui.api_client.get_locations", new=AsyncMock(return_value=_LOCATIONS)):
        r = await _ui("post", "/manufacturing/work-centers/wc:1/save/labor_rate", data={"value": "99999999999999.99"})
    assert patch_wc.await_count == 0
    assert "99999999999999.99" in json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"]


async def test_contact_default_credit_limit_is_sent_as_typed_or_refused_naming_it():
    """The default credit limit is a typed amount: one a stored float keeps is sent exactly,
    one it would change is refused naming it, and nothing is saved."""
    patch_defaults = AsyncMock(return_value={})
    with patch("ui.api_client.patch_contact_defaults", new=patch_defaults), \
         patch("ui.api_client.get_contact_defaults", new=AsyncMock(return_value={})), \
         patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=[])):
        kept = await _ui("patch", "/settings/contacts/defaults", data={"default_credit_limit": "1234567.89"})
        refused = await _ui("patch", "/settings/contacts/defaults", data={"default_credit_limit": "99999999999999.99"})
    assert kept.status_code == 200
    assert [c.args[1]["default_credit_limit"] for c in patch_defaults.await_args_list] == [1234567.89]
    assert refused.status_code == 422 and "99999999999999.99" in refused.text


_RECIPE_ITEM = {"id": "it:1", "recipe": {"output_qty": 1, "components": [{"item_id": "it:2", "quantity": 1}],
                                         "labor": [{"operation": "Cut", "kind": "hourly", "hours": 1, "rate": 5}]}}


@pytest.mark.parametrize("field,typed,sent,title", [
    ("recipe__labor__0__rate", "1234567.89", 1234567.89, None),
    ("recipe__labor__0__rate", "99999999999999.99", "unsent", "99999999999999.99"),
    ("recipe__components__0__quantity", "0", "unsent", t("inventory.not_saved_quantity_positive")),
])
async def test_recipe_cell_is_saved_as_typed_or_refused_naming_it(field, typed, sent, title):
    """A recipe cell's figure is read as typed: one a stored float keeps is saved exactly, one it
    would change is refused naming it, and a component of nothing is refused as such."""
    import copy
    set_recipe = AsyncMock(return_value={})
    with patch("ui.api_client.get_item", new=AsyncMock(side_effect=lambda *a: copy.deepcopy(_RECIPE_ITEM))), \
         patch("ui.api_client.set_item_recipe", new=set_recipe):
        r = await _ui("patch", f"/api/items/it:1/field/{field}", data={"value": typed})
    assert r.status_code == 200
    _, section, idx, fname = field.split("__")
    assert [c.args[2][section][int(idx)][fname] for c in set_recipe.await_args_list] == ([] if sent == "unsent" else [sent])
    if title:
        assert "cell--error" in r.text and title in html.unescape(r.text)


@pytest.mark.parametrize("typed,sent", [("40", 40.0), ("99999999999999.99", "refused")])
async def test_bulk_transform_child_cost_below_freight_is_sent_as_typed_or_refused_naming_it(typed, sent):
    """A child cost below the parent's freight is the child's goods cost entire, sent as typed;
    one no stored float keeps is refused naming it and nothing is transformed."""
    from celerp_inventory.services import CostTotalBelowLanded
    transform = AsyncMock(return_value={"child_sku": "C-1", "parent_sku": "P-1"})
    with patch("ui.api_client.get_item", new=AsyncMock(return_value={"id": "it:1"})), \
         patch("ui.routes.inventory._company_currency", new=AsyncMock(return_value="USD")), \
         patch("ui.routes.inventory._cost_written_back", side_effect=CostTotalBelowLanded(30.0)), \
         patch("ui.api_client.transform_item", new=transform):
        r = await _ui("post", "/api/items/bulk/transform", data={
            "entity_id": "it:1", "child_sku": "C-1", "child_qty": "1", "child_cost_total": typed})
    if sent == "refused":
        assert transform.await_count == 0
        assert "flash--warning" in r.text and typed in html.unescape(r.text)
    else:
        assert [c.args[2]["child_cost_total"] for c in transform.await_args_list] == [sent]


# ── Reorder to a purchase order (J7) ───────────────────────────────────────

_UNITS = [{"name": "piece", "decimals": 0}, {"name": "kg", "decimals": 2}, {"name": "bag"}]
_PO = {"id": "doc:PO-1", "doc_type": "purchase_order", "status": "draft", "line_items": [], "version": 3}


def _item(eid: str, unit: str, reorder_qty=None, **extra) -> dict:
    item = {"entity_id": eid, "sku": eid.split(":")[-1].upper(), "name": eid, "sell_by": unit,
            "purchase_conversion_factor": 1, "cost_price": 2}
    if reorder_qty is not None:
        item["reorder_qty"] = reorder_qty
    return {**item, **extra}


@contextmanager
def _send_to_reads(items: dict, units=_UNITS):
    get_item = AsyncMock(side_effect=lambda token, eid: items[eid]) if isinstance(items, dict) else items
    get_units = AsyncMock(return_value=units) if isinstance(units, list) else units
    with patch_item_reads(get_item), patch.multiple(
            "ui.api_client", get_units=get_units, get_document_taxes=AsyncMock(return_value=[]),
            get_line_tax_component=AsyncMock(return_value=None), get_doc=AsyncMock(return_value=_PO),
            get_company=AsyncMock(return_value={"currency": "USD"})):
        yield


async def _send_to(doc_type: str, ids: list[str], target: str = ""):
    body = "&".join([f"selected={i}" for i in ids] + [f"send_to_doc_type={doc_type}", f"send_to_target={target}"])
    return await _ui("post", "/api/items/send-to", content=body.encode(),
                     headers={"content-type": "application/x-www-form-urlencoded", "HX-Request": "true"})


async def test_reorder_refuses_items_without_reorder_quantity():
    items = {"item:a": _item("item:a", "piece", 5), "item:b": _item("item:b", "piece")}
    for target in ("", "doc:PO-1"):
        create, patch_doc = AsyncMock(return_value={"id": "doc:PO-9"}), AsyncMock(return_value={})
        reads = _send_to_reads(items)
        with reads, patch("ui.api_client.create_doc", new=create), patch("ui.api_client.patch_doc", new=patch_doc):
            r = await _send_to("purchase_order", ["item:a", "item:b"], target)
        body = html.unescape(r.text)
        assert (target, t("inv.reorder_needs_quantity", items="B") in body) == (target, True), body
        create.assert_not_called()
        patch_doc.assert_not_called()


async def test_reorder_uses_the_api_unit_rule():
    """A unit in the company list with no decimals key is whole units, as the API reads it."""
    from ui.routes.documents import _reorder_lines_from_inventory
    reads = _send_to_reads({"item:a": _item("item:a", "bag", 2.5)})
    with reads:
        lines = await _reorder_lines_from_inventory("tok", ["item:a"])
    assert lines[0]["quantity"] == 3


async def test_reorder_lines_pass_the_api_quantity_rule():
    """Every unit kind by every reorder quantity: the builder refuses naming the item, or emits a
    line the API's own quantity rule accepts."""
    from celerp.services.units import build_unit_map, validate_line_quantity
    from ui.routes.documents import _reorder_lines_from_inventory
    unit_map = build_unit_map(_UNITS)
    for unit in ("piece", "kg", "bag", "unknown-unit", "service"):
        for reorder_qty in (None, 0.3, 5):
            item = _item("item:q", unit, reorder_qty)
            reads = _send_to_reads({"item:q": item})
            with reads:
                try:
                    lines = await _reorder_lines_from_inventory("tok", ["item:q"])
                except APIError as e:
                    assert (unit, reorder_qty, "Q" in error_message(e)) == (unit, reorder_qty, True)
                    continue
            line = lines[0]
            validate_line_quantity(line["quantity"], line["unit"], unit_map)


async def test_reorder_shows_a_failed_read_and_creates_nothing():
    items = {"item:a": _item("item:a", "piece", 5)}
    failing_reads = [
        ("units", AsyncMock(side_effect=APIError(500, "Units could not be read."))),
        ("item", AsyncMock(side_effect=APIError(500, "Item could not be read."))),
    ]
    for which, failing in failing_reads:
        for target in ("", "doc:PO-1"):
            create, patch_doc = AsyncMock(return_value={"id": "doc:PO-9"}), AsyncMock(return_value={})
            reads = _send_to_reads(failing if which == "item" else items, failing if which == "units" else _UNITS)
            with reads, patch("ui.api_client.create_doc", new=create), patch("ui.api_client.patch_doc", new=patch_doc):
                r = await _send_to("purchase_order", ["item:a"], target)
            assert (which, target, "could not be read." in html.unescape(r.text)) == (which, target, True), r.text
            create.assert_not_called()
            patch_doc.assert_not_called()
    reads = _send_to_reads(items, AsyncMock(side_effect=APIError(401, "Session expired")))
    with reads:
        r = await _send_to("purchase_order", ["item:a"], "doc:PO-1")
    assert _signed_out(r), (r.status_code, dict(r.headers))


async def test_line_builder_shows_a_failed_item_read():
    """The line builder and the supplier grouping read never leave an item out without a word."""
    failing = AsyncMock(side_effect=APIError(500, "Item could not be read."))
    for doc_type in ("invoice", "list", "memo", "purchase_order"):
        create_doc, create_list = AsyncMock(return_value={"id": "doc:X"}), AsyncMock(return_value={"id": "list:X"})
        reads = _send_to_reads(failing)
        with reads, patch("ui.api_client.create_doc", new=create_doc), \
                patch("ui.api_client.create_list", new=create_list):
            r = await _send_to(doc_type, ["item:a"])
        assert (doc_type, "Item could not be read." in html.unescape(r.text)) == (doc_type, True), r.text
        create_doc.assert_not_called()
        create_list.assert_not_called()


async def test_po_line_suggestion_uses_the_api_unit_rule():
    from ui.routes.documents import _po_line_suggestions
    doc = {"line_items": [{"entity_id": "item:a", "quantity": 0}]}
    with patch_item_reads(AsyncMock(return_value=_item("item:a", "bag"))), \
         patch("ui.api_client.get_reorder_suggestion", new=AsyncMock(return_value={"reorder_qty": 2.5})), \
         patch("ui.api_client.get_units", new=AsyncMock(return_value=_UNITS)):
        out = await _po_line_suggestions("tok", doc)
    assert out == {"item:a": "3"}


@pytest.mark.parametrize("key", ["inv.reorder_needs_quantity", "inventory.bulk_duplicate_refusals"])
async def test_new_messages_in_every_locale(key):
    """Both new messages are written in every catalog (not left to the English fallback), and
    each keeps the {items} slot the route fills."""
    from pathlib import Path
    catalogs = sorted((Path(__file__).resolve().parents[1] / "ui" / "locales").glob("*.json"))
    assert len(catalogs) >= 12
    for path in catalogs:
        value = json.loads(path.read_text(encoding="utf-8")).get(key) or ""
        assert (path.stem, "{items}" in value) == (path.stem, True), value


_NO_NUMBER = ["12_50", "1_0.5", "nan", "inf", "1e3", "abc", "５"]


@pytest.mark.parametrize("typed", _NO_NUMBER)
@pytest.mark.parametrize("route,sender", [("payment", "record_payment"), ("refund", "refund_payment")])
async def test_payment_amount_that_is_no_number_is_refused_as_no_number(route, sender, typed):
    """A payment or refund amount that is no number is refused as no number, naming it, and nothing
    is sent; it is never read as 0 and refused as not greater than zero."""
    send = AsyncMock(return_value={})
    with patch(f"ui.api_client.{sender}", new=send):
        r = await _ui("post", f"/docs/doc:1/{route}", data={"amount": typed, "payment_index": "0"})
    assert send.await_count == 0
    said = json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"]
    assert said == t("migration.err_export_number", where=t("label.amount"), value=typed)


@pytest.mark.parametrize("typed", _NO_NUMBER)
async def test_recipe_output_quantity_that_is_no_number_is_refused_as_no_number(typed):
    """A recipe's output quantity that is no number is refused naming it; nothing is saved."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.set_item_recipe", new=send), \
         patch("ui.api_client.get_item", new=AsyncMock(return_value={"recipe": None})):
        r = await _ui("post", "/api/items/item:1/recipe-autosave", data={"output_qty": typed})
    assert send.await_count == 0
    assert html.escape(t("migration.err_export_number", where=t("inventory.output_qty_label"), value=typed),
                       quote=False) in r.text


# A count of whole things typed in a form: int would read "12_50" as 1250, "0_2" as 2 and a
# full-width digit as a digit; each is refused as no whole number (api.typed_count).
_NO_WHOLE = ["12_50", "0_2", "1_0", "\uff12", "abc", "2.5", "nan", "inf", "1e3", "-1"]


@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_unit_decimals_that_are_no_whole_number_are_refused_naming_them(typed):
    """A new unit's decimals that are no whole number are refused naming them; the unit is not
    created with 0 decimals."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_units", new=send), \
         patch("ui.api_client.get_units", new=AsyncMock(return_value=[])):
        r = await _ui("post", "/settings/units/add", data={"name": "box", "decimals": typed})
    assert send.await_count == 0
    assert html.escape(t("migration.err_export_number", where=t("th.decimals"), value=typed), quote=False) in r.text


@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_unit_decimals_cell_that_is_no_whole_number_is_refused_naming_it(typed):
    """An existing unit's decimals cell that is no whole number is refused naming it and nothing
    is saved; before, the typed text was dropped and the unit saved unchanged without a word."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_units", new=send), \
         patch("ui.api_client.get_units", new=AsyncMock(return_value=[{"name": "box", "decimals": 0}])):
        r = await _ui("patch", "/settings/units/box/decimals", data={"value": typed})
    assert send.await_count == 0
    assert html.escape(t("migration.err_export_number", where=t("th.decimals"), value=typed), quote=False) in r.text


@pytest.mark.parametrize("typed, sent", [("3", 3), (" 4 ", 4), ("2.0", 2), ("0", 0)])
async def test_unit_decimals_whole_number_is_sent_as_typed(typed, sent):
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_units", new=send), \
         patch("ui.api_client.get_units", new=AsyncMock(return_value=[{"name": "box", "decimals": 0}])):
        await _ui("patch", "/settings/units/box/decimals", data={"value": typed})
    assert send.await_args.args[1][0]["decimals"] == sent


@pytest.mark.parametrize("path, reader, sender", [
    ("/settings/schema/0/position", "get_item_schema", "patch_item_schema"),
    ("/settings/cat-schema/gem/0/position", "get_category_schema", "patch_category_schema")])
@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_schema_position_that_is_no_whole_number_is_refused(path, reader, sender, typed):
    """A schema field's position that is no whole number is refused and nothing is saved; int read
    "1_0" as position 10."""
    send = AsyncMock(return_value={})
    with patch(f"ui.api_client.{sender}", new=send), \
         patch(f"ui.api_client.{reader}", new=AsyncMock(return_value=[{"key": "a", "label": "A", "position": 0}])):
        r = await _ui("patch", path, data={"value": typed})
    assert send.await_count == 0
    assert html.escape(t("settings.position_must_be_a_whole_number"), quote=False) in r.text


@pytest.mark.parametrize("path, reader, sender", [
    ("/settings/schema/1/position", "get_item_schema", "patch_item_schema"),
    ("/settings/cat-schema/gem/1/position", "get_category_schema", "patch_category_schema")])
async def test_schema_position_whole_number_is_saved_as_typed(path, reader, sender):
    send = AsyncMock(return_value={})
    fields = [{"key": "a", "label": "A", "position": 0}, {"key": "b", "label": "B", "position": 1}]
    with patch(f"ui.api_client.{sender}", new=send), \
         patch(f"ui.api_client.{reader}", new=AsyncMock(return_value=fields)):
        await _ui("patch", path, data={"value": " 7 "})
    assert {f["key"]: f["position"] for f in send.await_args.args[-1]} == {"a": 0, "b": 7}


@pytest.mark.parametrize("field, key", [("custom_interval_days", "subscriptions.err_custom_days"),
                                        ("catchup_periods", "subscriptions.err_catchup_window"),
                                        ("grace_days", "subscriptions.err_grace_days")])
@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_subscription_day_count_that_is_no_whole_number_is_refused_naming_it(field, key, typed):
    """A schedule's day or period count that is no whole number gets the field's refusal; nothing
    is read or saved (int read "12_50" as 1250 days)."""
    get_doc = AsyncMock(return_value={})
    with patch("ui.api_client.get_doc", new=get_doc):
        r = await _ui("patch", f"/subscriptions/sub:1/schedule/{field}", data={"value": typed})
    assert get_doc.await_count == 0
    assert json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"] == t(key)


@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_payment_term_days_that_are_no_whole_number_are_refused(typed):
    """A payment term's days that are no whole number are refused; nothing is saved."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_payment_terms", new=send), \
         patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=[{"name": "Net", "days": 30}])):
        r = await _ui("patch", "/settings/terms/0/days", data={"value": typed})
    assert send.await_count == 0
    key = "error.days_negative" if typed == "-1" else "error.days_must_be_number"
    assert html.escape(t(key), quote=False) in r.text


async def test_payment_term_whole_days_are_saved_as_typed():
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_payment_terms", new=send), \
         patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=[{"name": "Net", "days": 30}])):
        await _ui("patch", "/settings/terms/0/days", data={"value": "45.0"})
    assert send.await_args.args[1] == [{"name": "Net", "days": 45}]


async def test_payment_term_days_no_float_keeps_are_refused_naming_them_in_the_users_language():
    """typed_amount's refusal reaches the cell through refusal_text, translated; nothing is saved."""
    from celerp.services.money import MONEY_DIGITS

    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_payment_terms", new=send), \
         patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=[{"name": "Net", "days": 30}])):
        r = await _ui("patch", "/settings/terms/0/days", data={"value": "99999999999999.99"})
    assert send.await_count == 0
    shown = t("money.err_amount_unstorable", amount="99999999999999.99", digits=MONEY_DIGITS)
    assert html.escape(shown, quote=False) in r.text, r.text


@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_numbering_next_that_is_no_whole_number_is_refused(typed):
    """A document sequence's next number that is no whole number is refused; nothing is saved."""
    send = AsyncMock(return_value={})
    seq = [{"doc_type": "invoice", "prefix": "INV", "next": 1, "pattern": ""}]
    with patch("ui.api_client.patch_doc_sequence", new=send), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={**_COMPANY, "current_role": "owner"})), \
         patch("ui.api_client.get_doc_sequences", new=AsyncMock(return_value=seq)):
        r = await _ui("patch", "/settings/numbering/invoice/next", data={"value": typed})
    assert send.await_count == 0
    assert html.escape(t("settings.must_be_a_number"), quote=False) in r.text


@pytest.mark.parametrize("typed", _NO_WHOLE)
async def test_expiring_report_days_that_are_no_whole_number_are_refused(typed):
    """The expiring report's day window that is no whole number is refused, never read as
    another window."""
    read = AsyncMock(return_value={"count": 0, "days_threshold": 30, "lines": []})
    with patch("ui.api_client.get_expiring", new=read):
        r = await _ui("get", "/reports/expiring", params={"days": typed})
    assert read.await_count == 0
    assert r.status_code == 400 and t("error.days_must_be_number") in r.text


async def test_bank_opening_balance_no_float_keeps_is_refused_naming_it():
    """An opening balance past what a stored figure keeps is refused naming it; no bank account is
    created."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.create_bank_account", new=send):
        r = await _ui("post", "/settings/accounting/bank-accounts/new",
                      data={"bank_name": "B", "account_number": "1", "currency": "USD",
                            "opening_balance": "9999999999999.999"})
    assert send.await_count == 0
    assert "error-banner" in r.text and "9999999999999.999" in r.text


async def test_bank_currency_corrected_together_sends_together():
    """Ticking "change every bank account on this ledger account" sends the correction as one for
    them all."""
    send = AsyncMock(return_value={})
    with patch("ui.api_client.patch_bank_account", new=send):
        r = await _ui("patch", "/settings/accounting/bank-accounts/b1", data={"currency": "USD", "together": "1"})
    assert r.status_code == 204
    assert send.await_args.args[2] == {"currency": "USD", "together": True}


async def test_bank_currency_corrected_alone_shows_the_refusal_naming_the_way_out():
    """Correcting one bank of a shared ledger account alone sends it alone; the books' refusal,
    naming the way out, is shown on the form."""
    refusal = t("acct.err_bank_code_change_together", account="1010", banks="A, B", currency="USD",
                together=t("settings_accounting.bank_currency_together"))
    send = AsyncMock(side_effect=APIError(422, refusal))
    with patch("ui.api_client.patch_bank_account", new=send):
        r = await _ui("patch", "/settings/accounting/bank-accounts/b1", data={"currency": "USD"})
    assert send.await_args.args[2] == {"currency": "USD"}
    assert html.escape(refusal, quote=False) in r.text and "error-banner" in r.text


@pytest.mark.parametrize("typed", _NO_NUMBER + ["1,5", "NaN", "1e20"])
async def test_contact_default_credit_limit_that_is_no_number_is_refused_naming_it(typed):
    """A default credit limit typed as text that is no number is refused in words naming it, and
    nothing is saved; never a server error."""
    patch_defaults = AsyncMock(return_value={})
    with patch("ui.api_client.patch_contact_defaults", new=patch_defaults):
        r = await _ui("patch", "/settings/contacts/defaults", data={"default_credit_limit": typed})
    assert patch_defaults.await_count == 0
    assert r.status_code == 422
    assert r.text == t("acct.err_not_a_number", where=t("label.default_credit_limit"), value=typed)


# A figure the books cannot store exactly is a number: every reader that refuses text that is no
# number lets money's own bounded refusal through, never calling the figure no number and echoing
# it whole (owner O1): the import cell reader (docs and subscriptions imports read through it), a
# picked line's quantity and a recipe's output quantity.
_UNSTORABLE = ["99999999999999999999", "1." + "1" * 2000, "9" * 5000]


def _money_words(said: str) -> None:
    assert "can't be stored" in said and len(said.encode()) < 2000, said[:300]


@pytest.mark.parametrize("typed", _UNSTORABLE)
async def test_a_figure_too_large_to_store_is_refused_in_money_words_by_each_reader(typed):
    from collections import OrderedDict

    from ui.routes import documents
    from ui.routes.csv_import import cell_number
    from ui.routes.docs_import import _group_row
    for read in (lambda: cell_number({"total": typed}, "total"),
                 lambda: _group_row(OrderedDict(), ("invoice", "D-1"), {"total": typed}),
                 lambda: documents._picked_quantity(typed, "Line 1")):
        with pytest.raises(ValueError) as refused:
            read()
        _money_words(str(getattr(refused.value, "detail", refused.value)))
    send = AsyncMock(return_value={})
    with patch("ui.api_client.set_item_recipe", new=send), \
         patch("ui.api_client.get_item", new=AsyncMock(return_value={"recipe": None})):
        r = await _ui("post", "/api/items/item:1/recipe-autosave", data={"output_qty": typed})
    assert send.await_count == 0 and len(r.text.encode()) < 6000 and "can't be stored" in r.text, r.text[:300]


@pytest.mark.parametrize("typed", _UNSTORABLE)
async def test_a_figure_too_large_to_store_is_refused_in_money_words_by_each_form_door(typed):
    """An item's reserve quantity, a split's child quantity and a stock count's counted quantity
    answer a figure no float keeps in money's own bounded words, not as text that is no number."""
    from ui.routes import documents
    send = AsyncMock(return_value={})
    with patch("ui.api_client.reserve_item", new=send), patch("ui.api_client.split_item", new=send), \
         patch("ui.api_client.set_audit_count", new=send):
        for path, data in (("/api/items/item:1/reserve", {"quantity": typed}),
                           ("/api/items/item:1/split-inline", {"child_qty": typed}),
                           ("/lists/doc:1/line/item:1", {"counted_qty": typed})):
            r = await _ui("post", path, data=data, headers={"HX-Request": "true"})
            said = r.text + json.dumps(json.loads(r.headers.get("HX-Trigger", "{}")), ensure_ascii=False)
            assert send.await_count == 0, path
            assert len(said.encode()) < 6000 and "can't be stored" in said, (path, said[:300])
    _money_words(documents._return_measures({"weight_k": typed}, "k"))
