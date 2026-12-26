"""On a Celerp with no Connect plan (the relay's catalog answers 402, the free Celerp a
Shopify-billed store links), the Shopify card is built from the local entry. Whether a store
is linked has one source, the link view the panel reads, on both rails: a company whose store
is linked sees it connected, with last sync, Open and Disconnect, never "Not connected" or the
pre-connect steps; Cancel answers with the Shopify link card, the way to start the link again."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes import settings_connectors as routes

SHOP = "linked-store.myshopify.com"
LINKED = {"shop": SHOP, "scopes": ["read_products"]}
UNLINKED = {"shop": None}
# The store's last sync added 7 and updated 2; two records still wait on a person.
RUN = SimpleNamespace(finished_at=datetime.now(timezone.utc), status="success", created_count=7,
                      updated_count=2, errors=[])
WAITING = [{"entity": "products"}, {"entity": "products"}, {"entity": "orders", "reconciled": True}]


def _config():
    return SimpleNamespace(connector="shopify", first_sync_state="done", sync_frequency="realtime",
                           entity_directions={}, links_holding_store_values=0, webhook_ids=[])


def _tab(monkeypatch, catalog, needs_plan, view):
    import ui.api_client as api

    async def fetch(*_a, **_k):
        return catalog, "", needs_plan

    async def owned(_cid):
        return [_config()]

    async def cfg(_cid, _c):
        return _config()

    async def runs(_cid):
        return {"shopify": RUN}

    async def awaiting(_cid):
        return []

    async def attention(_cid, _c):
        return WAITING

    async def link(_token):
        return view

    monkeypatch.setattr(api, "shopify_link", link)
    monkeypatch.setattr(routes, "_fetch_catalog", fetch)
    monkeypatch.setattr(routes, "_owned_connector_configs", owned)
    monkeypatch.setattr(routes, "_get_connector_config", cfg)
    monkeypatch.setattr(routes, "_get_last_runs", runs)
    monkeypatch.setattr(routes, "_awaiting_reconnect", awaiting)
    monkeypatch.setattr(routes, "_attention", attention)
    return to_xml(asyncio.run(routes.connectors_tab_content("en", "tok", "website", "co-1")))


def _entitled(connected):
    return [{"id": "shopify", "name": "Shopify", "auth_type": "store_link", "category": "website",
             "entities": ["products"], "connected": connected, "ownership": "owned"}]


def _reads_linked(tab):
    return (t("connectors.not_connected", "en") not in tab
            and t("connectors.how_shopify_1", "en") not in tab
            and "no store is linked yet" not in tab
            and "/settings/connectors/shopify/disconnect" in tab
            and t("connectors.last_sync", "en") in tab
            and t("connectors.never_synced", "en", default="Never synced") not in tab
            and t("connectors.changes", "en", added="7", updated="2") in tab
            and t("connectors.attention_count", "en", n=2) in tab)


def test_free_celerp_linked_store_card_is_not_badged_not_connected(monkeypatch):
    tab = _tab(monkeypatch, [], True, LINKED)
    assert _reads_linked(tab), \
        "a linked, syncing store on a Celerp with no Connect plan must read connected, with its last run and the records waiting on a person"


def test_entitled_linked_store_card_reads_connected(monkeypatch):
    assert _reads_linked(_tab(monkeypatch, _entitled(True), False, LINKED))


def test_store_with_no_link_reads_not_connected_on_both_rails(monkeypatch):
    """The catalog's own `connected` does not outvote the link view."""
    for catalog, needs_plan in (([], True), (_entitled(True), False)):
        tab = _tab(monkeypatch, catalog, needs_plan, UNLINKED)
        assert t("connectors.not_connected", "en") in tab
        assert f"{routes.SETTINGS_PAGE}/panel" in tab, "the card with no store linked has no link panel"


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

    async def link(_token):
        return UNLINKED

    monkeypatch.setattr(api, "delete_connector_credentials", revoked)
    monkeypatch.setattr(api, "shopify_link", link)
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
