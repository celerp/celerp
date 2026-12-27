# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Commercial-routing gates for the celerp-ai module.

Every commercial CTA the module renders (quota-exceeded topup/upgrade card, the
403 batch-upgrade body, the AI showcase price cards, the quota-status topup
link) must route its destination through the central resolver and suppress
direct Celerp pricing under partner_managed, never a direct checkout.
"""

from __future__ import annotations

import os
import secrets

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

import celerp.gateway.state as gw_state
from test_helpers import seed_member, signed_request


@pytest.fixture(autouse=True)
def _reset_commercial_context():
    gw_state._commercial_context = {}
    yield
    gw_state._commercial_context = {}


def _set_partner(support_url: str = "https://partner.example.com/support", support_email: str = ""):
    gw_state._commercial_context = {
        "commercial_mode": "partner_managed",
        "implementation": {"display_name": "Partner Co", "support_url": support_url,
                           "support_email": support_email},
        "offer": {"display_name": "Managed Plan", "retail_amount": 4900,
                  "currency": "USD"},
    }


# ── quota-exceeded card (topup + upgrade) ───────────────────────────────────

def _buy_surfaces() -> dict[str, str]:
    """Every assistant surface that sells credits or a plan."""
    from celerp_ai.ui_routes import (
        _chat_view, _plan_cards, _quota_exceeded_card, _quota_section)
    status = {"tier": "ai", "base_limit": 200, "remaining": 0, "used": 200}
    return {
        "credits used up": to_xml(_quota_exceeded_card({"limit": 200, "tier": "ai"}, lang="en")),
        "free questions used up": to_xml(_quota_exceeded_card({"limit": 30, "tier": "free"}, lang="en")),
        "plans": to_xml(_plan_cards({}, "en")),
        "quota settings": to_xml(_quota_section(status)),
        "chat header": to_xml(_chat_view(lang="en", tier="ai")),
    }


@pytest.mark.parametrize("url, email, want", [
    ("https://partner.example.com/support", "help@partner.example.com", "https://partner.example.com/support"),
    ("", "help@partner.example.com", "mailto:help@partner.example.com"),
])
def test_every_buy_control_contacts_the_partner(url, email, want):
    """A partner's customer reaches that partner, by page or by email, from every surface."""
    _set_partner(url, email)
    for name, html in _buy_surfaces().items():
        assert f'href="{want}"' in html, name
        assert "Contact partner support" in html, name
        assert "/commercial/checkout" not in html, name


def test_chat_header_sells_credits_directly():
    """celerp_direct: the header link carries its checkout and its own label from the server."""
    html = _buy_surfaces()["chat header"]
    assert "/commercial/checkout?intent=topup" in html
    assert "Buy more credits" in html


def test_ai_topup_card_direct_unchanged():
    """celerp_direct: the topup card points at the in-app commercial mint route,
    which resolves the direct topup destination and mints a handoff token at click
    (positive control)."""
    from celerp_ai.ui_routes import _quota_exceeded_card
    detail = {"instance_id": "inst-1", "limit": 100, "tier": "ai"}
    html = to_xml(_quota_exceeded_card(detail, lang="en"))
    assert "/commercial/checkout?intent=topup" in html


def test_ai_upgrade_url_not_preferred():
    """A relay-supplied detail.upgrade_url is never used; the upgrade CTA routes
    through the resolver instead."""
    from celerp_ai.ui_routes import _quota_exceeded_card
    _set_partner()
    detail = {"instance_id": "inst-1", "limit": 100, "tier": "cloud",
              "upgrade_url": "https://celerp.com/subscribe?plan=ai"}
    html = to_xml(_quota_exceeded_card(detail, lang="en"))
    assert "celerp.com/subscribe" not in html


def test_ai_quota_upgrade_label_not_price_in_partner():
    """partner mode: the upgrade CTA label carries no "$49"."""
    from celerp_ai.ui_routes import _quota_exceeded_card
    _set_partner()
    detail = {"instance_id": "inst-1", "limit": 100, "tier": "cloud"}
    html = to_xml(_quota_exceeded_card(detail, lang="en"))
    assert "$49" not in html


# ── AI showcase ─────────────────────────────────────────────────────────────

def test_ai_showcase_partner_no_direct_price():
    """partner mode: the AI showcase shows neither "$29" nor "$49"."""
    from celerp_ai.ui_routes import _showcase_view
    _set_partner()
    html = to_xml(_showcase_view(lang="en"))
    assert "$29" not in html
    assert "$49" not in html


def test_ai_showcase_direct_does_not_embed_stale_price():
    """Even direct mode leaves price display to the authoritative plan grid."""
    from celerp_ai.ui_routes import _showcase_view
    html = to_xml(_showcase_view(lang="en"))
    assert "$29" not in html
    assert "$49" not in html


def test_ai_showcase_direct_surfaces_existing_subscriber_recovery():
    """The exact #332 recovery door is visible where a paid user sees the
    locked AI showcase: direct subscribers can jump to the shared account/link
    surface instead of being offered only another purchase.
    """
    from celerp_ai.ui_routes import _showcase_view
    html = to_xml(_showcase_view(lang="en"))
    assert "Already subscribed" in html
    assert "Link by email" in html
    assert 'href="/settings/cloud"' in html


def test_ai_showcase_partner_does_not_offer_direct_email_claim():
    """Partner-managed billing must not expose the direct-Celerp claim CTA."""
    from celerp_ai.ui_routes import _showcase_view
    _set_partner()
    html = to_xml(_showcase_view(lang="en"))
    assert 'href="/settings/cloud"' not in html


# ── AI-api 401 body (celerp/modules/api.py) ─────────────────────────────────

@pytest.mark.asyncio
async def test_ai_api_401_is_transport_neutral_in_partner_mode(monkeypatch, session):
    """Missing service connection never becomes purchase advice."""
    from fastapi import HTTPException
    from celerp.modules.api import ai_query
    _set_partner()
    monkeypatch.setattr("celerp.gateway.state.get_session_token", lambda: "")
    company_id, user_id = await seed_member(session)
    async with signed_request(session, company_id, user_id):
        with pytest.raises(HTTPException) as exc:
            await ai_query(query="hi", company_id=str(company_id), session_token="", db_session=session)
    assert exc.value.status_code == 401
    detail = str(exc.value.detail)
    assert "celerp.com/subscribe" not in detail
    assert "partner.example.com" not in detail
    assert "Remote Access" in detail and "Settings >" not in detail


@pytest.mark.asyncio
async def test_ai_api_401_is_transport_neutral_in_direct_mode(monkeypatch, session):
    from fastapi import HTTPException
    from celerp.modules.api import ai_query
    monkeypatch.setattr("celerp.gateway.state.get_session_token", lambda: "")
    company_id, user_id = await seed_member(session)
    async with signed_request(session, company_id, user_id):
        with pytest.raises(HTTPException) as exc:
            await ai_query(query="hi", company_id=str(company_id), session_token="", db_session=session)
    assert exc.value.status_code == 401
    detail = str(exc.value.detail)
    assert "celerp.com/subscribe" not in detail
    assert "Remote Access" in detail and "Settings >" not in detail
