# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tests for document share link generation and public read-only view."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient

from celerp_docs.doc_constants import SHAREABLE_DOC_TYPES
from celerp.services.email import EmailResult
from ui.i18n import refusal_text, t


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _token(client: AsyncClient) -> str:
    r = await client.post(
        "/auth/register",
        json={"company_name": "ShareCo", "email": "share@test.example", "name": "Admin", "password": "pwvalid1"},
    )
    return r.json()["access_token"]


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _doc_payload(doc_type: str = "invoice") -> dict:
    return {
        "doc_type": doc_type,
        "contact_name": "ACME Corp",
        "line_items": [
            {"description": "Widget A", "sku": "WGT-001", "quantity": 2, "unit_price": 500.0}
        ],
        "subtotal": 1000.0,
        "tax": 70.0,
        "total": 1070.0,
        "currency": "THB",
    }


async def _create_doc(client: AsyncClient, tok: str, doc_type: str = "invoice") -> str:
    r = await client.post("/docs", json=_doc_payload(doc_type), headers=_h(tok))
    assert r.status_code == 200
    return r.json()["id"]


# ---------------------------------------------------------------------------
# Share link generation (authenticated)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_share_link(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 200
    data = r.json()
    assert "token" in data
    # 9 random bytes -> 12 URL-safe chars: short enough to share, still unguessable
    assert len(data["token"]) == 12


@pytest.mark.asyncio
async def test_create_share_link_idempotent(client: AsyncClient):
    """Calling share twice returns the same token."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r1 = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    r2 = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["token"] == r2.json()["token"]


@pytest.mark.asyncio
async def test_create_share_link_requires_auth(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/share")
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_create_share_link_not_found(client: AsyncClient):
    tok = await _token(client)
    r = await client.post("/docs/nonexistent-doc-id/share", headers=_h(tok))
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Public share view
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_public_share_view_returns_html(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    body = r.text
    assert "Invoice" in body or "invoice" in body
    assert "ACME Corp" in body
    assert "WGT-001" in body


@pytest.mark.asyncio
async def test_public_share_view_contains_branding(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert "Powered by Celerp" in r.text
    assert "celerp.com" in r.text


@pytest.mark.asyncio
async def test_public_share_view_import_is_quiet_footer_link(client: AsyncClient):
    """The page is the sender's document, not a Celerp pitch: import and
    download live as small footer links, and the old prominent CTA (giant
    Accept button, signup pitch) stays gone."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok, "invoice")
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert "Import into Celerp" in r.text
    # The link carries the address the page is read from, which the page
    # itself fills in so a relay-hosted copy points at the relay address.
    assert 'id="dp-import"' in r.text
    assert 'href="https://www.celerp.com/accept"' in r.text
    assert "a.search='?link='+encodeURIComponent(location.origin+location.pathname)" in r.text
    # Brand line leads; import trails it. No direct bundle link (the accept
    # page offers the bundle as its own fallback) and no prominent CTA.
    assert r.text.index("Powered by Celerp") < r.text.index("Import into Celerp")
    assert f"/share/{token}/bundle" not in r.text
    assert "Accept this" not in r.text
    assert "Sign up free" not in r.text
    assert "btn-accept" not in r.text


@pytest.mark.asyncio
async def test_public_share_view_is_the_print_layout_with_letterhead(client: AsyncClient):
    """The share page renders through the same letterhead layout as the Print
    button - including the sender (From) block - not a separate design."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert r.status_code == 200
    # Sender letterhead uses the self-contact business name, not the owner person's name.
    assert 'class="dp-company-name">ShareCo<' in r.text
    assert "Bill To" in r.text
    assert "ACME Corp" in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_type", ["purchase_order", "consignment_in"])
async def test_supplier_side_docs_can_be_shared_and_imported(client: AsyncClient, doc_type):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok, doc_type)
    r = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 200, r.text
    assert "Import into Celerp" in (await client.get(f"/share/{r.json()['token']}")).text


@pytest.mark.asyncio
async def test_shipping_doc_cannot_be_shared(client: AsyncClient):
    """Shipping documents cannot be imported, so they cannot be shared either."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok, "shipping_doc")
    assert (await client.get(f"/docs/{entity_id}/share", headers=_h(tok))).status_code == 422
    assert (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).status_code == 422


@pytest.mark.asyncio
async def test_public_share_invalid_token_returns_404(client: AsyncClient):
    r = await client.get("/share/totally-invalid-token-xyz")
    assert r.status_code == 404
    assert "celerp.com" in r.text  # always shows helpful content, never a raw error


@pytest.mark.asyncio
async def test_public_share_no_auth_required(client: AsyncClient):
    """Public share view works without any auth headers."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    # No auth headers
    r = await client.get(f"/share/{token}")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Revoke
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_revoke_share_link(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    # Confirm it works before revoke
    r = await client.get(f"/share/{token}")
    assert r.status_code == 200

    # Revoke
    rev = await client.delete(f"/docs/{entity_id}/share", headers=_h(tok))
    assert rev.status_code == 200
    assert rev.json()["revoked"] is True

    # Now it should 404
    r2 = await client.get(f"/share/{token}")
    assert r2.status_code == 404


@pytest.mark.asyncio
async def test_revoke_nonexistent_share_returns_404(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.delete(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_revoke_then_reshare_keeps_stable_url(client: AsyncClient):
    """A document's link is stable: revoke turns it off, re-share turns the
    SAME token back on."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    t1 = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    await client.delete(f"/docs/{entity_id}/share", headers=_h(tok))
    assert (await client.get(f"/share/{t1}")).status_code == 404

    reshared = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert reshared["token"] == t1
    assert reshared["active"] is True
    assert (await client.get(f"/share/{t1}")).status_code == 200


# ---------------------------------------------------------------------------
# Share URL includes full accept link
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_share_link_returns_url(client: AsyncClient, monkeypatch):
    """The import link carries the share page address as one `link` value."""
    from urllib.parse import parse_qs, urlsplit

    from celerp.config import settings

    monkeypatch.setattr(settings, "celerp_public_url", "https://shop.example.com")
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    data = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    parts = urlsplit(data["url"])
    assert f"{parts.netloc}{parts.path}" == "www.celerp.com/accept"
    assert parse_qs(parts.query) == {"link": [f"https://shop.example.com/share/{data['token']}"]}
    assert data["view_url"] == f"https://shop.example.com/share/{data['token']}"


# ---------------------------------------------------------------------------
# Bundle download
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bundle_download_returns_json(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}/bundle")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    bundle = r.json()
    assert bundle["version"] == 1
    assert "doc" in bundle
    assert "exported_at" in bundle
    assert bundle["doc"].get("contact_name") == "ACME Corp"


@pytest.mark.asyncio
async def test_bundle_revision_matches_the_projection_that_supplied_the_content(client: AsyncClient, session):
    """An event committed after the projection was read must not raise the
    exported revision: the number and the content come from the same moment."""
    import uuid

    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]
    before = (await client.get(f"/share/{token}/bundle")).json()

    row = await session.get(Projection, (await _company_id(session, entity_id), entity_id))
    # A newer event for this document whose projection has not caught up yet.
    session.add(LedgerEntry(
        company_id=row.company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.updated", data={"fields_changed": {"notes": {"old": None, "new": "later"}}},
        actor_id=None, location_id=None, source="test",
        idempotency_key=str(uuid.uuid4()), metadata_={},
    ))
    await session.flush()

    after = (await client.get(f"/share/{token}/bundle")).json()
    assert after["source"]["revision"] == before["source"]["revision"]
    assert after["doc"] == before["doc"]


async def _company_id(session, entity_id: str):
    from sqlalchemy import select

    from celerp.models.projections import Projection
    return (await session.execute(
        select(Projection.company_id).where(Projection.entity_id == entity_id)
    )).scalar_one()


@pytest.mark.asyncio
async def test_customer_share_excludes_internal_notes_and_preserves_public_fields(client: AsyncClient):
    tok = await _token(client)
    payload = {
        **_doc_payload(),
        # A rated tax: an amount with no rate cannot be imported (see test_received_documents).
        "doc_taxes": [{"code": "VAT", "rate": 7.0}],
        "reference": "PO-PUBLIC-55",
        "terms_text": "PUBLIC SHARE TERMS",
        "customer_note": "PUBLIC SHARE NOTE",
        "notes": "SECRET INTERNAL NOTE - NEVER SEND",
    }
    created = await client.post("/docs", json=payload, headers=_h(tok))
    assert created.status_code == 200, created.text
    entity_id = created.json()["id"]
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    view = await client.get(f"/share/{token}")
    assert view.status_code == 200
    assert "PUBLIC SHARE TERMS" in view.text
    assert "PUBLIC SHARE NOTE" in view.text
    assert "PO-PUBLIC-55" in view.text
    assert "SECRET INTERNAL NOTE - NEVER SEND" not in view.text

    downloaded = await client.get(f"/share/{token}/bundle")
    assert downloaded.status_code == 200
    bundle = downloaded.json()
    exported = bundle["doc"]
    assert "notes" not in exported
    assert "account_code" not in str(exported)
    assert "amount_paid" not in exported
    assert "amount_outstanding" not in exported
    assert exported["terms_text"] == "PUBLIC SHARE TERMS"
    assert exported["customer_note"] == "PUBLIC SHARE NOTE"
    assert exported["reference"] == "PO-PUBLIC-55"

    imported = await client.post(
        "/docs/import-bundle",
        json=bundle,
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert imported.status_code == 302, imported.text
    received = (await client.get(imported.headers["location"], headers=_h(tok))).json()["document"]
    assert received["terms_text"] == "PUBLIC SHARE TERMS"
    assert received["customer_note"] == "PUBLIC SHARE NOTE"
    assert received["reference"] == "PO-PUBLIC-55"
    assert not received.get("notes")


def test_legacy_bundle_terms_are_canonicalized_at_public_boundary():
    from celerp_docs.routes_share import _MAX_NOTES, _MAX_STR, _public_bundle_doc

    legacy = "L" * (_MAX_STR + 50)
    public = _public_bundle_doc({
        "doc_type": "invoice",
        "terms": legacy,
        "line_items": [],
    })
    assert "terms" not in public
    assert public["terms_text"] == legacy
    assert len(public["terms_text"]) <= _MAX_NOTES


@pytest.mark.asyncio
async def test_import_legacy_bundle_terms_stores_only_canonical_field(client: AsyncClient):
    tok = await _token(client)
    bundle = {
        "version": 1,
        "doc": {
            "doc_type": "invoice",
            "currency": "USD",
            "terms": "Legacy imported customer terms.",
            "line_items": [],
        },
    }
    imported = await client.post(
        "/docs/import-bundle",
        json=bundle,
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert imported.status_code == 302, imported.text
    received = (await client.get(imported.headers["location"], headers=_h(tok))).json()["document"]
    assert received["terms_text"] == "Legacy imported customer terms."
    assert "terms" not in received


@pytest.mark.asyncio
async def test_share_preserves_explicit_blank_seller_identity(client: AsyncClient):
    """A stored blank is an explicit document override, not a request to inject
    the company's current live identity into an old/shared document."""
    tok = await _token(client)
    created = await client.post("/docs", json={
        **_doc_payload(),
        "company_name": "",
    }, headers=_h(tok))
    assert created.status_code == 200, created.text
    entity_id = created.json()["id"]
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    view = await client.get(f"/share/{token}")
    assert view.status_code == 200
    assert 'class="dp-company-name">ShareCo<' not in view.text

    downloaded = await client.get(f"/share/{token}/bundle")
    assert downloaded.status_code == 200
    assert downloaded.json()["doc"]["company_name"] == ""


@pytest.mark.asyncio
async def test_bundle_download_has_cors_header(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}/bundle")
    assert r.headers.get("access-control-allow-origin") == "*"


@pytest.mark.asyncio
async def test_bundle_download_invalid_token_404(client: AsyncClient):
    r = await client.get("/share/invalid-token-xyz/bundle")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_share_view_has_cors_header(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert r.headers.get("access-control-allow-origin") == "*"


@pytest.mark.asyncio
async def test_bundle_download_sets_filename(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}/bundle")
    cd = r.headers.get("content-disposition", "")
    assert ".celerp" in cd



# ---------------------------------------------------------------------------
# Lists share
# ---------------------------------------------------------------------------

async def _create_list(client: AsyncClient, tok: str) -> str:
    r = await client.post(
        "/lists",
        json={
            "list_type": "quote",
            "contact_name": "Bob's Shop",
            "line_items": [
                {"name": "Diamond Ring", "sku": "DIA-001", "quantity": 1, "unit_price": 50000.0, "line_total": 50000.0}
            ],
            "subtotal": 50000.0,
            "total": 50000.0,
            "currency": "THB",
        },
        headers=_h(tok),
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_list_share_link_created(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_list(client, tok)
    r = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 200
    data = r.json()
    assert "token" in data
    assert "url" in data


@pytest.mark.asyncio
async def test_list_public_view_renders_html(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_list(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    body = r.text
    assert "Bob's Shop" in body
    assert "DIA-001" in body


@pytest.mark.asyncio
async def test_list_public_view_has_quiet_import_link(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_list(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}")
    assert "Import into Celerp" in r.text
    assert "Powered by Celerp" in r.text
    assert "btn-accept" not in r.text


@pytest.mark.asyncio
async def test_list_bundle_download(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_list(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    r = await client.get(f"/share/{token}/bundle")
    assert r.status_code == 200
    bundle = r.json()
    assert bundle["version"] == 1
    assert bundle["doc"].get("contact_name") == "Bob's Shop"


@pytest.mark.asyncio
async def test_list_share_resolves_live_contact_when_snapshot_name_is_absent(client: AsyncClient):
    """A List linked only by contact_id still renders the customer on its public share."""
    tok = await _token(client)
    contact = await client.post(
        "/crm/contacts",
        json={"name": "Live List Customer", "contact_type": "customer"},
        headers=_h(tok),
    )
    assert contact.status_code == 200, contact.text
    contact_id = contact.json()["id"]

    created = await client.post(
        "/lists",
        json={
            "list_type": "quote",
            "contact_id": contact_id,
            "line_items": [],
            "currency": "THB",
        },
        headers=_h(tok),
    )
    assert created.status_code == 200, created.text
    list_id = created.json()["id"]
    token = (await client.post(f"/docs/{list_id}/share", headers=_h(tok))).json()["token"]

    view = await client.get(f"/share/{token}")
    assert view.status_code == 200
    assert "Live List Customer" in view.text

    bundle = await client.get(f"/share/{token}/bundle")
    assert bundle.status_code == 200
    assert bundle.json()["doc"]["contact_name"] == "Live List Customer"


@pytest.mark.asyncio
async def test_list_share_preserves_explicit_blank_contact_name(client: AsyncClient):
    """An explicit List customer-name blank remains an output override."""
    tok = await _token(client)
    contact = await client.post(
        "/crm/contacts",
        json={"name": "Hidden Live List Customer", "contact_type": "customer"},
        headers=_h(tok),
    )
    assert contact.status_code == 200, contact.text
    contact_id = contact.json()["id"]

    created = await client.post(
        "/lists",
        json={
            "list_type": "quote",
            "contact_id": contact_id,
            "line_items": [],
            "currency": "THB",
        },
        headers=_h(tok),
    )
    assert created.status_code == 200, created.text
    list_id = created.json()["id"]
    blanked = await client.patch(
        f"/lists/{list_id}",
        json={"fields_changed": {"contact_name": {"old": "Hidden Live List Customer", "new": ""}}},
        headers=_h(tok),
    )
    assert blanked.status_code == 200, blanked.text
    token = (await client.post(f"/docs/{list_id}/share", headers=_h(tok))).json()["token"]

    view = await client.get(f"/share/{token}")
    assert view.status_code == 200
    assert "Hidden Live List Customer" not in view.text

    bundle = await client.get(f"/share/{token}/bundle")
    assert bundle.status_code == 200
    assert bundle.json()["doc"]["contact_name"] == ""


# ---------------------------------------------------------------------------
# Bundle import endpoint (POST /docs/import-bundle)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_import_bundle_json_body(client: AsyncClient):
    """POST /docs/import-bundle with JSON body files the document in Received."""
    tok = await _token(client)
    bundle = {
        "version": 1,
        "doc": {
            "doc_type": "invoice",
            "ref_id": "EXT-001",
            "currency": "USD",
            "contact_name": "Sender Corp",
            "total": 2500.0,
            "status": "open",
            "line_items": [{"description": "Consulting", "quantity": 1, "unit_price": 2500.0}],
        },
        "exported_at": "2026-03-01T00:00:00+00:00",
    }
    r = await client.post(
        "/docs/import-bundle",
        json=bundle,
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith("/docs/received/rcv:")

    r2 = await client.get(location, headers=_h(tok))
    assert r2.status_code == 200
    received = r2.json()
    assert received["sender_doc_number"] == "EXT-001"
    assert received["document"]["contact_name"] == "Sender Corp"


@pytest.mark.asyncio
async def test_import_bundle_missing_doc_returns_422(client: AsyncClient):
    tok = await _token(client)
    r = await client.post(
        "/docs/import-bundle",
        json={"version": 1},
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_import_bundle_invalid_json_returns_422(client: AsyncClient):
    tok = await _token(client)
    r = await client.post(
        "/docs/import-bundle",
        content=b"not json",
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_import_bundle_requires_auth(client: AsyncClient):
    bundle = {"version": 1, "doc": {"doc_type": "invoice", "total": 100.0}}
    r = await client.post("/docs/import-bundle", json=bundle, follow_redirects=False)
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_import_bundle_never_becomes_our_document(client: AsyncClient):
    """Whatever status the sender's copy has, an import is not one of our
    documents: it is kept in Received, carries no payment state, and no
    document of ours exists for it."""
    tok = await _token(client)
    bundle = {
        "version": 1,
        "doc": {"doc_type": "invoice", "currency": "USD", "ref_id": "EXT-002", "total": 500.0, "status": "paid"},
    }
    r = await client.post(
        "/docs/import-bundle",
        json=bundle,
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    received = (await client.get(r.headers["location"], headers=_h(tok))).json()
    assert "status" not in received["document"]
    assert "amount_paid" not in received["document"]
    docs = (await client.get("/docs", headers=_h(tok))).json()
    rows = docs.get("items", docs) if isinstance(docs, dict) else docs
    assert not [d for d in rows if d.get("ref_id") == "EXT-002"]


# ---------------------------------------------------------------------------
# Import hardening: untrusted-bundle handling
# ---------------------------------------------------------------------------

async def _import(client: AsyncClient, tok: str, doc: dict):
    return await client.post(
        "/docs/import-bundle",
        json={"version": 1, "doc": doc},
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )


@pytest.mark.asyncio
async def test_import_recomputes_total_and_drops_unknown_fields(client: AsyncClient):
    tok = await _token(client)
    r = await _import(client, tok, {
        "doc_type": "invoice",
        "currency": "USD",
        "total": 0.01,                 # tampered
        "subtotal": 0.01,
        "injected_field": "x",
        "amount_paid": 999.0,
        "line_items": [{"description": "Widget", "quantity": 2, "unit_price": 500.0, "line_total": 0.01}],
    })
    assert r.status_code == 302
    doc = (await client.get(r.headers["location"], headers=_h(tok))).json()["document"]
    assert doc["total"] == 1000.0           # recomputed from qty*price, not trusted
    assert doc["subtotal"] == 1000.0
    assert "amount_paid" not in doc
    assert "injected_field" not in doc


_VAT_7 = {"code": "VAT", "rate": 7.0, "amount": 7.0, "order": 0, "is_compound": False, "label": ""}


# A Levy 5% an older version stored as plain text, or with a rate that is not a number.
_LEVIES = ["Levy 5%", {"code": "Levy 5%", "rate": "five", "amount": 5.0}]


@pytest.mark.parametrize("levy", _LEVIES)
@pytest.mark.parametrize("where", ["doc_taxes", "taxes"])
def test_a_shared_document_carries_a_tax_it_cannot_read_as_its_text(where, levy):
    """A levy the totals cannot be computed from leaves in the bundle as its text, never dropped
    or charged at another rate, so the recipient is told about it instead of receiving totals
    without it."""
    from celerp_docs.routes_share import _public_bundle_doc

    line = {"description": "S", "quantity": 1, "unit_price": 100.0}
    doc = {"doc_type": "invoice", "currency": "USD", "line_items": [line]}
    (doc if where == "doc_taxes" else line)[where] = [_VAT_7, levy]
    public = _public_bundle_doc(doc)
    held = public["doc_taxes"] if where == "doc_taxes" else public["line_items"][0]["taxes"]
    assert held == [_VAT_7, "Levy 5%"]


@pytest.mark.asyncio
@pytest.mark.parametrize("levy", _LEVIES)
@pytest.mark.parametrize("where", ["doc_taxes", "taxes"])
async def test_import_refuses_a_tax_it_cannot_read_naming_it(client: AsyncClient, where, levy):
    tok = await _token(client)
    line = {"description": "S", "quantity": 1, "unit_price": 100.0}
    doc = {"doc_type": "invoice", "currency": "USD", "line_items": [line]}
    (doc if where == "doc_taxes" else line)[where] = [_VAT_7, levy]
    r = await _import(client, tok, doc)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("documents.err_tax_unreadable_shared", tax="Levy 5%")


@pytest.mark.asyncio
@pytest.mark.parametrize("figure", [1e30, 1e300, -1e30])
@pytest.mark.parametrize("where", ["doc_taxes", "taxes", "unit_price"])
async def test_import_refuses_a_figure_past_any_real_amount(client: AsyncClient, where, figure):
    """A bundle figure past the money limit is refused as an invalid number, never a server error."""
    tok = await _token(client)
    line = {"description": "S", "quantity": 1, "unit_price": 100.0}
    doc = {"doc_type": "invoice", "currency": "USD", "line_items": [line]}
    if where == "unit_price":
        line["unit_price"] = figure
    else:
        (doc if where == "doc_taxes" else line)[where] = [{**_VAT_7, "rate": figure}]
    r = await _import(client, tok, doc)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("documents.err_share_bad_number")


_HALF_10 ={"code": "Half10", "rate": 10.0, "amount": 5.0, "order": 0, "is_compound": False, "label": "",
            "base_fraction": 0.5}


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["doc_taxes", "taxes"])
async def test_a_shared_tax_on_part_of_the_amount_arrives_on_that_part(client: AsyncClient, where):
    """A tax that applies to half the amount leaves in the bundle with its share and is received
    at its rate on that share (5.00 on 100.00 at 10%), never on the whole amount."""
    from celerp_docs.routes_share import _public_bundle_doc

    line = {"description": "S", "quantity": 1, "unit_price": 100.0}
    doc = {"doc_type": "invoice", "currency": "USD", "line_items": [line]}
    (doc if where == "doc_taxes" else line)[where] = [_HALF_10]
    public = _public_bundle_doc(doc)
    held = public["doc_taxes"] if where == "doc_taxes" else public["line_items"][0]["taxes"]
    assert held == [_HALF_10]
    tok = await _token(client)
    r = await _import(client, tok, doc)
    assert r.status_code == 302, r.text
    received = (await client.get(r.headers["location"], headers=_h(tok))).json()["document"]
    assert (received["tax"], received["total"]) == (5.0, 105.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("share", [0, -0.5, 1.5])
async def test_a_shared_tax_whose_share_is_not_part_of_the_amount_is_refused_by_name(client: AsyncClient, share):
    """A share outside (0, 1] is not a tax a total can be computed from: it leaves as its text and
    the import is refused naming it, never computed on another share."""
    from celerp_docs.routes_share import _public_bundle_doc

    line = {"description": "S", "quantity": 1, "unit_price": 100.0, "taxes": [{**_HALF_10, "base_fraction": share}]}
    doc = {"doc_type": "invoice", "currency": "USD", "line_items": [line]}
    assert _public_bundle_doc(doc)["line_items"][0]["taxes"] == ["Half10"]
    tok = await _token(client)
    r = await _import(client, tok, doc)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("documents.err_tax_unreadable_shared", tax="Half10")


@pytest.mark.asyncio
async def test_a_shared_line_whose_tax_is_still_to_set_arrives_still_to_set(client: AsyncClient):
    """A line whose tax the sender has not chosen yet ("--") is not received as a line taxed at
    nothing: the recipient chooses its tax too."""
    from celerp_docs.routes_share import _public_bundle_doc

    doc = {"doc_type": "invoice", "currency": "USD",
           "line_items": [{"description": "S", "quantity": 1, "unit_price": 100.0, "taxes": None},
                          {"description": "T", "quantity": 1, "unit_price": 50.0, "taxes": [_VAT_7]}]}
    assert [line.get("taxes", "absent") for line in _public_bundle_doc(doc)["line_items"]] == [None, [_VAT_7]]
    tok = await _token(client)
    r = await _import(client, tok, doc)
    assert r.status_code == 302, r.text
    received = (await client.get(r.headers["location"], headers=_h(tok))).json()["document"]
    assert [line.get("taxes", "absent") for line in received["line_items"]][0] is None
    assert (received["tax"], received["total"]) == (3.5, 153.5)


@pytest.mark.asyncio
async def test_import_rejects_unsupported_doc_type(client: AsyncClient):
    tok = await _token(client)
    r = await _import(client, tok, {"doc_type": "totally_unknown", "currency": "USD", "total": 100.0})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_import_rejects_too_many_line_items(client: AsyncClient):
    tok = await _token(client)
    r = await _import(client, tok, {
        "doc_type": "invoice",
        "currency": "USD",
        "line_items": [{"description": "x", "quantity": 1, "unit_price": 1} for _ in range(1001)],
    })
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_import_rejects_oversized_json_body(client: AsyncClient):
    tok = await _token(client)
    big = {"version": 1, "doc": {"doc_type": "invoice", "notes": "A" * 1_100_000}}
    import json as _json
    r = await client.post(
        "/docs/import-bundle",
        content=_json.dumps(big).encode(),
        headers={**_h(tok), "Content-Type": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 413


def _detail_xml(doc: dict, **kw) -> str:
    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_detail
    return to_xml(_doc_detail(doc, **kw))


def _invoice(status: str = "draft", doc_type: str = "invoice") -> dict:
    return {
        "entity_id": "doc:x1", "id": "doc:x1", "doc_type": doc_type, "status": status,
        "currency": "USD", "total": 100.0,
        "line_items": [{"description": "W", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}],
    }


def test_doc_detail_shows_share_button_only_when_share_enabled():
    """Share appears only when the cloud gives a reachable public URL (share_enabled),
    NOT merely when the tunnel is 'connected' — the link is served at that URL."""
    on = _detail_xml(_invoice(), share_enabled=True)
    assert "share-modal-doc-x1" in on
    assert "/docs/doc:x1/share" in on

    assert "share-modal-doc-x1" not in _detail_xml(_invoice(), share_enabled=False)


def test_share_hidden_when_connected_but_no_public_url():
    """The bug this guards: connected tunnel but nothing to mint a link with yet
    (share_enabled False, e.g. tos_required / mid-activation) must NOT show a Share
    button that would copy a dead link."""
    xml = _detail_xml(_invoice(), share_enabled=False)
    assert "share-modal-doc-x1" not in xml


@pytest.mark.parametrize("doc_type", sorted(SHAREABLE_DOC_TYPES))
def test_every_importable_type_is_shareable(doc_type):
    """Share is offered on exactly the types the other side can import,
    purchase orders and consignments in included."""
    xml = _detail_xml(_invoice(status="sent", doc_type=doc_type), share_enabled=True)
    assert "share-modal-doc-x1" in xml


@pytest.mark.parametrize("doc_type", ["shipping_doc", "production_order"])
def test_types_the_other_side_cannot_import_are_not_shareable(doc_type):
    xml = _detail_xml(_invoice(status="sent", doc_type=doc_type), share_enabled=True)
    assert "share-modal-doc-x1" not in xml


def test_paid_invoice_is_still_shareable():
    """Share isn't gated on send-status: a paid invoice can be shared as a receipt."""
    assert "share-modal-doc-x1" in _detail_xml(_invoice(status="paid"), share_enabled=True)


def _memo(status: str) -> dict:
    return {
        "entity_id": "doc:m1", "id": "doc:m1", "doc_type": "memo", "status": status,
        "currency": "USD", "total": 100.0,
        "line_items": [{"description": "W", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}],
    }


def test_closed_memo_hides_void():
    """A closed memo's action bar offers Reopen and hides the Void control, whose API
    always rejects a closed memo. A live memo still shows Void, so the guard is specific
    to the closed terminal state, not a blanket removal."""
    closed = _detail_xml(_memo("closed"))
    assert "/action/reopen" in closed, "a closed memo must still offer Reopen"
    assert "/action/void" not in closed, (
        "a closed memo must not show a Void control the API always rejects")
    # The other terminal-inappropriate actions are already hidden on a closed memo.
    for gone in ("/action/send", "/action/finalize", "/action/revert"):
        assert gone not in closed, f"a closed memo must not offer {gone}"

    # A live (sent) memo still shows Void: the hide is specific to 'closed'.
    assert "/action/void" in _detail_xml(_memo("sent")), "a live memo must still show Void"


def test_print_view_escapes_injected_html():
    """Document strings must be HTML-escaped by the shared renderer (it serves
    both the Print button and the public share view), so an imported doc can't
    smuggle markup into either surface."""
    from celerp.output.doc_print import render_doc_print_html

    html = render_doc_print_html({
        "doc_type": "invoice",
        "doc_number": "<script>alert(1)</script>",
        "contact_name": "<img src=x onerror=alert(2)>",
        "currency": "USD",
        "total": 10.0,
        "line_items": [{"description": "<b>bad</b>", "quantity": 1, "unit_price": 10.0}],
    })
    assert "<script>alert(1)</script>" not in html
    assert "<img src=x onerror=alert(2)>" not in html
    assert "&lt;script&gt;" in html


@pytest.mark.asyncio
async def test_import_link_rejects_non_https(client: AsyncClient):
    tok = await _token(client)
    r = await client.post("/docs/import-link", params={"link": "http://evil.example.com/share/abc"}, headers=_h(tok))
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_import_link_rejects_private_and_metadata_hosts(client: AsyncClient):
    tok = await _token(client)
    for host in ("https://127.0.0.1", "https://10.0.0.1", "https://169.254.169.254", "https://192.168.1.1"):
        r = await client.post("/docs/import-link", params={"link": f"{host}/share/abc"}, headers=_h(tok))
        assert r.status_code == 400, host


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [
    "https://shop.example.com",
    "https://shop.example.com/share/abc?x=1",
    "https://shop.example.com/share/abc#top",
])
async def test_import_link_rejects_links_without_a_share_page(client: AsyncClient, link):
    tok = await _token(client)
    r = await client.post("/docs/import-link", params={"link": link}, headers=_h(tok))
    assert r.status_code == 400


def _bundle_response(doc: dict):
    from unittest.mock import MagicMock

    return MagicMock(status_code=200, content=json.dumps({"version": 1, "doc": doc}).encode(), headers={})


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [
    "https://shop.example.com/share/abc123",
    "https://share.celerp.com/eyJTWU5USEVUSUMtbGluayJ9",
])
async def test_import_link_fetches_the_bundle_next_to_the_share_page(client: AsyncClient, link):
    """Every share link form, the free-tier one included, imports from <link>/bundle."""
    from unittest.mock import AsyncMock, patch

    tok = await _token(client)
    fetch = AsyncMock(return_value=_bundle_response({"doc_type": "invoice", "currency": "USD", "ref_id": "EXT-9", "total": 5.0}))
    with patch("celerp_docs.routes_share.validate_public_base_url", new=AsyncMock(return_value=link)), \
         patch("celerp.services.outbound_url.fetch_public_bytes", new=fetch):
        r = await client.post("/docs/import-link", params={"link": link}, headers=_h(tok), follow_redirects=False)
        again = await client.post("/docs/import-link", params={"link": link}, headers=_h(tok), follow_redirects=False)

    assert fetch.await_args.args[0] == f"{link}/bundle"
    assert r.status_code == 302 and r.headers["location"].startswith("/docs/received/rcv:")
    assert again.headers["location"] == r.headers["location"]


@pytest.mark.asyncio
async def test_import_bundle_file_again_opens_the_same_doc(client: AsyncClient):
    """Uploading the same .celerp file twice does not create a second received doc."""
    tok = await _token(client)
    content = json.dumps({"version": 1, "doc": {"doc_type": "invoice", "currency": "USD", "ref_id": "EXT-7", "total": 7.0}}).encode()
    locations = []
    for _ in range(2):
        r = await client.post(
            "/docs/import-bundle",
            files={"bundle": ("EXT-7.celerp", content, "application/json")},
            headers=_h(tok),
            follow_redirects=False,
        )
        assert r.status_code == 302
        locations.append(r.headers["location"])
    assert locations[0] == locations[1]

    other = json.dumps({"version": 1, "doc": {"doc_type": "invoice", "currency": "USD", "ref_id": "EXT-8", "total": 8.0}}).encode()
    r = await client.post(
        "/docs/import-bundle",
        files={"bundle": ("EXT-8.celerp", other, "application/json")},
        headers=_h(tok),
        follow_redirects=False,
    )
    assert r.headers["location"] != locations[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("field, status", [("bundle", 302), ("other", 422)])
async def test_import_bundle_file_upload_is_closed(client: AsyncClient, monkeypatch, field, status):
    """Every uploaded file is closed when the request ends, whether the bundle is
    imported or refused, so no temporary file is left open."""
    from starlette.datastructures import UploadFile

    uploads: list = []
    original_init = UploadFile.__init__

    def _init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        uploads.append(self)

    monkeypatch.setattr(UploadFile, "__init__", _init)
    tok = await _token(client)
    content = json.dumps({"version": 1, "doc": {"doc_type": "invoice", "currency": "USD", "total": 3.0}}).encode()
    r = await client.post(
        "/docs/import-bundle",
        files={field: ("EXT-9.celerp", content, "application/json")},
        headers=_h(tok),
        follow_redirects=False,
    )
    assert r.status_code == status
    assert len(uploads) == 1
    assert uploads[0].file.closed


# ---------------------------------------------------------------------------
# Send email carries a view link when cloud-connected
# ---------------------------------------------------------------------------

async def _capture_send(monkeypatch):
    import asyncio
    captured: dict = {}
    done = asyncio.Event()

    async def _fake(to, subject, body_html, body_text="", **kw):
        captured.update(to=to, subject=subject, html=body_html, text=body_text, **kw)
        done.set()
        return EmailResult(True, "test transport")

    monkeypatch.setattr("celerp.services.email.send_email", _fake)
    return captured, done


@pytest.mark.asyncio
async def test_send_email_includes_view_link_when_cloud_connected(client: AsyncClient, monkeypatch):
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "https://acme.celerp.com")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]
    assert f"https://acme.celerp.com/share/{token}" in captured["html"]
    assert f"https://acme.celerp.com/share/{token}" in captured["text"]


@pytest.mark.asyncio
async def test_send_uses_custom_subject_message_and_formatted_amount(client: AsyncClient, monkeypatch):
    """The sender's subject and message reach the email verbatim (they used to
    be discarded), and the amount is at currency precision."""
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "https://acme.celerp.com")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)  # total 1070.0, THB
    r = await client.post(f"/docs/{entity_id}/send", headers=_h(tok), json={
        "sent_to": "cust@shop.example", "subject": "Your order is ready",
        "message": "Thanks for your business, please see attached.",
    })
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    assert captured["subject"] == "Your order is ready"
    assert "Thanks for your business, please see attached." in captured["html"]
    assert "THB 1,070.00" in captured["html"]
    assert "THB 1070.0" not in captured["html"]  # no naked float


@pytest.mark.asyncio
async def test_send_sets_reply_to_so_recipients_can_reply(client: AsyncClient, monkeypatch):
    """Mail is from noreply@, so a Reply-To (the sender's address) must be set
    or a customer's reply would bounce."""
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "https://acme.celerp.com")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)  # registers admin share@test.example
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    # Falls back to the sending user's address when no company email is set.
    assert captured.get("reply_to") == "share@test.example"
    # The sending business is passed for the "{company} via Celerp" From name.
    assert captured.get("from_name") == "ShareCo"


@pytest.mark.asyncio
async def test_send_always_shares_with_30_day_window(client: AsyncClient, monkeypatch):
    """Emailing a document always shares it (no opt-out) and gives the link a
    fresh 30-day expiry, so the recipient's view link is guaranteed live."""
    from datetime import datetime, timezone
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "https://acme.celerp.com")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", headers=_h(tok), json={"sent_to": "cust@shop.example"})
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    assert "/share/" in captured["html"]
    # The doc is now live, expiring ~30 days out.
    status = (await client.get(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert status["active"] is True
    days_left = (datetime.fromisoformat(status["expires_at"]).date()
                 - datetime.now(timezone.utc).date()).days
    assert 29 <= days_left <= 30


@pytest.mark.asyncio
async def test_share_state_endpoint_is_read_only(client: AsyncClient):
    """GET /share/state reports active state without minting a token, so
    merely viewing a document never creates share rows."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)

    state = (await client.get(f"/docs/{entity_id}/share/state", headers=_h(tok))).json()
    assert state == {"active": False}
    # No token was minted: the modal endpoint would report shared=False still
    # unless *it* mints. Prove the state endpoint alone didn't activate anything.
    assert (await client.get(f"/docs/{entity_id}/share/state", headers=_h(tok))).json()["active"] is False

    # After a real share, the light goes green.
    await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert (await client.get(f"/docs/{entity_id}/share/state", headers=_h(tok))).json()["active"] is True


async def _capture_receipt(monkeypatch, ok: bool, detail: str):
    """Patch the transport + notification service; return captured call + event."""
    import asyncio
    calls: dict = {}
    done = asyncio.Event()

    async def _fake_send(*a, **kw):
        return EmailResult(ok, detail)

    async def _fake_create(session, company_id, category, title, body, **kw):
        calls.update(company_id=company_id, category=category, title=title, body=body, **kw)
        done.set()

    monkeypatch.setattr("celerp.services.email.send_email", _fake_send)
    monkeypatch.setattr("celerp.notifications.service.create", _fake_create)
    return calls, done


@pytest.mark.asyncio
async def test_send_doc_success_creates_bell_notification(client: AsyncClient, monkeypatch):
    """A verified delivery drops an 'Email delivered to <addr>' notification
    (the bell badge counts unread rows, so this is what lights it up)."""
    import asyncio
    calls, done = await _capture_receipt(monkeypatch, True, "delivered via Celerp relay")

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    await asyncio.wait_for(done.wait(), timeout=2)
    assert calls["category"] == "email"
    assert calls["title"] == "Email delivered to cust@shop.example"
    assert "cust@shop.example" in calls["body"]
    assert calls["priority"] == "low"
    assert calls["action_url"] == f"/docs/{entity_id}"


@pytest.mark.asyncio
async def test_send_doc_failure_creates_failure_notification(client: AsyncClient, monkeypatch):
    """A refused send (e.g. relay quota) surfaces the reason in a high-priority
    notification instead of vanishing silently."""
    import asyncio
    calls, done = await _capture_receipt(monkeypatch, False, "Monthly email quota (500) reached. Upgrade your plan for more.")

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    await asyncio.wait_for(done.wait(), timeout=2)
    assert calls["title"] == "Email to cust@shop.example failed"
    assert "quota" in calls["body"]
    assert calls["priority"] == "high"


@pytest.mark.asyncio
async def test_a_send_still_in_flight_is_held_until_it_ends(client: AsyncClient, monkeypatch):
    """The delivery and its receipt run after the response, held as a background task so it
    cannot be collected halfway, and shutdown or a test teardown can wait for it to finish."""
    import asyncio
    from celerp.services import background
    release = asyncio.Event()

    async def _slow_send(*a, **kw):
        await release.wait()
        return EmailResult(True, "delivered")

    monkeypatch.setattr("celerp.services.email.send_email", _slow_send)
    before = set(background._BG_TASKS)
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200
    in_flight = background._BG_TASKS - before
    assert len(in_flight) == 1
    release.set()
    await asyncio.gather(*in_flight)


@pytest.mark.asyncio
async def test_send_email_no_link_when_not_cloud_connected(client: AsyncClient, monkeypatch):
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    assert "/share/" not in captured["html"]


# ---------------------------------------------------------------------------
# Share status + expiry
# ---------------------------------------------------------------------------

async def _expire_token(session, token: str) -> None:
    """Force a token's expiry into the past directly in the DB."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update
    from celerp.models.share import DocShareToken
    await session.execute(
        update(DocShareToken)
        .where(DocShareToken.token == token)
        .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
    )
    await session.commit()


@pytest.mark.asyncio
async def test_share_status_lifecycle(client: AsyncClient):
    """First GET mints the stable link deactivated; Share activates it, Revoke
    deactivates it - same token throughout."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)

    r = await client.get(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 200
    first = r.json()
    assert first["active"] is False and first["revoked"] is True
    assert len(first["token"]) == 12
    # A deactivated link does not resolve publicly
    assert (await client.get(f"/share/{first['token']}")).status_code == 404

    created = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert created["active"] is True and created["revoked"] is False
    assert created["token"] == first["token"]

    status = (await client.get(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert status["active"] is True and status["token"] == first["token"]

    revoked = (await client.delete(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert revoked["active"] is False and revoked["revoked"] is True
    assert revoked["token"] == first["token"]


@pytest.mark.asyncio
async def test_a_viewer_sees_the_status_light_but_gets_no_share_link(client: AsyncClient, session):
    """The share link is a credential: a role without edit_documents reads only whether
    the document is shared, and opening the Share panel or sharing is refused and mints
    nothing."""
    import uuid
    from sqlalchemy import func, select
    from celerp.models.accounting import UserCompany
    from celerp.models.company import Company, User
    from celerp.models.share import DocShareToken
    from test_helpers import make_authed_token
    entity_id = await _create_doc(client, await _token(client))
    company_id = await session.scalar(select(Company.id).where(Company.name == "ShareCo"))
    uid = uuid.uuid4()
    session.add(User(id=uid, email="viewer@test.example", name="Viewer", auth_hash="x", is_active=True))
    await session.flush()
    session.add(UserCompany(user_id=uid, company_id=company_id, role="viewer", is_active=True))
    await session.commit()
    viewer = _h(await make_authed_token(session, str(uid), str(company_id), "viewer"))

    r = await client.get(f"/docs/{entity_id}/share/state", headers=viewer)
    assert (r.status_code, r.json()) == (200, {"active": False})
    assert (await client.get(f"/docs/{entity_id}/share", headers=viewer)).status_code == 403
    assert (await client.post(f"/docs/{entity_id}/share", headers=viewer)).status_code == 403
    assert await session.scalar(select(func.count()).select_from(DocShareToken)
                                .where(DocShareToken.entity_id == entity_id)) == 0


@pytest.mark.asyncio
async def test_share_status_unknown_doc_404s(client: AsyncClient):
    tok = await _token(client)
    r = await client.get("/docs/nonexistent-doc-id/share", headers=_h(tok))
    assert r.status_code == 404


def test_share_active_rule():
    """The single rule every public endpoint gates on: revoked wins over
    everything; otherwise the link lives strictly until its expiry instant."""
    from datetime import datetime, timedelta, timezone
    from celerp.models.share import DocShareToken
    from celerp_docs.routes_share import _share_active

    now = datetime.now(timezone.utc)
    row = lambda **kw: DocShareToken(token="t", entity_id="doc:x", **kw)

    assert _share_active(row(revoked_at=None, expires_at=None)) is True
    assert _share_active(row(revoked_at=None, expires_at=now + timedelta(days=1))) is True
    assert _share_active(row(revoked_at=None, expires_at=now - timedelta(seconds=1))) is False
    # Exactly at the expiry instant the link is already off (strict >)
    assert _share_active(row(revoked_at=None, expires_at=now)) is False
    # Revoked beats a future expiry
    assert _share_active(row(revoked_at=now, expires_at=now + timedelta(days=365))) is False


@pytest.mark.asyncio
async def test_share_expiry_validation(client: AsyncClient):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    for bad in ("not-a-date", "2026-02-30", "2099-12-31T10:00:00", "2000-01-01"):
        r = await client.post(f"/docs/{entity_id}/share",
                              json={"expires_at": bad}, headers=_h(tok))
        assert r.status_code == 422, f"{bad!r} should be rejected"
    # Nothing above may have activated the link
    status = (await client.get(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert status["active"] is False


@pytest.mark.asyncio
async def test_share_expiring_today_is_live_through_end_of_day(client: AsyncClient):
    """The chosen date is inclusive: the link works until end of that day UTC."""
    from datetime import datetime, timezone
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    today = datetime.now(timezone.utc).date().isoformat()
    created = (await client.post(f"/docs/{entity_id}/share",
                                 json={"expires_at": today}, headers=_h(tok))).json()
    assert created["active"] is True
    assert created["expires_at"] == today
    assert (await client.get(f"/share/{created['token']}")).status_code == 200


@pytest.mark.asyncio
async def test_share_expiry_set_and_cleared(client: AsyncClient):
    """A future expiry is stored; sharing again without one clears it."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    created = (await client.post(f"/docs/{entity_id}/share",
                                 json={"expires_at": "2099-12-31"}, headers=_h(tok))).json()
    assert created["expires_at"] == "2099-12-31"
    assert created["active"] is True

    cleared = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert cleared["expires_at"] is None
    assert cleared["token"] == created["token"]


@pytest.mark.asyncio
async def test_expired_link_is_dead_everywhere(client: AsyncClient, session):
    """An expired token 404s on the public view and bundle download, and the
    status endpoint reports shared-but-inactive."""
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]
    assert (await client.get(f"/share/{token}")).status_code == 200

    await _expire_token(session, token)

    assert (await client.get(f"/share/{token}")).status_code == 404
    assert (await client.get(f"/share/{token}/bundle")).status_code == 404
    status = (await client.get(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert status["active"] is False and status["expired"] is True


@pytest.mark.asyncio
async def test_share_again_reactivates_expired_link(client: AsyncClient, session):
    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]
    await _expire_token(session, token)
    assert (await client.get(f"/share/{token}")).status_code == 404

    reshared = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()
    assert reshared["token"] == token
    assert reshared["active"] is True
    assert (await client.get(f"/share/{token}")).status_code == 200


@pytest.mark.asyncio
async def test_send_reactivates_an_expired_share_link(client: AsyncClient, session, monkeypatch):
    """Sending re-shares for a fresh 30-day window, so a previously expired
    link is revived and included rather than left dead."""
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "https://acme.celerp.com")
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]
    await _expire_token(session, token)
    assert (await client.get(f"/share/{token}")).status_code == 404  # dead before send

    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    assert f"/share/{token}" in captured["html"]
    assert (await client.get(f"/share/{token}")).status_code == 200  # revived


# ---------------------------------------------------------------------------
# Free-tier share URL: minted through the relay, no paid public_url (3.2)
# ---------------------------------------------------------------------------

_FREE_SHARE_URL = "https://share.celerp.com/eyJTVFVCLWVudmVsb3Bl"


async def _company_id_for(session, entity_id: str):
    from sqlalchemy import select
    from celerp.models.projections import Projection
    row = (await session.execute(
        select(Projection).where(Projection.entity_id == entity_id))).scalars().first()
    return row.company_id


def _stub_free_mint(monkeypatch):
    """A free relay-bound instance: no paid public_url, mint returns a
    share.celerp.com envelope, and the lazy tunnel trigger is a no-op."""
    from celerp.config import settings as cfg
    monkeypatch.setattr(cfg, "celerp_public_url", "")

    async def _mint(doc_token):
        return _FREE_SHARE_URL

    monkeypatch.setattr("celerp.services.relay_share.mint_free_share_url", _mint)
    monkeypatch.setattr("celerp.gateway.ensure_running", lambda: None)


@pytest.mark.asyncio
async def test_free_user_gets_view_url_when_connected(client: AsyncClient, session, monkeypatch):
    """With no paid public_url, both public_view_url and send_view_url return the
    relay-minted share.celerp.com link rather than None."""
    _stub_free_mint(monkeypatch)
    from celerp_docs.routes_share import public_view_url, send_view_url

    assert await public_view_url("anytoken") == _FREE_SHARE_URL

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    company_id = await _company_id_for(session, entity_id)
    assert await send_view_url(session, company_id, entity_id) == _FREE_SHARE_URL


@pytest.mark.asyncio
async def test_invoice_email_has_view_button_for_free_user(client: AsyncClient, monkeypatch):
    """A free user's emailed invoice carries a real View button linking the minted
    share URL, not the amount-only fallback body."""
    _stub_free_mint(monkeypatch)
    captured, done = await _capture_send(monkeypatch)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/send", json={"sent_to": "cust@shop.example"}, headers=_h(tok))
    assert r.status_code == 200

    import asyncio
    await asyncio.wait_for(done.wait(), timeout=2)
    assert _FREE_SHARE_URL in captured["html"]
    assert "View" in captured["html"]


@pytest.mark.asyncio
async def test_gateway_connects_on_share_create(client: AsyncClient, monkeypatch):
    """Creating a share brings the lazy tunnel up through the core seam
    (routes_share -> relay_share.ensure_running -> gateway.ensure_running)."""
    from unittest.mock import MagicMock
    spy = MagicMock()
    monkeypatch.setattr("celerp.gateway.ensure_running", spy)

    tok = await _token(client)
    entity_id = await _create_doc(client, tok)
    r = await client.post(f"/docs/{entity_id}/share", headers=_h(tok))
    assert r.status_code == 200
    assert spy.called


@pytest.mark.asyncio
async def test_share_preserves_company_website(client: AsyncClient):
    tok = await _token(client)
    created = await client.post("/docs", json={
        **_doc_payload(),
        "company_website": "https://seller.example",
    }, headers=_h(tok))
    assert created.status_code == 200, created.text
    entity_id = created.json()["id"]
    token = (await client.post(f"/docs/{entity_id}/share", headers=_h(tok))).json()["token"]

    view = await client.get(f"/share/{token}")
    assert view.status_code == 200
    assert "https://seller.example" in view.text

    downloaded = await client.get(f"/share/{token}/bundle")
    assert downloaded.status_code == 200
    assert downloaded.json()["doc"]["company_website"] == "https://seller.example"
