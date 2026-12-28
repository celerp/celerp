"""New Customer, New Vendor and New Location ask for a name first: opening the form, leaving it
or sending it empty saves nothing."""
from __future__ import annotations

import pytest

from test_helpers import perm_setup, ui_get, ui_request
from ui.i18n import t

pytestmark = pytest.mark.asyncio

_CONTACTS = "/crm/contacts?limit=500"
_LOCATIONS = "/companies/me/locations"


@pytest.mark.parametrize("url, listing, refusal", [
    ("/contacts/create?type=customer", _CONTACTS, "contacts.err_name_required"),
    ("/contacts/create?type=vendor", _CONTACTS, "contacts.err_name_required"),
    ("/settings/locations/new", _LOCATIONS, "settings.name_required"),
])
async def test_nothing_is_saved_until_a_name_is_given(client, session, url, listing, refusal):
    headers = (await perm_setup(client, session))["admin_h"]

    async def names():
        return sorted(row["name"] for row in (await client.get(listing, headers=headers)).json()["items"])

    before = await names()
    form = await ui_get(headers, url)
    assert 'name="name"' in form.text and "hx-post" in form.text
    empty = await ui_request(headers, "POST", url, data={"name": "  "})
    assert t(refusal) in empty.text and "HX-Redirect" not in empty.headers
    assert await names() == before

    saved = await ui_request(headers, "POST", url, data={"name": "Harbor Supply"})
    assert saved.headers["HX-Redirect"]
    assert await names() == sorted([*before, "Harbor Supply"])


async def test_a_taken_location_name_is_said_at_the_form(client, session):
    headers = (await perm_setup(client, session))["admin_h"]
    await ui_request(headers, "POST", "/settings/locations/new", data={"name": "Annex"})
    again = await ui_request(headers, "POST", "/settings/locations/new", data={"name": "Annex"})
    assert t("company.err_location_name_taken", name="Annex") in again.text.replace("&quot;", '"')


async def test_renaming_a_contact_renames_the_browser_tab(client, session):
    headers = (await perm_setup(client, session))["admin_h"]
    made = await ui_request(headers, "POST", "/contacts/create?type=customer", data={"name": "Harbor Supply"})
    path = made.headers["HX-Redirect"]
    renamed = await ui_request(headers, "PATCH", f"{path}/field/name", data={"value": "Pier Supply"})
    assert "<title>Pier Supply - Celerp</title>" in renamed.text
