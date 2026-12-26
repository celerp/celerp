"""A company that asked for a Shopify link code owns the Shopify connection before any code
is spent. While no store is linked, that claim has a way back on the card the company sees,
as a started OAuth claim has (Cancel), so another company of the installation is never
refused with a step that has nothing to press."""
from types import SimpleNamespace

from fasthtml.common import to_xml

from ui.routes import settings_connectors as routes


def _card(entry, config):
    return to_xml(routes._connector_card(entry, None, "", "", config, lang="en"))


def test_owned_unlinked_shopify_claim_can_be_released_from_its_card():
    config = SimpleNamespace(first_sync_state="pending", sync_frequency="realtime",
                             entity_directions={}, links_holding_store_values=0, webhook_ids=[])
    # As connectors_catalog_api and _local_connector_entry give Shopify at this head.
    entry = {"id": "shopify", "name": "Shopify", "auth_type": "store_link", "category": "website",
             "entities": ["products"], "connected": False, "ownership": "owned"}
    card = _card(entry, config)
    # The link panel loads over the card; neither it (not linked: code forms only) nor the
    # card carries a release of the claim.
    panel = to_xml(routes._shopify_panel({"shop": None}, "en"))
    assert "/settings/connectors/shopify/disconnect" in card + panel or "/shopify/unlink" in panel, \
        "an owned, unlinked Shopify claim has no Cancel or Disconnect anywhere its company can press"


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
