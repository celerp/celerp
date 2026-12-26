"""On a Celerp with no Connect plan (the relay's catalog answers 402, the free Celerp a
Shopify-billed store links), the Shopify card is built from the local entry, whose
`connected` is always False. A company whose store is linked is never told no store is
linked, and Cancel answers with the Shopify link card, the way to start the link again."""
import asyncio
import re
from types import SimpleNamespace

from fasthtml.common import to_xml

from ui.routes import settings_connectors as routes

SHOP = "linked-store.myshopify.com"


def _config():
    return SimpleNamespace(connector="shopify", first_sync_state="done", sync_frequency="realtime",
                           entity_directions={}, links_holding_store_values=0, webhook_ids=[])


def _screen(monkeypatch, catalog, needs_plan):
    async def fetch(*_a, **_k):
        return catalog, "", needs_plan

    async def owned(_cid):
        return [_config()]

    async def cfg(_cid, _c):
        return _config()

    async def runs(_cid):
        return {}

    async def awaiting(_cid):
        return []

    async def attention(_cid, _c):
        return []

    monkeypatch.setattr(routes, "_fetch_catalog", fetch)
    monkeypatch.setattr(routes, "_owned_connector_configs", owned)
    monkeypatch.setattr(routes, "_get_connector_config", cfg)
    monkeypatch.setattr(routes, "_get_last_runs", runs)
    monkeypatch.setattr(routes, "_awaiting_reconnect", awaiting)
    monkeypatch.setattr(routes, "_attention", attention)
    tab = to_xml(asyncio.run(routes.connectors_tab_content("en", "tok", "website", "co-1")))
    # The panel the card loads (hx-get .../panel), as Celerp Connect has the link: a store linked.
    panel = to_xml(routes._shopify_panel({"shop": SHOP, "scopes": ["read_products"]}, "en"))
    return re.sub(r'<div[^>]*id="shopify-panel"[^>]*></div>', lambda _m: panel, tab, count=1)


def test_free_celerp_linked_store_is_not_told_no_store_is_linked(monkeypatch):
    screen = _screen(monkeypatch, [], True)
    assert SHOP in screen
    assert "no store is linked yet" not in screen, \
        "a linked, owned store on a Celerp with no Connect plan is told no store is linked, with Cancel"


def test_control_entitled_linked_store_shows_connected(monkeypatch):
    entry = {"id": "shopify", "name": "Shopify", "auth_type": "store_link", "category": "website",
             "entities": ["products"], "connected": True, "ownership": "owned"}
    screen = _screen(monkeypatch, [entry], False)
    assert "no store is linked yet" not in screen
    assert "/settings/connectors/shopify/disconnect" in screen


def test_free_celerp_cancel_answers_with_the_shopify_link_card(monkeypatch):
    """Cancel on a Celerp with no Connect plan: the disconnect route rebuilds the card from
    the 402 catalog (empty), so the card it swaps in must still be Shopify's link card, the
    way back to start the link again, not a key form Shopify has no use for."""
    from fasthtml.common import fast_app
    from starlette.testclient import TestClient
    import ui.api_client as api
    import ui.routes.settings_connectors as sc

    async def revoked(*_a, **_k):
        return {"ok": True, "kept_store_values": 0}

    async def fetch(*_a, **_k):
        return [], "", True

    async def runs(_cid):
        return {}

    async def allowed(*_a, **_k):
        return None

    monkeypatch.setattr(api, "delete_connector_credentials", revoked)
    monkeypatch.setattr(sc, "_fetch_catalog", fetch)
    monkeypatch.setattr(sc, "_get_last_runs", runs)
    monkeypatch.setattr(sc, "_token", lambda _r: "tok")
    monkeypatch.setattr(sc, "_check_permission", allowed)
    monkeypatch.setattr(sc, "_request_company_id", lambda _r: "co-1")
    app, _rt = fast_app()
    sc.setup_routes(app)
    html = TestClient(app).delete("/settings/connectors/shopify/disconnect").text
    assert "Consumer Key" not in html and "connect-apikey" not in html, \
        "Cancel swaps Shopify's card for an API-key form"
    assert f"{sc.SETTINGS_PAGE}/panel" in html, "the card after Cancel has no way to start the link again"
