# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Shared steps for the localization part B tests: a company on a fixture country, its tax
identities and settings through the settings API, contacts through the contacts API and UI pages
rendered in process against the API."""
from __future__ import annotations

from tax_money_support import company, ok


async def zz_company(client, session, country: str = "zzPH", currency: str = "USD") -> dict:
    """A company with books whose country pack ``country`` is applied."""
    from test_l10n_country_update import _apply_country
    auth = await company(session, currency)
    await _apply_country(client, auth, country)
    return auth


async def settings(client, auth) -> dict:
    return ok(await client.get("/companies/me", headers=auth["headers"]))["settings"]


async def patch_settings(client, auth, values: dict, headers: dict | None = None):
    return await client.patch("/companies/me", headers=headers or auth["headers"], json={"settings": values})


async def company_tax_ids(client, auth, rows: list[dict], fingerprint: str | None = None):
    """Save the company's tax identities from the list last read (its fingerprint taken now when
    not given)."""
    from celerp.localization.taxcodes import list_fingerprint
    if fingerprint is None:
        fingerprint = list_fingerprint((await settings(client, auth)).get("tax_ids") or [])
    return await patch_settings(client, auth, {"tax_ids": rows, "tax_ids_fingerprint": fingerprint})


async def contact_state(client, auth, contact_id: str) -> dict:
    return ok(await client.get(f"/crm/contacts/{contact_id}", headers=auth["headers"]))


async def patch_contact(client, auth, contact_id: str, changes: dict, headers: dict | None = None):
    """PATCH a contact with ``changes`` as ``{field: {"new": value, ...}}``."""
    return await client.patch(f"/crm/contacts/{contact_id}", headers=headers or auth["headers"],
                              json={"fields_changed": changes})


async def ui(auth, method: str, path: str, headers: dict | None = None, **kwargs):
    """A UI request as the signed-in member, the UI talking to the API in process."""
    from unittest.mock import patch

    from httpx import ASGITransport, AsyncClient

    from celerp.main import app
    from ui.app import app as ui_app

    token = (headers or auth["headers"])["Authorization"].removeprefix("Bearer ")

    def bridged(tok=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        bearer = {"Authorization": f"Bearer {tok}"} if tok else {}
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={**bearer, **(headers or {})}, follow_redirects=follow_redirects)

    with patch("ui.api_client._local_client", bridged):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                               cookies={"celerp_token": token}) as client:
            return await client.request(method, path, **kwargs)



def pdf_text(data: bytes) -> str:
    """The text of every page of a PDF."""
    import io

    import pypdf
    return "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(io.BytesIO(data)).pages)
