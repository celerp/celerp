# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Why a connector sync failed is shown in plain words on the connector's page, under
its status table, not as a hover title: the raw error text a sync stored is mapped to a
plain reason with what to do, with a generic reason for anything unrecognised. The
Failed badge points to those reasons, and so does the summary on the connectors list."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.settings_connectors import (
    _connector_status_view,
    _last_sync_info,
    sync_failure_reason,
)


def _r(**kw):
    base = dict(finished_at=datetime.now(timezone.utc), status="failed",
                created_count=0, updated_count=0, entity="products", errors=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_access_refused_says_to_connect_again():
    raw = "Shopify API error: Client error '401 Unauthorized' for url 'https://x.myshopify.com/admin'"
    reason = sync_failure_reason(raw, "Shopify")
    assert "Shopify refused" in reason and "Disconnect" in reason and "Remote Access" in reason
    assert "401" not in reason and "myshopify" not in reason


def test_unreachable_says_to_check_the_connection():
    reason = sync_failure_reason("Unexpected error: ReadTimeout('timed out')", "Xero")
    assert "couldn't reach Xero" in reason and "Sync now" in reason


def test_rate_limited_says_to_wait():
    assert "Wait a few minutes" in sync_failure_reason("Xero API error: 429 Too Many Requests", "Xero")


def test_record_errors_keep_the_record_and_explain_the_cause():
    reason = sync_failure_reason("SKU ABC-1: Server error '503 Service Unavailable'", "WooCommerce")
    assert reason.startswith("SKU ABC-1: ")
    assert "WooCommerce had a problem on its side" in reason


def test_known_runner_errors_map_to_plain_reasons():
    assert "already running" in sync_failure_reason("products sync already in progress", "Shopify")
    assert "direction" in sync_failure_reason("orders sync blocked by direction=outbound", "Shopify")
    assert "Update Celerp" in sync_failure_reason("Update Celerp to continue syncing Xero.", "Xero")


def test_unrecognised_errors_get_the_generic_reason_without_the_raw_text():
    reason = sync_failure_reason("Unexpected error: KeyError('line_items')", "Shopify")
    assert reason == t("connectors.fail_generic", service="Shopify")
    assert "KeyError" not in reason and "GitHub" in reason


def test_reasons_follow_the_page_language():
    raw = "Shopify API error: 401 Unauthorized"
    assert sync_failure_reason(raw, "Shopify", "th") == t("connectors.fail_access", "th", service="Shopify")
    assert sync_failure_reason(raw, "Shopify", "th") != sync_failure_reason(raw, "Shopify", "en")


def test_status_view_lists_reasons_inline_and_the_badge_points_to_them():
    errs = ["Shopify API error: 401 Unauthorized", "Unexpected error: KeyError('x')"]
    out = to_xml(_connector_status_view("shopify", {"products": _r(errors=errs)}))
    assert 'id="connector-sync-reasons"' in out
    assert "Shopify refused" in out
    assert t("connectors.fail_generic", service="Shopify") in out
    assert 'href="#connector-sync-reasons"' in out
    assert "title=" not in out and "KeyError" not in out


def test_no_reasons_section_after_a_clean_sync():
    out = to_xml(_connector_status_view("shopify", {"products": _r(status="success", created_count=3)}))
    assert "connector-sync-reasons" not in out


def test_connectors_list_summary_links_a_failed_sync_to_its_reasons():
    out = to_xml(_last_sync_info(_r(errors=["boom"]), href="/settings/connectors/shopify"))
    assert 'href="/settings/connectors/shopify#connector-sync-reasons"' in out
    ok = to_xml(_last_sync_info(_r(status="success", created_count=1), href="/settings/connectors/shopify"))
    assert "connector-sync-reasons" not in ok


def _refusal_cases() -> dict:
    """Every refusal that can reach a sync run, a first sync or a queued change: each
    execution refusal with no detail of its own, the ones raised with a keyed detail
    (another company named on a shared account, a store that changed or could not be
    asked), and a module refusal; each with the sentence the reader must see in Thai."""
    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.execution import REFUSAL_KEYS, REFUSALS, ExecutionRefused
    from celerp.modules.boundary import ModuleBusy
    from ui.i18n import language, refusal_text

    another = t("connectors.another_company", "th")
    cases = {code: (ExecutionRefused(code), t(REFUSAL_KEYS[code], "th", service="WooCommerce", companies=another))
             for code in sorted(REFUSALS)}
    cases["account_shared_named"] = (
        ExecutionRefused("account_shared", catalog_refusal("connectors.account_shared", service="WooCommerce",
                                                           companies="Shop Two")),
        t("connectors.account_shared", "th", service="WooCommerce", companies="Shop Two"))
    for code, key in (("store_changed", "error.store_changed"), ("store_unchecked", "error.store_unchecked")):
        cases[f"{code}_text"] = (ExecutionRefused(code, catalog_refusal(key, service="WooCommerce", store="shop.example")),
                                 t(key, "th", service="WooCommerce", store="shop.example"))
    from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired

    for exc_type, key in ((ConnectRequired, "connectors.connect_lapsed"),
                          (ConnectorUpgradeRequired, "error.connector_update_needed")):
        cases[exc_type.__name__] = (exc_type(key, service="WooCommerce"), t(key, "th", service="WooCommerce"))
    busy = ModuleBusy("celerp-inventory")
    with language("th"):
        cases["module_busy"] = (busy, refusal_text(busy.detail))
    return cases


@pytest.mark.parametrize("case", sorted(_refusal_cases()))
async def test_every_stored_refusal_reads_back_as_its_reason_and_next_step(case, monkeypatch):
    """A refusal kept on a sync run, a first sync or a queued change reads back on the
    connector card as its own sentence in the reader's language, never as a dict, a code
    or the generic line."""
    import json

    from celerp.connectors import sync_runner
    from celerp.connectors.execution import stored_refusal
    from celerp.connectors.execution import stored_line
    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    exc, sentence = _refusal_cases()[case]
    kept = []

    async def record(company_id, connector_name, result):
        kept.extend(result.errors)

    monkeypatch.setattr(sync_runner, "_record_refusal", record)
    await sync_runner.record_refused_run("c", "woocommerce", "products", exc)
    run_error = json.loads(json.dumps(kept))[0]
    stored = stored_refusal(exc, "woocommerce")
    generic = t("connectors.fail_generic", "th", service="WooCommerce")
    shown = {
        "sync run": sync_failure_reason(run_error, "WooCommerce", "th"),
        "queued change": sync_failure_reason(stored_line(exc, "woocommerce"), "WooCommerce", "th"),
        "invoice send": sync_failure_reason(stored_line(exc, "woocommerce", "Invoice INV-1"), "WooCommerce", "th"),
        "first sync": to_xml(first_sync_summary_card("woocommerce", {
            "started_at": "2026-09-01T00:00:00+00:00", "state": "failed", "next_attempt_at": None,
            "batch": None, "links": [], "invoices": [], "error": json.loads(json.dumps({"detail": stored}))}, "th")),
    }
    assert sentence and sentence != generic
    # Kept as the keyed refusal itself, so a reader never has to guess it from a bare reason code.
    assert isinstance(stored, dict) and stored.get("message_key"), stored
    for where, text in shown.items():
        assert sentence in text, (where, text)
        assert "message_key" not in text and generic not in text, (where, text)
