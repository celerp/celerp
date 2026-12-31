# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The first sync's preview page: counts and tables for the chosen directions, the
order date kept in the URL, an explicit Start, and a way back."""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from ui.i18n import t

WOO = {"products": "both", "stock": "outbound", "orders": "inbound", "customers": "off"}
PREVIEW = {
    "directions": WOO, "orders_from": "2026-09-01",
    "matches": [{"key": "1", "sku": "MATCH-1", "name": "Store shirt", "celerp_name": "Celerp shirt",
                 "modified": "2026-09-02T10:00:00+00:00", "entity_id": "item:m",
                 "differences": {"sale_price": [25.0, 30.0]},
                 "stock": 7.0, "celerp_stock": 3.0, "stock_change": {"store": 7.0, "celerp": 3.0}, "sends_stock": True}],
    "stock_changes": 1,
    "new": [{"key": "2", "sku": "NEW-1", "name": None, "price": 8.0, "modified": None}],
    "no_sku": [{"key": "3", "sku": None, "name": "Untitled", "modified": None}],
    "problems": [], "to_publish": [{"entity_id": "item:o", "sku": "ONLY-1", "name": "Only", "modified": None}],
    "orders": [{"id": "12", "number": "1012", "status": "pending", "created": None, "total": 5.0,
                "currency": "USD", "posts": False},
               {"id": "10", "number": "1010", "status": "processing", "created": None, "total": 40.0,
                "currency": "USD", "posts": True}],
    "posting_orders": 1,
    "order_effect": t("connectors.preview_orders_post_one", n=1, service="WooCommerce"),
    "tables": ["matches", "new", "no_sku", "problems", "to_publish", "orders"], "uncounted": [],
    "new_created": True,
}


def _patches(preview=None, start=None, first_sync_state="pending", directions=WOO):
    config = SimpleNamespace(entity_directions=dict(directions), first_sync_state=first_sync_state)
    return [
        patch("ui.api_client.get_company", AsyncMock(return_value={
            "id": "00000000-0000-0000-0000-000000000002", "settings": {}, "current_role": "owner"})),
        patch("ui.api_client.get_first_sync_preview", preview or AsyncMock(return_value=PREVIEW)),
        patch("ui.api_client.start_first_sync", start or AsyncMock(return_value={"ok": True})),
        patch("ui.routes.settings_connectors._get_connector_config", AsyncMock(return_value=config)),
    ]


async def _client_get(path: str, **patches):
    from test_helpers import make_test_token
    from ui.app import app as ui_app

    with ExitStack() as stack:
        for p in _patches(**patches):
            stack.enter_context(p)
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            # The preview is the part the page fetches once it is shown.
            return await client.get(path + ("&" if "?" in path else "?") + "fragment=1")


@pytest.mark.asyncio
async def test_preview_shows_counts_tables_and_start():
    preview = AsyncMock(return_value=PREVIEW)
    r = await _client_get("/settings/connectors/woocommerce/first-sync?show=new&orders_from=2026-09-01",
                          preview=preview)
    assert r.status_code == 200
    assert preview.await_args.args[1:] == ("woocommerce", "2026-09-01")
    html = r.text
    for label in (t("connectors.preview_tab_matches", n=1), t("connectors.preview_tab_new", n=1),
                  t("connectors.preview_tab_no_sku", n=1), t("connectors.preview_tab_publish", n=1),
                  t("connectors.preview_tab_orders", kind=t("connectors.flow_orders"), n=2)):
        assert label in html
    # The tab links keep the date; the shown table is the one the URL names.
    assert 'href="/settings/connectors/woocommerce/first-sync?show=orders&amp;orders_from=2026-09-01"' in html
    assert t("connectors.preview_new_created", service="WooCommerce") in html
    assert "NEW-1" in html and "<td>--</td>" in html  # a product with no name shows --
    assert 'th class="cell--number"' in html  # the price header sits over its figures
    assert PREVIEW["order_effect"] in html
    assert t("connectors.start_first_sync") in html
    assert 'href="/settings/connectors/woocommerce"' in html  # cancel goes back, nothing changed


@pytest.mark.asyncio
async def test_matches_show_the_store_stock_and_what_the_stock_push_sets():
    r = await _client_get("/settings/connectors/woocommerce/first-sync?show=matches")
    html = r.text
    assert t("connectors.preview_stock") in html
    assert "7 \u2192 3" in html
    assert t("connectors.preview_stock_changes", n=1, service="WooCommerce") in html


@pytest.mark.asyncio
async def test_a_match_that_waits_for_a_person_shows_both_counts_and_no_change():
    waiting = {**PREVIEW["matches"][0], "sends_stock": False}
    r = await _client_get("/settings/connectors/woocommerce/first-sync?show=matches", preview=AsyncMock(
        return_value={**PREVIEW, "matches": [waiting], "stock_changes": 0}))
    assert "7 \u2192 3" not in r.text
    assert t("connectors.preview_difference", field=t("connectors.preview_stock"), celerp="3", remote="7") in r.text


STRIPE = {"subscriptions": "inbound", "invoices": "inbound", "payouts": "inbound"}


@pytest.mark.asyncio
async def test_a_connector_carrying_orders_under_its_own_record_key_shows_the_date_notice_and_count():
    """Stripe carries the orders sync as "invoices": the preview still names the
    import-from day, the raised-day notice and the invoice count, and offers no product
    matching it does not do."""
    notice = t("connectors.preview_orders_from_opening", opening="2026-05-25", start="2026-05-26")
    effect = t("connectors.preview_orders_post_one", n=1, service="Stripe")
    preview = {key: [] for key in ("matches", "new", "no_sku", "problems", "to_publish")} | {
        "directions": STRIPE, "orders_from": "2026-05-26", "start_notice": notice, "order_effect": effect,
        "stock_changes": 0, "posting_orders": 1, "tables": ["orders"], "uncounted": ["subscriptions", "payouts"],
        "orders": [{"id": "in_1", "number": "INV-1", "status": "paid", "created": None, "total": 9.0,
                    "currency": "USD", "posts": True}],
    }
    r = await _client_get("/settings/connectors/stripe/first-sync?orders_from=2026-05-20",
                          preview=AsyncMock(return_value=preview), directions=STRIPE)
    assert r.status_code == 200
    html = r.text
    assert 'type="date"' in html and 'value="2026-05-26"' in html  # the preview's day, never the one asked
    assert t("connectors.preview_orders_from") in html
    assert notice in html and effect in html
    assert t("connectors.preview_tab_orders", kind=t("connectors.flow_invoices"), n=1) in html
    assert "INV-1" in html
    assert t("connectors.preview_nothing") not in html
    assert t("connectors.preview_match_title") not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("uncounted,sent", [(["payouts"], []), (["subscriptions"], []), ([], ["payouts"]), ([], [])])
async def test_the_page_shows_the_day_notice_and_counts_the_preview_gives_and_decides_nothing_itself(uncounted, sent):
    """The page renders what the preview names: the import-from day and its notice
    always, the tables it filled, a line for each record it cannot count before the sync
    runs, a line for each record that only sends, and "reads nothing" only when the preview
    names nothing at all."""
    notice = t("connectors.preview_orders_from_opening", opening="2026-05-25", start="2026-05-26")
    preview = {key: [] for key in ("matches", "new", "no_sku", "problems", "to_publish", "orders")} | {
        "directions": STRIPE, "orders_from": "2026-05-26", "start_notice": notice, "order_effect": "",
        "stock_changes": 0, "posting_orders": 0, "tables": [], "uncounted": uncounted, "sent": sent,
    }
    html = (await _client_get("/settings/connectors/stripe/first-sync?orders_from=2026-05-20",
                              preview=AsyncMock(return_value=preview), directions=STRIPE)).text
    assert 'id="first-sync-orders-from"' in html and 'value="2026-05-26"' in html
    assert notice in html
    for key in uncounted:
        assert t("connectors.preview_uncounted", kind=t(f"connectors.flow_{key}")) in html
    for key in sent:
        assert t("connectors.preview_sends_only", kind=t(f"connectors.flow_{key}")) in html
    assert (t("connectors.preview_nothing") in html) is (not uncounted and not sent)
    assert t("connectors.preview_match_title") not in html


@pytest.mark.asyncio
async def test_a_price_difference_shows_through_the_price_formatter():
    from ui.components.activity import fmt_price

    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=matches")).text
    assert t("connectors.preview_difference", field=t("connectors.conflict_field_sale_price"),
             celerp=fmt_price(25.0, "sale_price"), remote=fmt_price(30.0, "sale_price")) in html


@pytest.mark.asyncio
async def test_a_value_the_store_has_none_for_shows_as_not_compared():
    from ui.components.activity import fmt_price

    match = {**PREVIEW["matches"][0], "differences": {"sale_price": [99.0, None], "images": ["mug.png", None]}}
    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=matches", preview=AsyncMock(
        return_value={**PREVIEW, "matches": [match]}))).text
    assert t("connectors.preview_difference_uncompared", field=t("connectors.conflict_field_sale_price"),
             celerp=fmt_price(99.0, "sale_price")) in html
    assert t("connectors.preview_difference_uncompared", field=t("file_tag.product_images"), celerp="mug.png") in html


@pytest.mark.asyncio
async def test_a_problem_row_refused_keyed_shows_its_reason_never_its_dict():
    """A product the preview could not match because a check refused it keeps the keyed
    refusal (stored_refusal); the table shows its words, never the stored dict."""
    from celerp.accounting_roles import Refused
    from celerp.connectors.execution import stored_refusal

    reason = stored_refusal(Refused("connectors.fail_store_unchecked", service="WooCommerce"),
                            "woocommerce")
    preview = PREVIEW | {"problems": [{"key": "9", "sku": "P-1", "name": "Shirt", "modified": None,
                                       "reason": reason}]}
    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=problems",
                              preview=AsyncMock(return_value=preview))).text
    assert t("connectors.fail_store_unchecked", service="WooCommerce") in html
    assert "message_key" not in html


@pytest.mark.asyncio
async def test_records_the_preview_leaves_out_are_named_with_their_reason_and_what_to_do():
    from celerp.connectors.upsert import UnreadRecord

    preview = PREVIEW | {"unread": [UnreadRecord("7", "Mug", "WooCommerce").entry]}
    html = (await _client_get("/settings/connectors/woocommerce/first-sync",
                              preview=AsyncMock(return_value=preview))).text
    assert t("connectors.preview_unread", service="WooCommerce", n=1) in html
    assert "Mug" in html and t("connectors.record_unreadable", service="WooCommerce") in html
    assert "message_key" not in html


@pytest.mark.asyncio
async def test_the_orders_tab_states_the_accounting_effect_once():
    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=orders")).text
    assert html.count(PREVIEW["order_effect"]) == 1


@pytest.mark.asyncio
async def test_the_orders_tab_names_each_status_in_the_persons_language():
    """A status the connector knows reads by its Celerp label; a store's own custom status,
    which no label names, reads as the store's word."""
    orders = [{**PREVIEW["orders"][1], "status_key": "connectors.order_status_processing"},
              {**PREVIEW["orders"][0], "status": "awaiting-pickup", "status_key": None}]
    preview = AsyncMock(return_value={**PREVIEW, "orders": orders})
    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=orders", preview=preview)).text
    assert f"<td>{t('connectors.order_status_processing')}</td>" in html
    assert "<td>awaiting-pickup</td>" in html and "<td>processing</td>" not in html


@pytest.mark.parametrize("name", ["woocommerce", "shopify"])
def test_every_store_status_a_connector_names_has_a_label(name):
    """The order statuses each first-sync connector reads, every one with a label in every
    language file, including each status the accounting effect line names."""
    import json
    from pathlib import Path

    from celerp.connectors.registry import get

    connector = get(name)
    assert connector.reviewed_first_sync and connector.order_statuses
    for path in Path("ui/locales").glob("*.json"):
        keys = json.loads(path.read_text())
        assert {f"connectors.order_status_{label}" for label in connector.order_statuses.values()} <= set(keys), path
    if name == "woocommerce":
        from celerp_docs.doc_service import WOOCOMMERCE_ISSUED_STATUSES

        assert set(WOOCOMMERCE_ISSUED_STATUSES) <= set(connector.order_statuses)


@pytest.mark.parametrize("posting, total, key, n", [
    (1, 3, "connectors.preview_orders_post_one", 1), (2, 3, "connectors.preview_orders_post", 2),
    (0, 1, "connectors.preview_orders_record_one", 1), (0, 4, "connectors.preview_orders_record", 4)])
def test_the_order_effect_counts_one_order_in_the_singular(posting, total, key, n):
    from celerp.connectors.first_sync import order_effect

    assert order_effect(posting, total, "WooCommerce") == t(key, n=n, service="WooCommerce")


@pytest.mark.asyncio
async def test_a_preview_that_cannot_be_read_gives_its_reason_a_way_to_try_again_and_no_start():
    from ui.api_client import APIError

    html = (await _client_get("/settings/connectors/woocommerce/first-sync?show=new&orders_from=2026-09-01",
                              preview=AsyncMock(side_effect=APIError(502, "The store did not answer")))).text
    assert "The store did not answer" in html
    assert 'href="/settings/connectors/woocommerce/first-sync?show=new&amp;orders_from=2026-09-01"' in html
    assert t("btn.try_again") in html
    assert 'id="first-sync-start-woocommerce"' in html and "hx-post=" not in html


@pytest.mark.asyncio
async def test_preview_after_first_sync_goes_to_the_connector():
    r = await _client_get("/settings/connectors/woocommerce/first-sync", first_sync_state="completed")
    assert r.status_code == 302 and r.headers["location"] == "/settings/connectors/woocommerce"


@pytest.mark.asyncio
async def test_start_runs_the_first_sync_with_the_choices():
    from test_helpers import make_test_token
    from ui.app import app as ui_app

    start = AsyncMock(return_value={"ok": True})
    with ExitStack() as stack:
        for p in _patches(start=start):
            stack.enter_context(p)
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await client.post("/settings/connectors/woocommerce/first-sync",
                                  data={"match": "take", "orders_from": "2026-09-01", "preview_version": "v" * 64})
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/settings/connectors/woocommerce"
    _token, platform, directions, match, orders_from, version = start.await_args.args
    assert (platform, directions, match, orders_from, version) == ("woocommerce", WOO, "take", "2026-09-01", "v" * 64)


def test_summary_offers_every_way_back():
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    html = to_xml(first_sync_summary_card("woocommerce", {
        "started_at": "2026-09-01T00:00:00+00:00", "batch": {"id": "b1", "rows": 3, "status": "active"},
        "links": [{"entity_id": "item:a", "sku": "A-1", "name": "A", "outcome": None, "fields": {}, "kept_files": [], "files": 0},
                  {"entity_id": "item:b", "sku": "B-1", "name": "B", "outcome": None, "fields": {}, "kept_files": [], "files": 1}],
        "invoices": [{"entity_id": "doc:woocommerce:order:10", "number": "INV-1", "total": 40.0, "status": "final"}],
    }, "en"))
    assert 'href="/settings/inventory?tab=import-history"' in html
    assert 'hx-post="/settings/connectors/woocommerce/first-sync/undo-links"' in html
    assert 'href="/docs/doc:woocommerce:order:10"' in html


def test_a_first_sync_waiting_to_be_tried_again_shows_why_and_offers_retry_now():
    """A first sync stopped by a cause that can clear on its own waits its backoff: the card
    says why and that Celerp tries again by itself, with Retry to try now."""
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    summary = {"started_at": "2026-09-01T00:00:00+00:00", "state": "running", "batch": None, "links": [],
               "invoices": [], "error": {"detail": "ReadTimeout: timed out"},
               "next_attempt_at": "2026-09-01T00:05:00+00:00"}
    html = to_xml(first_sync_summary_card("woocommerce", summary, "en"))
    reason = t("connectors.fail_unreachable", "en", service="WooCommerce")
    assert t("connectors.first_sync_waiting", "en", reason=reason) in html
    assert "ReadTimeout" not in html
    assert 'hx-post="/settings/connectors/woocommerce/first-sync/retry"' in html

    running = to_xml(first_sync_summary_card("woocommerce", {**summary, "next_attempt_at": None, "error": None}, "en"))
    assert "first-sync/retry" not in running


@pytest.mark.parametrize("code", sorted(__import__("celerp.connectors.execution", fromlist=["REFUSALS"]).REFUSALS))
def test_every_refusal_reads_as_its_own_sentence_on_the_card_never_as_its_code(code):
    """A first sync waiting or stopped, and changes waiting to be sent, each refused with
    any reason of REFUSALS (stored as its bare code), show that reason's own sentence in the
    person's language; the sync history reads it the same way."""
    from fasthtml.common import to_xml

    from celerp.connectors.execution import REFUSAL_KEYS as _REFUSAL_REASONS
    from ui.routes.settings_connectors import sync_failure_reason
    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    sentence = t(_REFUSAL_REASONS[code], "th", service="WooCommerce", companies=t("connectors.another_company", "th"))
    assert sentence != _REFUSAL_REASONS[code] and sync_failure_reason(code, "WooCommerce", "th") == sentence
    base = {"started_at": "2026-09-01T00:00:00+00:00", "batch": None, "links": [], "invoices": [],
            "error": {"detail": code}}
    for summary in ({**base, "state": "running", "next_attempt_at": "2026-09-01T00:05:00+00:00"},
                    {**base, "state": "failed", "next_attempt_at": None},
                    {"outbound": {"waiting": 1, "reason": code}}):
        html = to_xml(first_sync_summary_card("woocommerce", summary, "th"))
        assert sentence in html and code not in html, html


def test_a_refused_undo_is_shown_even_when_there_is_no_first_sync_to_summarize():
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    html = to_xml(first_sync_summary_card("woocommerce", {}, "en", "Connect web access first"))
    assert "Connect web access first" in html and "flash--warning" in html


def test_summary_lists_what_each_undo_kept_and_drops_undo_once_every_link_is_settled():
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    html = to_xml(first_sync_summary_card("woocommerce", {
        "started_at": "2026-09-01T00:00:00+00:00", "batch": None,
        "links": [{"entity_id": "item:a", "sku": "A-1", "name": "A", "outcome": "relinked", "fields": {},
                   "kept_files": [], "files": 0},
                  {"entity_id": "item:b", "sku": "B-1", "name": "B", "outcome": "undone",
                   "fields": {"name": {"before": "Old", "current": "New"}}, "kept_files": ["f1"], "files": 1}],
        "invoices": [],
    }, "en"))
    assert t("connectors.first_sync_links_kept", "en") in html
    assert t("connectors.first_sync_link_relinked", "en", service="WooCommerce") in html
    assert t("connectors.first_sync_link_kept_field", "en", field=t("connectors.conflict_field_name", "en"),
             current="New", before="Old") in html
    assert t("connectors.first_sync_link_kept_files", "en", n=1) in html
    assert "first-sync/undo-links" not in html


def test_disconnect_confirm_names_the_items_that_keep_the_stores_values():
    from ui.routes.settings_connectors import _disconnect_confirm

    assert _disconnect_confirm("woocommerce", "en", kept=2) == " ".join((
        t("connectors.disconnect_confirm", "en"),
        t("connectors.disconnect_keeps_store_values", "en", n=2, service="WooCommerce")))
    assert _disconnect_confirm("woocommerce", "en", kept=0) == t("connectors.disconnect_confirm", "en")
