"""A company that asked for a Shopify link code owns the Shopify connection before any code
is spent. While no store is linked, that claim has a way back on the card the company sees,
as a started OAuth claim has (Cancel), so another company of the installation is never
refused with a step that has nothing to press."""
from types import SimpleNamespace

from fasthtml.common import to_xml

from ui.routes import settings_connectors as routes


def _card(entry, config):
    return to_xml(routes._connector_card(entry, None, "", "", config, lang="en"))


def _panel(monkeypatch, view, owned):
    """The Shopify panel as _shopify_view builds it: the link *view* and the connector rows
    the company owns."""
    import asyncio

    import ui.api_client as api

    async def link(_token):
        return view

    async def configs(_cid):
        return [SimpleNamespace(connector=c) for c in owned]

    monkeypatch.setattr(api, "shopify_link", link)
    monkeypatch.setattr(routes, "_owned_connector_configs", configs)
    return to_xml(asyncio.run(routes._shopify_view("tok", "co-1", "en")))


def test_owned_unlinked_shopify_claim_can_be_released_from_its_panel(monkeypatch):
    panel = _panel(monkeypatch, {"shop": None}, ["shopify"])
    assert "no store is linked yet" in panel
    assert "/settings/connectors/shopify/disconnect" in panel, \
        "an owned, unlinked Shopify claim has no Cancel anywhere its company can press"


def test_a_linked_store_is_never_offered_cancel_by_its_panel(monkeypatch):
    panel = _panel(monkeypatch, {"shop": "linked-store.myshopify.com", "scopes": []}, ["shopify"])
    assert "no store is linked yet" not in panel and "/disconnect" not in panel


def test_no_claim_no_cancel(monkeypatch):
    panel = _panel(monkeypatch, {"shop": None}, ["woocommerce"])
    assert "no store is linked yet" not in panel and "/disconnect" not in panel


def test_the_store_link_card_never_decides_the_claim(monkeypatch):
    """Whatever the catalog says of `connected`, the card leaves the claim to the panel."""
    config = SimpleNamespace(first_sync_state="pending", sync_frequency="realtime",
                             entity_directions={}, links_holding_store_values=0, webhook_ids=[])
    entry = {"id": "shopify", "name": "Shopify", "auth_type": "store_link", "category": "website",
             "entities": ["products"], "connected": False, "ownership": "owned"}
    card = _card(entry, config)
    assert "no store is linked yet" not in card and "/disconnect" not in card


def test_same_claim_on_an_oauth_card_has_cancel():
    """Control: the OAuth pending claim (Shopify's card before this round) offers Cancel."""
    config = SimpleNamespace(first_sync_state="pending", sync_frequency="realtime",
                             entity_directions={}, links_holding_store_values=0, webhook_ids=[])
    entry = {"id": "shopify", "name": "Shopify", "auth_type": "oauth", "category": "website",
             "entities": ["products"], "connected": False, "ownership": "owned"}
    assert "/settings/connectors/shopify/disconnect" in _card(entry, config)


def test_another_companys_refusal_names_the_buttons_its_owner_sees():
    """The refusal another company gets names Disconnect and Cancel by the labels the
    owning company's card shows, in every language."""
    import json
    from pathlib import Path

    from ui.i18n import t

    for path in sorted(Path("ui/locales").glob("*.json")):
        lang = path.stem
        refusal = t("error.connector_other_company", lang, service="Shopify")
        for label in ("connectors.disconnect", "btn.cancel"):
            assert t(label, lang) in refusal, (lang, label)
        assert "connectors.store_link_pending_hint" in json.loads(path.read_text(encoding="utf-8"))
