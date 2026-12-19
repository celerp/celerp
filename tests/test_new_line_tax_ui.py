# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A line added from inventory starts with the company's default tax for its document's
side, the same way on every path: a new invoice or memo from items, items appended to an
existing document, and a purchase order from reorder. The document itself gets no stacked
document-level taxes, a list's lines stay untaxed, and when the tax list cannot be read the
error is shown and nothing is created or changed."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from test_helpers import patch_item_reads
from celerp.tax_regimes import get_regime
from test_helpers import line_snapshot
from test_ui import _authed, _mock_get_company, _mock_get_modules, ui_client  # noqa: F401  (fixtures)
from ui.api_client import APIError

pytestmark = pytest.mark.asyncio

_FORM = {"content-type": "application/x-www-form-urlencoded"}
_ITEM = {"entity_id": "item:p1", "sku": "JWL-002", "name": "Gold Ring", "quantity": 2, "sell_by": "piece",
         "sale_price": 1200, "cost_price": 10, "reorder_qty": 24, "attributes": {}}


def _line_tax(name: str, rate: float, code_id: str = "th-vat-7") -> list[dict]:
    """The taxes a new line carries for the pack's standard code ``code_id``."""
    return [line_snapshot(name, rate, code_id=code_id, category="standard")]


def _taxes(country: str = "TH") -> AsyncMock:
    return AsyncMock(return_value=get_regime(country)["taxes"])


async def _post(ui_client, url: str, body: bytes, *, taxes: AsyncMock, create=None, doc=None, patch_doc=None,
                component=None):
    ui_client.cookies.update(_authed())
    with (
        patch_item_reads(AsyncMock(return_value=_ITEM)),
        patch("ui.api_client.get_units", new=AsyncMock(return_value=[{"name": "piece", "decimals": 0}])),
        patch("ui.api_client.get_company", new=AsyncMock(return_value={"currency": "USD"})),
        patch("ui.api_client.get_document_taxes", new=taxes),
        patch("ui.api_client.get_line_tax_component", new=component or AsyncMock(return_value=None)),
        patch("ui.api_client.create_doc", new=create or AsyncMock(return_value={"id": "doc:NEW-1"})),
        patch("ui.api_client.get_doc", new=AsyncMock(return_value=doc or {})),
        patch("ui.api_client.patch_doc", new=patch_doc or AsyncMock(return_value={"event_id": "e1"})),
    ):
        return await ui_client.post(url, content=body, headers=_FORM)


@pytest.mark.parametrize("country, expected", [
    ("TH", _line_tax("VAT 7%", 7.0)),
    ("IN", _line_tax("IGST 18%", 18.0, "in-igst-18")),
    ("AU", _line_tax("GST 10%", 10.0, "au-gst-10")),
    ("ZZ", None),  # no pack: the generic list, whose default rate is zero
])
async def test_a_new_invoice_from_items_starts_with_the_default_line_tax(ui_client, country, expected):
    create = AsyncMock(return_value={"id": "doc:INV-1"})
    r = await _post(ui_client, "/docs/from-items/new", b"selected=item%3Ap1", taxes=_taxes(country), create=create)
    assert r.status_code == 204, r.text
    payload = create.call_args[0][1]
    assert not payload.get("doc_taxes")
    line = payload["line_items"][0]
    assert line.get("taxes") == expected if expected else not line.get("taxes")

    # A list is not a taxed document: its lines stay untaxed and no tax list is read.
    taxes = _taxes(country)
    create = AsyncMock(return_value={"id": "list:L-1"})
    with (
        patch_item_reads(AsyncMock(return_value=_ITEM)),
        patch("ui.api_client.get_document_taxes", new=taxes),
        patch("ui.api_client.get_line_tax_component", new=AsyncMock(return_value=None)),
        patch("ui.api_client.create_list", new=create),
    ):
        r = await ui_client.post("/lists/from-items/new", content=b"selected=item%3Ap1", headers=_FORM)
    assert r.status_code == 204, r.text
    assert not create.call_args[0][1]["line_items"][0].get("taxes")
    taxes.assert_not_awaited()


async def test_send_to_new_invoice_starts_with_the_default_line_tax(ui_client):
    create = AsyncMock(return_value={"id": "doc:INV-1"})
    r = await _post(ui_client, "/api/items/send-to",
                    b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=__new__",
                    taxes=_taxes(), create=create)
    assert r.status_code == 204, r.text
    payload = create.call_args[0][1]
    assert not payload.get("doc_taxes")
    assert payload["line_items"][0]["taxes"] == _line_tax("VAT 7%", 7.0)


async def test_memo_from_items_starts_with_the_default_line_tax(ui_client):
    create = AsyncMock(return_value={"id": "doc:MEMO-1"})
    taxes = _taxes()
    r = await _post(ui_client, "/api/items/send-to",
                    b"selected=item%3Ap1&send_to_doc_type=memo&send_to_target=__new__",
                    taxes=taxes, create=create)
    assert r.status_code == 204, r.text
    payload = create.call_args[0][1]
    assert not payload.get("doc_taxes")
    assert payload["line_items"][0]["taxes"] == _line_tax("VAT 7%", 7.0)
    assert taxes.await_args.args[1] == "memo"

    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    memo = {"doc_type": "memo", "line_items": [{"description": "Old", "quantity": 1, "unit_price": 5}]}
    r = await _post(ui_client, "/api/items/send-to",
                    b"selected=item%3Ap1&send_to_doc_type=memo&send_to_target=doc%3AMEMO-1",
                    taxes=_taxes(), doc=memo, patch_doc=patch_doc)
    assert r.status_code == 204, r.text
    patched = patch_doc.call_args[0][2]
    assert not patched.get("doc_taxes")
    assert patched["line_items"][1]["taxes"] == _line_tax("VAT 7%", 7.0)


@pytest.mark.parametrize("url, body", [
    ("/docs/from-items/add", b"selected=item%3Ap1&target_id=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=doc%3AINV-1"),
])
async def test_appending_items_uses_the_target_documents_default(ui_client, url, body):
    """The appended line takes the default of the document it lands on, read by that
    document's own type, and the client sends no money of its own: the draft is recomputed."""
    taxes = _taxes()
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    target = {"doc_type": "invoice", "line_items": [{"description": "Old", "quantity": 1, "unit_price": 100}]}
    r = await _post(ui_client, url, body, taxes=taxes, doc=target, patch_doc=patch_doc)
    assert r.status_code == 204, r.text
    patched = patch_doc.call_args[0][2]
    assert patched["line_items"][1]["taxes"] == _line_tax("VAT 7%", 7.0)
    assert "subtotal" not in patched and "total" not in patched
    assert taxes.await_args.args[1] == "invoice"


def _with_inter() -> list[dict]:
    """The Thai list plus a code of the component "inter" a subdivision rule can name."""
    taxes = get_regime("TH")["taxes"]
    vat = next(tax for tax in taxes if tax["name"] == "VAT 7%")
    return [*taxes, {**vat, "id": "zz-inter-7", "name": "Inter 7%", "component": "inter", "is_default": False}]


async def test_appending_items_follows_the_buyers_subdivision_rule(ui_client):
    """A line appended to a draft for a contact the pack's subdivision rule matches takes the
    component the rule names, not the company default; the rule is read for that contact and
    that document type."""
    from celerp.tax_regimes import line_tax, tax_day

    taxes = _with_inter()
    target = {"doc_type": "invoice", "contact_id": "contact:C1",
              "line_items": [{"description": "Old", "quantity": 1, "unit_price": 100}]}
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    component = AsyncMock(return_value="inter")
    r = await _post(ui_client, "/docs/from-items/add", b"selected=item%3Ap1&target_id=doc%3AINV-1",
                    taxes=AsyncMock(return_value=taxes), doc=target, patch_doc=patch_doc, component=component)
    assert r.status_code == 204, r.text
    assert patch_doc.call_args[0][2]["line_items"][1]["taxes"] == [line_tax(taxes[-1], tax_day(target), "sales")]
    assert component.await_args.args[1:] == ("contact:C1", "invoice")


async def test_the_editors_new_line_follows_the_saved_contacts_subdivision_rule(ui_client):
    """The editor's added-row template starts with the component the rule names for the saved
    contact (a contact change reloads the page, so the template follows it)."""
    import json

    from bs4 import BeautifulSoup

    from celerp.tax_regimes import line_tax, tax_day

    taxes = _with_inter()
    doc = {"doc_type": "invoice", "status": "draft", "contact_id": "contact:C1", "line_items": [],
           "entity_id": "doc:INV-1", "id": "doc:INV-1", "ref_id": "INV-1", "currency": "THB", "version": 1,
           "subtotal": 0.0, "tax": 0.0, "total": 0.0}
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.get_doc", new=AsyncMock(return_value=doc)), \
            patch("ui.api_client.get_document_taxes", new=AsyncMock(return_value=taxes)), \
            patch("ui.api_client.get_line_tax_component", new=AsyncMock(return_value="inter")):
        page = await ui_client.get("/docs/doc:INV-1")
    assert page.status_code == 200, page.text[-500:]
    template = page.text.split('id="line-row-tpl">', 1)[1].split("</template>", 1)[0]
    sel = BeautifulSoup(template, "html.parser").select_one('[data-name="tax_select"]')
    chosen = sel.find("option", value=sel["data-orig"])
    assert json.loads(chosen["data-tax"]) == line_tax(taxes[-1], tax_day(doc), "sales")


@pytest.mark.parametrize("target", ["__new__", "doc%3APO-1"])
async def test_po_from_reorder_starts_with_the_purchase_default(ui_client, target):
    """A purchase order line starts with the purchase-side default; a withholding row is
    never a default, so it is never added on its own."""
    taxes = _taxes()
    create = AsyncMock(return_value={"id": "doc:PO-1"})
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    po = {"doc_type": "purchase_order", "line_items": [{"description": "Old", "quantity": 1, "unit_price": 5}]}
    r = await _post(ui_client, "/api/items/send-to",
                    f"selected=item%3Ap1&send_to_doc_type=purchase_order&send_to_target={target}".encode(),
                    taxes=taxes, create=create, doc=po, patch_doc=patch_doc)
    assert r.status_code == 204, r.text
    lines = (create.call_args[0][1] if target == "__new__" else patch_doc.call_args[0][2])["line_items"]
    assert lines[-1]["taxes"] == _line_tax("VAT 7%", 7.0)
    assert taxes.await_args.args[1] == "purchase_order"


@pytest.mark.parametrize("url, body", [
    ("/docs/from-items/new", b"selected=item%3Ap1"),
    ("/docs/from-items/add", b"selected=item%3Ap1&target_id=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=__new__"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=memo&send_to_target=__new__"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=purchase_order&send_to_target=__new__"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=memo&send_to_target=doc%3AMEMO-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=purchase_order&send_to_target=doc%3APO-1"),
])
async def test_a_failed_tax_read_creates_no_document(ui_client, url, body):
    create = AsyncMock(return_value={"id": "doc:NEW-1"})
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    failing = AsyncMock(side_effect=APIError(503, "The tax list could not be read."))
    r = await _post(ui_client, url, body, taxes=failing, create=create,
                    doc={"doc_type": "invoice", "line_items": []}, patch_doc=patch_doc)
    assert r.status_code == 200, r.text
    assert "The tax list could not be read." in r.text
    assert "flash--error" in r.text
    create.assert_not_awaited()
    patch_doc.assert_not_awaited()


_DRAFT = {"entity_id": "doc:INV-1", "doc_type": "invoice", "status": "draft", "currency": "THB", "version": 4,
          "line_items": [{"line_id": "33333333-3333-4333-8333-333333333333", "description": "Ring", "quantity": 1,
                          "unit_price": 100}],
          "doc_taxes": [{"code": "VAT 7%", "rate": 7.0, "amount": 7.0, "order": 0, "is_compound": False}],
          "subtotal": 100.0, "tax": 7.0, "total": 107.0}


async def _save_lines(ui_client, body: dict, *, patch_doc: AsyncMock, get_doc: AsyncMock):
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.patch_doc", new=patch_doc), patch("ui.api_client.get_doc", new=get_doc):
        return await ui_client.post("/docs/doc:INV-1/lines", json=body)


async def test_save_doc_lines_forwards_doc_taxes(ui_client):
    """Removing a stored document tax on a draft is saved with the lines, and the reply carries
    the stored tax rows and total the API computed, so the screen shows the server's figures."""
    patch_doc = AsyncMock(return_value={"version": 5})
    r = await _save_lines(ui_client, {"line_items": _DRAFT["line_items"], "doc_taxes": _DRAFT["doc_taxes"]},
                          patch_doc=patch_doc, get_doc=AsyncMock(return_value=_DRAFT))
    assert r.status_code == 200, r.text
    assert patch_doc.call_args[0][2]["doc_taxes"] == _DRAFT["doc_taxes"]
    out = r.json()
    assert out["ok"] is True and out["version"] == 5
    assert "VAT 7%" in out["money"]["stored_tax_rows_html"] and 'data-doc-tax-index="0"' in out["money"]["stored_tax_rows_html"]
    assert "107" in out["money"]["total"]

    r = await _save_lines(ui_client, {"line_items": _DRAFT["line_items"], "doc_taxes": []},
                          patch_doc=patch_doc, get_doc=AsyncMock(return_value={**_DRAFT, "doc_taxes": []}))
    assert r.status_code == 200, r.text
    assert patch_doc.call_args[0][2]["doc_taxes"] == []

    await _save_lines(ui_client, {"line_items": _DRAFT["line_items"]},
                      patch_doc=patch_doc, get_doc=AsyncMock(return_value=_DRAFT))
    assert "doc_taxes" not in patch_doc.call_args[0][2]


@pytest.mark.parametrize("list_type,total", [("quotation", "107"), ("shipping_doc", "100")])
async def test_save_list_lines_returns_the_stored_money(ui_client, list_type, total):
    """A list save brings back the money the API stored, as a document save does, so the panel
    never keeps its own estimate. A shipping document's total is its declared value."""
    # A list stores its tax amount as tax_amount (its tax field is the header rate).
    stored = {**_DRAFT, "entity_id": "list:Q-1", "doc_type": "list", "list_type": list_type, "tax_amount": 7.0}
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.patch_list_line_page", new=AsyncMock(return_value={"version": 5})), \
            patch("ui.api_client.get_list", new=AsyncMock(return_value=stored)):
        r = await ui_client.post("/lists/list:Q-1/lines", json={"line_items": [], "expected_version": 4})
    assert r.status_code == 200, r.text
    money = r.json()["money"]
    assert total in money["total"] and "100" in money["subtotal"]
    assert "VAT 7%" in money["stored_tax_rows_html"]


async def test_save_doc_lines_refused_doc_taxes_returns_the_api_error(ui_client):
    async def _patch(token, entity_id, data, expected_version=None):
        if "doc_taxes" in data:
            raise APIError(422, "This tax isn't valid on this document.")
        return {"version": 5}

    r = await _save_lines(ui_client, {"line_items": [], "doc_taxes": [{"code": "?", "rate": "x"}]},
                          patch_doc=AsyncMock(side_effect=_patch), get_doc=AsyncMock(return_value=_DRAFT))
    assert r.status_code == 422
    assert r.json()["error"] == "This tax isn't valid on this document."


async def test_save_doc_lines_reread_failure_reports_the_error(ui_client):
    r = await _save_lines(ui_client, {"line_items": _DRAFT["line_items"]},
                          patch_doc=AsyncMock(return_value={"version": 5}),
                          get_doc=AsyncMock(side_effect=APIError(503, "The document could not be read.")))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "version": 5, "error": "The document could not be read.",
                        "line_ids": ["33333333-3333-4333-8333-333333333333"]}


async def test_save_list_lines_reread_failure_reports_the_error(ui_client):
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.patch_list_line_page", new=AsyncMock(return_value={"version": 5})), \
            patch("ui.api_client.get_list", new=AsyncMock(side_effect=APIError(503, "The list could not be read."))):
        r = await ui_client.post("/lists/list:Q-1/lines", json={"line_items": [], "expected_version": 4})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "version": 5, "error": "The list could not be read.", "line_ids": []}


_LEVY_WHOLE = [{"code": "Levy 5%", "rate": 5.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}]
_LINES_DIFFER = {"doc_type": "invoice", "doc_taxes": _LEVY_WHOLE,
                 "line_items": [{"description": "Old", "quantity": 1, "unit_price": 100,
                                 "taxes": _line_tax("VAT 7%", 7.0)},
                                {"description": "Older", "quantity": 1, "unit_price": 100, "taxes": []}]}


@pytest.mark.parametrize("url, body", [
    ("/docs/from-items/add", b"selected=item%3Ap1&target_id=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=doc%3AINV-1"),
])
async def test_appending_where_the_lines_differ_leaves_the_tax_to_the_user(ui_client, url, body):
    """A draft taxed as a whole whose lines carry different taxes: the appended line is stored with
    its tax still to be set (None), so the editor shows "--" for it after a reload."""
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _post(ui_client, url, body, taxes=_taxes(), doc=_LINES_DIFFER, patch_doc=patch_doc)
    assert r.status_code == 204, r.text
    added = patch_doc.call_args[0][2]["line_items"][2]
    assert "taxes" in added and added["taxes"] is None


async def _import_csv(ui_client, csv: str, *, doc: dict, patch_doc: AsyncMock, taxes: AsyncMock | None = None):
    ui_client.cookies.update(_authed())
    with (
        patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": [_ITEM]})),
        patch("ui.api_client.get_document_taxes", new=taxes or _taxes()),
        patch("ui.api_client.get_line_tax_component", new=AsyncMock(return_value=None)),
        patch("ui.api_client.get_doc", new=AsyncMock(return_value=doc)),
        patch("ui.api_client.patch_doc", new=patch_doc),
    ):
        return await ui_client.post("/docs/doc:INV-1/items/csv", files={"file": ("lines.csv", csv.encode())})


@pytest.mark.parametrize("doc, expected", [
    ({"doc_type": "invoice", "line_items": []}, _line_tax("VAT 7%", 7.0)),
    ({"doc_type": "invoice", "doc_taxes": _LEVY_WHOLE,
      "line_items": [{"description": "Old", "quantity": 1, "unit_price": 100, "taxes": _line_tax("VAT 7%", 7.0)}]},
     _line_tax("VAT 7%", 7.0)),
    (_LINES_DIFFER, None),
], ids=["new-line-default", "levy-keeps-vat", "lines-differ"])
async def test_a_line_imported_from_csv_takes_the_tax_a_new_line_takes(ui_client, doc, expected):
    """A CSV row with no tax of its own is a new line like any other: the company default on a plain
    draft ($107 for $100), the taxes the lines carry on a draft taxed as a whole ($224 with the levy),
    or left for the user to set where those lines differ. The client sends no money of its own."""
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _import_csv(ui_client, "sku,quantity\nJWL-002,1\n", doc=doc, patch_doc=patch_doc)
    assert r.status_code == 200, r.text
    patched = patch_doc.call_args[0][2]
    added = patched["line_items"][-1]
    assert "taxes" in added and added["taxes"] == expected
    assert "tax_rate" not in added and "tax_code" not in added
    assert "subtotal" not in patched and "total" not in patched


async def test_a_csv_row_with_its_own_tax_keeps_it(ui_client):
    """A row that names its tax rate keeps it, a zero rate included: the file decided it."""
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _import_csv(ui_client, "sku,quantity,tax_rate\nJWL-002,1,0\n",
                          doc={"doc_type": "invoice", "line_items": []}, patch_doc=patch_doc)
    assert r.status_code == 200, r.text
    added = patch_doc.call_args[0][2]["line_items"][-1]
    assert added["tax_rate"] == 0 and "taxes" not in added


async def test_a_failed_tax_read_imports_no_csv_line(ui_client):
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _import_csv(ui_client, "sku,quantity\nJWL-002,1\n", doc={"doc_type": "invoice", "line_items": []},
                          patch_doc=patch_doc, taxes=AsyncMock(side_effect=APIError(503, "The tax list could not be read.")))
    assert r.status_code == 503 and r.json()["error"] == "The tax list could not be read."
    patch_doc.assert_not_awaited()


@pytest.mark.parametrize("url, body", [
    ("/docs/from-items/add", b"selected=item%3Ap1&target_id=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=invoice&send_to_target=doc%3AINV-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=memo&send_to_target=doc%3AMEMO-1"),
    ("/api/items/send-to", b"selected=item%3Ap1&send_to_doc_type=purchase_order&send_to_target=doc%3APO-1"),
])
async def test_appending_items_saves_against_the_version_it_read(ui_client, url, body):
    """The new line's tax is chosen from the document as read, so the save names that version: an
    edit made in between is refused (documents.err_doc_changed), never overwritten."""
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _post(ui_client, url, body, taxes=_taxes(), doc={**_DRAFT, "version": 9}, patch_doc=patch_doc)
    assert r.status_code == 204, r.text
    assert patch_doc.call_args.kwargs.get("expected_version") == 9


async def test_a_csv_import_saves_against_the_version_it_read(ui_client):
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    r = await _import_csv(ui_client, "sku,quantity\nJWL-002,1\n", doc={**_DRAFT, "version": 9}, patch_doc=patch_doc)
    assert r.status_code == 200, r.text
    assert patch_doc.call_args.kwargs.get("expected_version") == 9


async def test_a_line_field_edit_saves_against_the_version_it_read(ui_client):
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.get_doc", new=AsyncMock(return_value={**_DRAFT, "version": 9})), \
            patch("ui.api_client.patch_doc", new=patch_doc):
        await ui_client.patch("/docs/doc:INV-1/line/0/field/description", data={"value": "Ring, 18k"})
    assert patch_doc.call_args.kwargs.get("expected_version") == 9


async def test_every_rewrite_of_lines_read_from_the_server_names_the_version_it_read():
    """A UI route that reads a document and saves its line_items back from that read passes the
    version it read, as the list paths do (the CSV import writes through the resource's own patch,
    `write`). The editor's own save forwards the version the page read
    (tests/test_doc_line_save_version.py), and Use the rate in force, which saves the tax lists it
    rebuilds, is checked by its own test below."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "ui"
    calls = [m.group(0) for p in root.rglob("*.py")
             for m in re.finditer(r'(?:api\.patch_doc|\bawait write)\(token, \w+, \{"line_items":(?:[^\n]|\n\s+(?=expected_version=))*', p.read_text())]
    assert len(calls) == 6 and all("expected_version=" in call for call in calls), calls


async def test_use_the_rate_in_force_saves_against_the_version_it_read(ui_client):
    """Use the rate in force saves the tax lists it rebuilds against the version of the
    document it read, so a change saved in between is refused, not overwritten."""
    vat = {"id": "vat", "name": "VAT", "tax_type": "both", "category": "standard",
           "versions": [{"rate": 7.0, "valid_to": "2026-06-30"}, {"rate": 8.0, "valid_from": "2026-07-01"}]}
    doc = {**_DRAFT, "version": 9, "issue_date": "2026-07-15",
           "shipping_taxes": [{"code_id": "vat", "code": "VAT", "rate": 7.0, "version_from": None}]}
    patch_doc = AsyncMock(return_value={"event_id": "e1"})
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.get_doc", new=AsyncMock(return_value=doc)), \
            patch("ui.api_client.get_taxes", new=AsyncMock(return_value=[vat])), \
            patch("ui.api_client.get_company", new=AsyncMock(return_value={"timezone": "UTC"})), \
            patch("ui.api_client.patch_doc", new=patch_doc):
        r = await ui_client.post("/docs/doc:INV-1/tax-versions")
    assert r.status_code == 204, r.text
    assert patch_doc.call_args.args[2] == {"shipping_taxes": [{"code_id": "vat"}]}
    assert patch_doc.call_args.kwargs.get("expected_version") == 9


async def test_line_tax_component_read_sends_only_the_known_contact_and_type(monkeypatch):
    """The editor asks the server which component a new line takes, naming the contact and the
    document type it knows and leaving out what it does not, and reads back the component."""
    import httpx

    import ui.api_client as api

    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"component": "inter"})

    monkeypatch.setattr(api, "_get_transport", lambda: httpx.MockTransport(answer))
    assert await api.get_line_tax_component("token", "contact:c1", "invoice") == "inter"
    assert await api.get_line_tax_component("token", None, "bill") == "inter"
    assert [(r.url.path, dict(r.url.params)) for r in seen] == [
        ("/companies/me/line-tax-component", {"contact_id": "contact:c1", "doc_type": "invoice"}),
        ("/companies/me/line-tax-component", {"doc_type": "bill"}),
    ]
