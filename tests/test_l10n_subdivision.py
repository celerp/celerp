# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Address subdivision: contact addresses and company locations carry an ISO 3166-2 code from
the country pack's list for the address country, and the pack's subdivision rules pick which tax
component a new line starts with (a buyer in another region, a territory with its own tax)."""
from __future__ import annotations

import uuid

from l10n_b_support import contact_state, ui, zz_company
from tax_money_support import company, contact, get, ok


async def _address(client, auth, cid: str, **fields):
    return await client.post(f"/crm/contacts/{cid}/addresses", headers=auth["headers"],
                             json={"address_type": "billing", "line1": "1 Main St", "is_default": True, **fields})


async def _change_address(client, auth, cid: str, address_id: str, **fields):
    return await client.patch(f"/crm/contacts/{cid}/addresses/{address_id}", headers=auth["headers"], json=fields)


async def _location(client, auth, address: dict | None = None) -> str:
    r = await client.post("/companies/me/locations", headers=auth["headers"],
                          json={"name": f"Main {uuid.uuid4().hex[:4]}", "type": "warehouse",
                                "address": address, "is_default": True})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _patch_location(client, auth, location_id: str, address: dict):
    return await client.patch(f"/companies/me/locations/{location_id}", headers=auth["headers"],
                              json={"address": address})


def _refused(r, *words: str) -> None:
    assert r.status_code == 422, r.text
    for word in words:
        assert word in r.text, (word, r.text)


async def test_subdivision_validated_per_country(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = ok(await client.post("/crm/contacts", headers=auth["headers"],
                               json={"name": "Buyer ES", "contact_type": "customer"}))["id"]

    r = await _address(client, auth, cid, country="ES", subdivision="ES-CN")
    assert r.status_code == 200, r.text
    address_id = r.json()["address_id"]
    [stored] = (await contact_state(client, auth, cid))["addresses"]
    assert stored["subdivision"] == "ES-CN"

    # V2: a code outside the pack list, one of another country, one with no country on the address.
    _refused(await _change_address(client, auth, cid, address_id, subdivision="ES-XX"), "ES-XX")
    _refused(await _change_address(client, auth, cid, address_id, subdivision="PH-00"), "PH-00")
    _refused(await _address(client, auth, cid, subdivision="ES-MD"), "Set the address country first")
    [stored] = (await contact_state(client, auth, cid))["addresses"]
    assert stored["subdivision"] == "ES-CN"

    # S2: the contact page offers the country's codes; clearing the picker clears the code.
    page = await ui(auth, "GET", f"/contacts/{cid}")
    assert page.status_code == 200, page.text
    assert "ES-CN" in page.text and "Canarias" in page.text
    assert (await _change_address(client, auth, cid, address_id, subdivision="")).status_code == 200
    [stored] = (await contact_state(client, auth, cid))["addresses"]
    assert not stored.get("subdivision")

    # Company locations take the same rule.
    location_id = await _location(client, auth)
    r = await _patch_location(client, auth, location_id, {"country": "ES", "subdivision": "ES-MD"})
    assert r.status_code == 200 and r.json()["address"]["subdivision"] == "ES-MD", r.text
    _refused(await _patch_location(client, auth, location_id, {"country": "ES", "subdivision": "ES-XX"}), "ES-XX")
    _refused(await _patch_location(client, auth, location_id, {"subdivision": "ES-MD"}),
             "Set the address country first")

    # A company with no country has no list: every code is refused.
    bare = await company(session)
    other = await contact(client, bare, "Buyer", "customer")
    _refused(await _address(client, bare, other, country="ES", subdivision="ES-CN"), "ES-CN")
    _refused(await _patch_location(client, bare, await _location(client, bare),
                                   {"country": "ES", "subdivision": "ES-CN"}), "ES-CN")


async def test_location_subdivision_picker(client, session):
    """[S2] [E27] The settings locations table picks a location's subdivision from the pack list,
    keeps the address text and country beside it, shows "Name (CODE)", refuses a code outside the
    list in the cell and clears back to "--"."""
    auth = await zz_company(client, session, "zzES", "EUR")
    location_id = await _location(client, auth, {"text": "Calle Mayor 1", "country": "ES"})
    cell = f"/settings/locations/{location_id}/subdivision"

    page = await ui(auth, "GET", "/settings/inventory?tab=locations")
    assert page.status_code == 200, page.text
    assert "Region" in page.text and cell + "/edit" in page.text
    unknown_tab = await ui(auth, "GET", "/settings/inventory?tab=no-such-tab")
    assert unknown_tab.status_code == 200 and "Region" in unknown_tab.text, unknown_tab.text
    assert cell + "/edit" in unknown_tab.text, unknown_tab.text
    assert 'href="/settings/inventory?tab=locations" class="tab tab--active"' in unknown_tab.text, unknown_tab.text

    editor = await ui(auth, "GET", cell + "/edit")
    assert editor.status_code == 200, editor.text
    assert "Canarias (ES-CN)" in editor.text and f'hx-patch="{cell}"' in editor.text
    from unittest.mock import AsyncMock, patch

    from ui.api_client import APIError
    with patch("ui.api_client.get_company", new=AsyncMock(side_effect=APIError(404, "Company not found"))):
        refused = await ui(auth, "GET", cell + "/edit")
    assert "Company not found" in refused.text and "cell-error" in refused.text, refused.text

    saved = await ui(auth, "PATCH", cell, data={"value": "ES-CN"})
    assert saved.status_code == 200 and "Canarias (ES-CN)" in saved.text, saved.text
    [stored] = [loc for loc in (await client.get("/companies/me/locations", headers=auth["headers"])).json()["items"]
                if loc["id"] == location_id]
    assert stored["address"] == {"text": "Calle Mayor 1", "country": "ES", "subdivision": "ES-CN"}

    refused = await ui(auth, "PATCH", cell, data={"value": "ES-XX"})
    assert "cell-error" in refused.text and "ES-XX" in refused.text, refused.text

    cleared = await ui(auth, "PATCH", cell, data={"value": ""})
    assert cleared.status_code == 200 and '<span class="cell-text">--</span>' in cleared.text, cleared.text
    [stored] = [loc for loc in (await client.get("/companies/me/locations", headers=auth["headers"])).json()["items"]
                if loc["id"] == location_id]
    assert stored["address"] == {"text": "Calle Mayor 1", "country": "ES"}


async def _sales_codes(client, auth) -> list[dict]:
    return ok(await client.get("/companies/me/taxes", headers=auth["headers"]))


async def _item(client, auth) -> str:
    sku = f"SD-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Widget", "status": "available", "sell_by": "piece", "quantity": 5,
        "retail_price": 20, "cost_price": 8})
    assert r.status_code == 200, r.text
    return sku


async def _scanned_codes(client, auth, cid: str, sku: str) -> list[str]:
    """The tax codes a new line for ``sku`` starts with on an invoice to contact ``cid``."""
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "issue_date": "2026-10-01", "contact_id": cid, "line_items": []})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.post(f"/docs/{doc_id}/scan", headers=auth["headers"],
                          json={"barcode": sku, "run_key": uuid.uuid4().hex[:6]})
    assert r.status_code == 200 and r.json()["scanned"] == 1, r.text
    [new_line] = (await get(client, auth, doc_id))["line_items"]
    return [tax["code_id"] for tax in new_line["taxes"] or []]


async def _buyer(client, auth, country: str, subdivision: str) -> str:
    cid = await contact(client, auth, f"Buyer {subdivision}", "customer")
    r = await _address(client, auth, cid, country=country, subdivision=subdivision)
    assert r.status_code == 200, r.text
    return cid


def _by_component(codes: list[dict], component: str) -> str:
    [code_id] = [c["id"] for c in codes if c.get("component") == component]
    return code_id


async def test_subdivision_drives_component_rule(client, session):
    # zzES: a buyer in ES-CN takes the territory the pack rule names (IGIC), elsewhere the default.
    es = await zz_company(client, session, "zzES", "EUR")
    await _location(client, es, {"country": "ES", "subdivision": "ES-MD"})
    sku = await _item(client, es)
    codes = await _sales_codes(client, es)
    default = [c["id"] for c in codes if c.get("is_default")]
    assert await _scanned_codes(client, es, await _buyer(client, es, "ES", "ES-CN"), sku) == [
        _by_component(codes, "igic")]
    assert await _scanned_codes(client, es, await _buyer(client, es, "ES", "ES-CT"), sku) == default

    # zzPH: a buyer in another region than the seller takes the component the rule names.
    ph = await zz_company(client, session, "zzPH")
    await _location(client, ph, {"country": "PH", "subdivision": "PH-00"})
    sku = await _item(client, ph)
    codes = await _sales_codes(client, ph)
    default = [c["id"] for c in codes if c.get("is_default")]
    assert await _scanned_codes(client, ph, await _buyer(client, ph, "PH", "PH-07"), sku) == [
        _by_component(codes, "inter")]
    # The same region keeps the company default.
    assert await _scanned_codes(client, ph, await _buyer(client, ph, "PH", "PH-00"), sku) == default


async def test_address_added_and_changed_on_the_contact_page(client, session):
    """An address added and then changed from the contact page keeps every field the form sends,
    the subdivision included, and the redrawn address book shows it."""
    auth = await zz_company(client, session, "zzES", "EUR")
    cid = ok(await client.post("/crm/contacts", headers=auth["headers"],
                               json={"name": "Buyer ES", "contact_type": "customer"}))["id"]
    form = {"address_type": "billing", "line1": "1 Calle Mayor", "line2": "Piso 2", "city": "Las Palmas",
            "state": "Gran Canaria", "postal_code": "35001", "country": "ES", "subdivision": "ES-CN",
            "attn": "Accounts", "is_default": "on"}
    r = await ui(auth, "POST", f"/contacts/{cid}/addresses", data=form)
    assert r.status_code == 200 and "1 Calle Mayor" in r.text, r.text
    [stored] = (await contact_state(client, auth, cid))["addresses"]
    assert {k: stored.get(k) for k in form if k != "is_default"} == {k: v for k, v in form.items() if k != "is_default"}
    assert stored["is_default"] is True

    r = await ui(auth, "PATCH", f"/contacts/{cid}/addresses/{stored['address_id']}",
                 data={**form, "subdivision": "ES-MD", "city": "Madrid"})
    assert r.status_code == 200 and "Madrid" in r.text, r.text
    [stored] = (await contact_state(client, auth, cid))["addresses"]
    assert (stored["subdivision"], stored["city"], stored["attn"]) == ("ES-MD", "Madrid", "Accounts")

    # The add and edit forms offer the company country's regions; the edit form starts on the stored one.
    new = await ui(auth, "GET", f"/contacts/{cid}/addresses/new?type=shipping")
    assert new.status_code == 200 and 'name="subdivision"' in new.text and "ES-CN" in new.text, new.text
    edit = await ui(auth, "GET", f"/contacts/{cid}/addresses/{stored['address_id']}/edit")
    assert edit.status_code == 200 and 'name="subdivision"' in edit.text and 'value="ES-MD"' in edit.text, edit.text

    # A second address removed from the page leaves the redrawn book with the first one only.
    r = await ui(auth, "POST", f"/contacts/{cid}/addresses",
                 data={**form, "line1": "9 Muelle", "is_default": ""})
    [second] = [a for a in (await contact_state(client, auth, cid))["addresses"] if a["line1"] == "9 Muelle"]
    r = await ui(auth, "DELETE", f"/contacts/{cid}/addresses/{second['address_id']}")
    assert r.status_code == 200 and 'id="addresses-section"' in r.text and "Madrid" in r.text, r.text
    assert "9 Muelle" not in r.text
    r = await ui(auth, "GET", f"/contacts/{cid}/addresses/section")
    assert r.status_code == 200 and 'id="addresses-section"' in r.text and "Madrid" in r.text, r.text

    # Another address made primary from the page becomes the stored default, and the redrawn book shows it.
    await ui(auth, "POST", f"/contacts/{cid}/addresses", data={**form, "line1": "3 Rambla", "is_default": ""})
    [third] = [a for a in (await contact_state(client, auth, cid))["addresses"] if a["line1"] == "3 Rambla"]
    r = await ui(auth, "POST", f"/contacts/{cid}/addresses/{third['address_id']}/make-primary")
    assert r.status_code == 200 and 'id="addresses-section"' in r.text and "3 Rambla" in r.text, r.text
    assert {a["line1"]: a["is_default"] for a in (await contact_state(client, auth, cid))["addresses"]} == {
        "1 Calle Mayor": False, "3 Rambla": True}


async def test_a_pack_without_subdivision_rules_reads_no_address():
    """A company whose pack has no subdivision rules gives new lines no component and reads no
    location or contact address to decide it."""
    from celerp.localization.subdivision import line_tax_component

    class NoReads:
        def __getattr__(self, name):
            raise AssertionError(f"read {name} with no subdivision rules")

    assert await line_tax_component(NoReads(), uuid.uuid4(), {}, "contact:c1", "invoice") is None
