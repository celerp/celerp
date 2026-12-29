# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Pack fields and the commodity code: every issued document keeps the item's HS code it was
issued with; the country pack relabels the HS code and states its digit count; the field schema
carries the pack's contact and document fields, which save in ``attributes`` with a message
beside a value that breaks the pack rule or the country module's check."""
from __future__ import annotations

import json
import uuid

import pytest

from l10n_b_support import contact_state, patch_contact, ui, zz_company
from l10n_compliance_support import COUNTRY_MODULE, admit
from tax_money_support import contact, doc, finalized, get, ok, patch_doc
from test_migration_lifecycle import _member_token


@pytest.fixture
def zz_modules(monkeypatch):
    yield from admit(monkeypatch, *COUNTRY_MODULE.values())


async def _item(client, auth, hs_code: str) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"HS-{uuid.uuid4().hex[:6]}", "name": "Teak bowl", "status": "available", "sell_by": "piece",
        "quantity": 5, "retail_price": 40, "cost_price": 10, "hs_code": hs_code})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _set_hs_code(client, auth, item_id: str, old: str, new: str):
    return await client.patch(f"/items/{item_id}", headers=auth["headers"],
                              json={"fields_changed": {"hs_code": {"old": old, "new": new}}})


async def test_issued_doc_freezes_hs_code(client, session):
    auth = await zz_company(client, session)
    item_id = await _item(client, auth, "12345678")
    inv = await doc(client, auth, "invoice", [{"description": "Teak bowl", "quantity": 1, "unit_price": 40.0,
                                                "item_id": item_id}])
    await finalized(client, auth, inv)
    assert (await _set_hs_code(client, auth, item_id, "12345678", "87654321")).status_code == 200

    assert (await get(client, auth, inv))["line_items"][0]["hs_code"] == "12345678"
    printed = await ui(auth, "GET", f"/docs/{inv}/print")
    assert printed.status_code == 200, printed.text
    assert "12345678" in printed.text and "87654321" not in printed.text


async def test_hs_code_label_and_digit_rule(client, session):
    es = await zz_company(client, session, "zzES", "EUR")
    schema = ok(await client.get("/companies/me/item-schema", headers=es["headers"]))
    assert {f["key"]: f["label"] for f in schema}["hs_code"] == "TARIC code"

    # V8: a code of the wrong length saves, with the digit rule beside it.
    item_id = await _item(client, es, "12345678")
    r = await _set_hs_code(client, es, item_id, "12345678", "1234")
    assert r.status_code == 200, r.text
    message = r.json()["field_messages"]["hs_code"]
    assert "TARIC code" in message and "8" in message and "10" in message
    assert ok(await client.get(f"/items/{item_id}", headers=es["headers"]))["hs_code"] == "1234"
    r = await _set_hs_code(client, es, item_id, "1234", "1234567890")
    assert r.status_code == 200 and "hs_code" not in r.json().get("field_messages", {}), r.text

    # zzPH: a goods code reads "HS code", a chapter 99 service code reads "Service code".
    ph = await zz_company(client, session)
    goods, service = await _item(client, ph, "44190000"), await _item(client, ph, "99831100")
    goods_page = await ui(ph, "GET", f"/inventory/{goods}")
    service_page = await ui(ph, "GET", f"/inventory/{service}")
    assert goods_page.status_code == 200 and service_page.status_code == 200
    assert "HS code" in goods_page.text and "Service code" not in goods_page.text
    assert "Service code" in service_page.text


async def test_field_schema_contacts_documents(client, session, zz_modules):
    from celerp.services.field_schema import get_effective_field_schema

    auth = await zz_company(client, session)
    keys = {entity: [f["key"] for f in await get_effective_field_schema(session, auth["company_id"], entity=entity)]
            for entity in ("item", "contact", "document")}
    assert "ph_atc" in keys["item"] and "hs_code" in keys["item"]
    assert "ph_rdo" in keys["contact"] and "ph_atc" not in keys["contact"]
    assert "ph_or_number" in keys["document"] and "ph_rdo" not in keys["document"]

    # S10: the pack fields render as editable cells on the contact and the document.
    cid = await contact(client, auth, "Buyer PH", "customer")
    inv = await doc(client, auth, "invoice", [{"description": "Service", "quantity": 1, "unit_price": 10.0}],
                    contact_id=cid)
    contact_page = await ui(auth, "GET", f"/contacts/{cid}")
    doc_page = await ui(auth, "GET", f"/docs/{inv}")
    assert contact_page.status_code == 200 and doc_page.status_code == 200
    assert "RDO code" in contact_page.text and "ph_rdo" in contact_page.text
    assert "OR number" in doc_page.text and "ph_or_number" in doc_page.text

    # V8: the country module's check gives its message; the value saves in attributes.
    r = await patch_contact(client, auth, cid, {"attributes": {"new": {"ph_rdo": "12"}}})
    assert r.status_code == 200, r.text
    assert r.json()["field_messages"] == {"ph_rdo": "The RDO code is three digits"}
    assert (await contact_state(client, auth, cid))["attributes"]["ph_rdo"] == "12"
    r = await patch_contact(client, auth, cid, {"attributes": {"new": {"ph_rdo": "123"}}})
    assert r.status_code == 200 and r.json()["field_messages"] == {}, r.text

    r = await patch_doc(client, auth, inv, "attributes", {"ph_or_number": "OR-0001"})
    assert r.status_code == 200, r.text
    assert (await get(client, auth, inv))["attributes"]["ph_or_number"] == "OR-0001"
    # A member who cannot edit documents sees the value without the click-to-edit cell.
    viewer = await _member_token(session, auth["company_id"], "viewer", f"viewer-{uuid.uuid4().hex[:6]}@t.test")
    seen = await ui(auth, "GET", f"/docs/{inv}", headers={"Authorization": f"Bearer {viewer}"})
    assert seen.status_code == 200 and "OR-0001" in seen.text, seen.text
    assert f"/docs/{inv}/pack-fields/ph_or_number/edit" not in seen.text
    editor = await ui(auth, "GET", f"/docs/{inv}/pack-fields/ph_or_number/edit", headers={"Authorization": f"Bearer {viewer}"})
    assert "Not editable" in editor.text and "OR-0001" not in editor.text, editor.text

    # V8: a pack pattern and a pack type each give a message; the value saves.
    es = await zz_company(client, session, "zzES", "EUR")
    es_contact = await contact(client, es, "Comprador", "customer")
    r = await patch_contact(client, es, es_contact, {"attributes": {"new": {"es_cnae": "47"}}})
    assert r.status_code == 200 and r.json()["field_messages"].get("es_cnae"), r.text
    assert (await contact_state(client, es, es_contact))["attributes"]["es_cnae"] == "47"

    et = await zz_company(client, session, "zzET", "ETB")
    et_contact = await contact(client, et, "Buyer ET", "customer")
    r = await patch_contact(client, et, et_contact, {"attributes": {"new": {"et_staff": "many"}}})
    assert r.status_code == 200 and r.json()["field_messages"].get("et_staff"), r.text
    assert (await contact_state(client, et, et_contact))["attributes"]["et_staff"] == "many"


async def test_field_schema_of_a_company_that_is_gone(session):
    """With no company the item schema is the default one and contacts and documents have no
    pack fields."""
    from celerp.services.field_schema import DEFAULT_ITEM_SCHEMA, get_effective_field_schema

    gone = uuid.uuid4()
    assert await get_effective_field_schema(session, gone) == DEFAULT_ITEM_SCHEMA
    assert await get_effective_field_schema(session, gone, entity="contact") == []
    assert await get_effective_field_schema(session, gone, entity="document") == []


@pytest.mark.parametrize("service, expected", [(None, None), ("Service code", "Service code")])
def test_hs_code_service_label_only_when_the_pack_names_another(monkeypatch, service, expected):
    """The commodity code field carries a service label only when the pack names one that differs
    from its label."""
    from celerp.services import field_schema

    monkeypatch.setattr(field_schema, "hs_code_label",
                        lambda settings, code=None: (service or "HS code") if code else "HS code")
    (hs,) = [f for f in field_schema.effective_field_schema({}) if f["key"] == "hs_code"]
    assert (hs["label"], hs["service_label"]) == ("HS code", expected)


async def test_pack_field_cells_edit_and_save(client, session, zz_modules):
    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Buyer PH", "customer")
    inv = await doc(client, auth, "invoice", [{"description": "Service", "quantity": 1, "unit_price": 10.0}],
                    contact_id=cid)

    editor = await ui(auth, "GET", f"/contacts/{cid}/pack-fields/ph_rdo/edit")
    assert editor.status_code == 200 and f"/contacts/{cid}/pack-fields/ph_rdo" in editor.text, editor.text
    saved = await ui(auth, "PATCH", f"/contacts/{cid}/pack-fields/ph_rdo", data={"value": "12"})
    assert saved.status_code == 200 and "The RDO code is three digits" in saved.text, saved.text
    assert (await contact_state(client, auth, cid))["attributes"]["ph_rdo"] == "12"
    page = await ui(auth, "GET", f"/contacts/{cid}")
    assert "The RDO code is three digits" in page.text

    # A key the pack does not declare is not editable and saves nothing.
    refused = await ui(auth, "PATCH", f"/contacts/{cid}/pack-fields/es_cnae", data={"value": "1234"})
    assert "es_cnae" not in ((await contact_state(client, auth, cid)).get("attributes") or {}), refused.text

    saved = await ui(auth, "PATCH", f"/docs/{inv}/pack-fields/ph_or_number", data={"value": "OR-0002"})
    assert saved.status_code == 200 and "OR-0002" in saved.text, saved.text
    assert (await get(client, auth, inv))["attributes"]["ph_or_number"] == "OR-0002"


async def test_pack_field_save_from_a_stale_read_keeps_the_other_edit(client, session, zz_modules, monkeypatch):
    """A pack field cell saved from attributes read before another admin changed them is refused
    in the cell, and the other admin's change is kept, on a contact and on a document."""
    import ui.api_client as api

    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Buyer PH", "customer")
    inv = await doc(client, auth, "invoice", [{"description": "Service", "quantity": 1, "unit_price": 10.0}],
                    contact_id=cid)
    for getter, path, read, write in (
            ("get_contact", f"/contacts/{cid}/pack-fields/ph_rdo", lambda: contact_state(client, auth, cid),
             lambda attrs: patch_contact(client, auth, cid, {"attributes": {"new": attrs}})),
            ("get_doc", f"/docs/{inv}/pack-fields/ph_or_number", lambda: get(client, auth, inv),
             lambda attrs: patch_doc(client, auth, inv, "attributes", attrs))):
        stale = await read()
        assert (await write({"other_admin": "kept"})).status_code == 200
        real, reads = getattr(api, getter), iter([stale])

        async def first_stale(token, entity_id, _real=real, _reads=reads):
            return next(_reads, None) or await _real(token, entity_id)

        monkeypatch.setattr(api, getter, first_stale)
        saved = await ui(auth, "PATCH", path, data={"value": "123"})
        monkeypatch.setattr(api, getter, real)
        toast = json.loads(saved.headers.get("HX-Trigger") or "{}")
        assert saved.status_code == 200 and "Someone else changed these fields" in json.dumps(toast), saved.headers
        assert (await read()).get("attributes") == {"other_admin": "kept"}, path


def test_pack_fields_card_is_nothing_without_pack_fields():
    """A company whose country pack declares no fields for the entity shows no pack field card."""
    from ui.components.pack_fields import pack_fields_card

    assert pack_fields_card("/contacts/c1", "contact", {}, {"ph_rdo": "1"}, None) == ""


@pytest.mark.parametrize("token, refusal", [(None, None), ("tok", "Contact not found")])
def test_pack_field_cells_without_a_session_or_with_a_refused_read(token, refusal):
    """Each pack field cell route answers in the cell: signed out with no session, and the API's
    refusal when the page's read is refused; nothing is saved."""
    from fasthtml.common import FastHTML
    from starlette.testclient import TestClient

    from ui.api_client import APIError
    from ui.components.pack_fields import add_pack_field_routes
    from ui.i18n import t

    async def read(request, tok, entity_id):
        raise APIError(404, refusal)

    async def save(tok, entity_id, attributes):
        raise AssertionError("saved without a session or a read")

    app = FastHTML()
    add_pack_field_routes(app, "/things/{entity_id}", "contact", read, save, lambda request: token)
    expected = refusal or t("error.session_expired")
    with TestClient(app) as c:
        for method, suffix in (("GET", "/display"), ("GET", "/edit"), ("PATCH", "")):
            r = c.request(method, f"/things/c1/pack-fields/ph_rdo{suffix}", data={"value": "123"})
            assert r.status_code == 200 and expected in r.text and "cell-error" in r.text, (method, suffix, r.text)


@pytest.mark.parametrize("status", [422, 401])
def test_pack_field_save_refused(monkeypatch, status):
    """A refused save redraws the cell with the API's refusal as an error toast; an expired session
    (401) is passed on to the app's sign-in handler instead of being drawn in the cell."""
    import ui.components.pack_fields as pack_fields
    from fasthtml.common import FastHTML
    from starlette.testclient import TestClient

    from ui.api_client import APIError

    monkeypatch.setattr(pack_fields, "effective_field_schema",
                        lambda settings, entity: [{"key": "ph_rdo", "label": "RDO code"}])

    async def read(request, tok, entity_id):
        return {"ph_rdo": "123"}, {}, {}, False

    async def save(tok, entity_id, edited_from, attributes):
        raise APIError(status, "Value refused")

    app = FastHTML()
    pack_fields.add_pack_field_routes(app, "/things/{entity_id}", "contact", read, save, lambda request: "tok")
    with TestClient(app) as c:
        if status == 401:
            with pytest.raises(APIError):
                c.patch("/things/c1/pack-fields/ph_rdo", data={"value": "456"})
            return
        r = c.patch("/things/c1/pack-fields/ph_rdo", data={"value": "456"})
    assert r.status_code == 200 and "123" in r.text, r.text
    assert "Value refused" in r.headers.get("HX-Trigger", ""), r.headers


def test_a_void_document_offers_no_pack_field_edit(monkeypatch):
    """A void document is read only (GEN-078): its country fields are shown, never offered for
    an edit; a draft offers it."""
    from fasthtml.common import to_xml
    from ui.components import pack_fields
    from ui.routes import documents

    monkeypatch.setattr(pack_fields, "effective_field_schema",
                        lambda settings, entity="item": [{"key": "zz_series", "label": "Series"}] if entity == "document" else [])
    offered = {}
    for status in ("void", "draft"):
        html = to_xml(documents._doc_detail({"id": "doc:inv-1", "doc_type": "invoice", "status": status, "currency": "USD",
                                             "total": 10.0, "line_items": [], "attributes": {"zz_series": "A"}}, role="owner"))
        assert "Series" in html, status
        offered[status] = "/docs/doc:inv-1/pack-fields/zz_series/edit" in html
    assert offered == {"void": False, "draft": True}
