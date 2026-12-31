# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Settings - Web Access: Connectors tab."""

from __future__ import annotations

import json

import logging
import os
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote

from fasthtml.common import *
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse

from ui.components.attrs import hx_vals
from ui.components.shell import secret_input
from ui.components.activity import relative_time
from ui.components.table import doc_href
from ui.components.icons import icon as status_icon
from ui.i18n import get_lang, refusal_text, t
from ui.routes.settings import _check_permission, _refusal_message, _token, authorize_in_process
from ui.security import is_safe_authorize_url

from celerp.accounting_roles import PERIOD_LOCK_PATH, catalog_refusal
from celerp.connectors.base import (
    ACCOUNT, INBOUND_ENTITIES, OUTBOUND_ENTITIES, ConnectorCategory, SyncFrequency,
)
from celerp.connectors.ownership import PRODUCT_CHANNEL_PLATFORMS
from celerp.connectors.sync_runner import CONNECTOR_RESET_ENTITY
from ui.components.encode import call, html_response, safe_url
from ui.components.icons import icon
from ui.components.funds import DefaultsView, connection_default, connection_defaults_card, connection_defaults_of
from celerp.connectors.celerp import CELERP
from celerp.connectors.shopify import SETTINGS_PAGE
from celerp.services.money import CURRENCY
from celerp.services.payments import ONLINE_DEPOSIT_ACCOUNT_KEY, STRIPE

log = logging.getLogger(__name__)


def _store_url_error(store_url: str, platform: str) -> str | None:
    """Validate an API-key connector's store URL. Returns a translation key for the
    error, or None if valid.

    The consumer key/secret are sent to the store as HTTP Basic Auth, so the URL
    must be https (cleartext http would expose them); http is allowed only behind
    the CELERP_ALLOW_HTTP_STORE dev override. WooCommerce additionally requires a
    store URL (it has no other endpoint)."""
    if store_url:
        allow_http = store_url.startswith("http://") and bool(os.environ.get("CELERP_ALLOW_HTTP_STORE"))
        if not (store_url.startswith("https://") or allow_http):
            return "connectors.store_url_must_use_https"
    elif platform in ("woocommerce", "celerp"):
        return "connectors.store_url_required"
    if platform == "celerp" and store_url:
        from celerp.services.peer_access import is_https_origin
        if not is_https_origin(store_url):
            return "connectors.store_url_must_use_https"
    return None

# Where a client sends its accountant to learn how Celerp works for firms.
ACCOUNTANTS_URL = "https://celerp.com/accountants"

# Each connector's icon name (ui.components.icons); one not listed draws the puzzle piece.
_CONNECTOR_ICONS: dict[str, str] = {
    "shopify": "package",
    "woocommerce": "shopping-cart",
    "quickbooks": "chart-column",
    "xero": "file-text",
    CELERP: "book-open",
}

def _connector_icon(platform: str) -> FT:
    return icon(_CONNECTOR_ICONS.get(platform, "puzzle"))


def _connector_title(platform: str, name: str) -> FT:
    """The connector page's title: its icon, then its name."""
    return Span(Span(_connector_icon(platform), cls="connector-title-icon"), " ", name)

_DEFAULT_FREQUENCY: dict[str, SyncFrequency] = {
    ConnectorCategory.WEBSITE.value: SyncFrequency.REALTIME,
    ConnectorCategory.ACCOUNTING.value: SyncFrequency.MANUAL,
}

_VALID_PLATFORMS: set[str] | None = None


def _valid_platforms() -> set[str]:
    global _VALID_PLATFORMS
    if _VALID_PLATFORMS is None:
        from celerp.connectors import all_connectors
        _VALID_PLATFORMS = {c.name for c in all_connectors()}
    return _VALID_PLATFORMS


def _validate_platform(platform: str):
    """Return error response if platform is invalid, else None."""
    if platform not in _valid_platforms():
        return Span(t("connectors.unknown_connector", platform=platform), cls="flash flash--warning")
    return None


# Raw SyncRun status enum values shown to the user. Each maps to an
# ``enum.sync_status.<value>`` key resolved at render time (see _sync_status_label),
# so the label translates while the raw value stays canonical everywhere else.
_SYNC_STATUS_VALUES: tuple[str, ...] = ("success", "partial", "failed")
_SYNC_STATUS_LABELS: dict[str, str] = {v: f"enum.sync_status.{v}" for v in _SYNC_STATUS_VALUES}


def _sync_status_label(status: str) -> str:
    """Translated display label for a raw SyncRun status, resolved at render time.
    Unknown values degrade honestly to the raw string."""
    key = _SYNC_STATUS_LABELS.get(status)
    return t(key) if key else (status or "")


# Raw error text a sync stores (exception messages, kept in English) -> the plain reason
# shown on the connector's page, matched in order on the text after any record label
# and "... API error:" style prefix. Anything unmatched gets connectors.fail_generic.
_FAILURE_REASONS: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), key) for pattern, key in (
        (r"already in progress", "connectors.fail_busy"),
        (r"connection changed while", "connectors.fail_connection_changed"),
        (r"blocked by direction", "connectors.fail_direction"),
        (r"does not support", "connectors.fail_unsupported"),
        (r"update celerp to continue", "connectors.fail_upgrade"),
        (r"records came from it", "connectors.fail_store_unchecked"),
        (r"does not have them", "connectors.fail_store_changed"),
        (r"credentials are temporarily unavailable", "connectors.fail_credentials"),
        (r"realm_id", "connectors.fail_credentials"),
        (r"key was revoked or has expired", "connectors.fail_key_closed"),
        (r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid.{0,20}(token|key|credential)", "connectors.fail_access"),
        (r"\b429\b|rate.?limit|too many requests", "connectors.fail_rate_limited"),
        (r"timed? ?out|timeout|connecterror|connection (refused|reset|error)|name or service|"
         r"name resolution|nodename|unreachable|all connection attempts", "connectors.fail_unreachable"),
        (r"\b5\d\d\b|server error|bad gateway|service unavailable", "connectors.fail_remote"),
        (r"invalid stock quantity", "connectors.fail_stock"),
    )
)
# A record-level error starts with what it was about ("SKU ABC-1: ...", "WooCommerce
# product 12: ..."); the record stays in front of the reason.
_RECORD_PREFIX = re.compile(r"^((?:[A-Za-z]+ )?(?:SKU|Invoice|Customer|Contact|Item|Product)\b[^:]*): (.*)$", re.DOTALL)
_SYNC_REASONS_ID = "connector-sync-reasons"
_ATTENTION_ID = "connector-attention"


def _stored_refusal(raw) -> dict | None:
    """The keyed refusal a sync stored (execution.stored_refusal): as JSON in a sync run or
    a first sync, as its JSON text in a queued change; a bare reason code as its words."""
    from celerp.connectors.execution import REFUSAL_KEYS

    if isinstance(raw, str) and raw.startswith("{"):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if isinstance(raw, dict):
        return raw if raw.get("message_key") else None
    key = REFUSAL_KEYS.get(str(raw or "").strip())
    return {"message_key": key, "message": "", "params": {}} if key else None


def sync_failure_reason(raw, service: str, lang: str | None = None) -> str:
    """The plain reason, with what to do, for one error a *service* sync stored: a stored
    refusal in its own words, else the reason its exception text matches, each after the
    record it was about. Never echoes the raw text, which is an exception message, not
    something to act on."""
    from ui.i18n import language

    record = _RECORD_PREFIX.match(raw) if isinstance(raw, str) else None
    cause = record.group(2) if record else raw
    # A refusal is kept as its JSON after what it was about (execution.stored_line).
    stored = _stored_refusal(cause)
    if stored is None and isinstance(cause, str):
        stored = _stored_refusal(cause.partition(": ")[2])
    if stored is not None:
        params = {"service": service, "companies": catalog_refusal("connectors.another_company"),
                  **(stored.get("params") or {})}
        with language(lang):
            reason = refusal_text({**stored, "params": params})
    else:
        key = next((k for pattern, k in _FAILURE_REASONS if pattern.search(str(cause or ""))), "connectors.fail_generic")
        reason = t(key, lang, service=service)
    return f"{record.group(1)}: {reason}" if record else reason


def _sync_reasons(runs: dict, platform: str, lang: str = "en") -> FT:
    """Why the latest sync of each record type had problems, in plain words, shown under
    the status table; the Failed and Issues badges link here. Identical reasons are
    listed once."""
    from celerp.connectors.registry import service_name
    service = service_name(platform)
    items = []
    for e in _ENTITY_ORDER:
        r = runs.get(e)
        if r is None or getattr(r, "finished_at", None) is None:
            continue
        reasons = dict.fromkeys(sync_failure_reason(x, service, lang) for x in (getattr(r, "errors", None) or []))
        items += [Li(Strong(_entity_label(platform, e, lang)), ": ", reason) for reason in reasons]
    if not items:
        return Span()
    return Div(
        P(t("connectors.fail_reasons_header", lang), cls="settings-section-title"),
        Ul(*items),
        id=_SYNC_REASONS_ID,
        cls="connector-sync-reasons",
    )


def _changes(run, lang: str | None = None) -> str:
    """What a sync run added and updated, in words."""
    return t("connectors.changes", lang, added=f"{run.created_count:,}", updated=f"{run.updated_count:,}")


def _last_sync_info(run, attention: int = 0, href: str = "") -> FT:
    """Compact summary of the latest SyncRun, or a 'never synced' note. Uses the shared
    relative_time() formatter and thousands-separated counts for consistency with the
    rest of the app. ``attention`` counts records still waiting on a person, which
    may have been left by an earlier run."""
    if run is None:
        return Span(t("connectors.never_synced", default="Never synced"), cls="connector-sync-info")
    if run.finished_at is None:
        return Span(t("connectors.syncing", default="Syncing…"),
                    cls="connector-sync-info connector-sync-info--running")
    finished = run.finished_at
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    status_cls = {
        "success": "connector-sync-info--ok",
        "partial": "connector-sync-info--warn",
        "failed": "connector-sync-info--err",
    }.get(run.status, "")
    counts = _changes(run)
    status = _sync_status_label(run.status)
    if href and run.status in ("failed", "partial") and getattr(run, "errors", None):
        status = A(status, href=safe_url(f"{href}#{_SYNC_REASONS_ID}"))
    elif run.status == "success" and attention:
        # The sync finished, but records it processed are still waiting on a person.
        status_cls = "connector-sync-info--warn"
        status = t("connectors.needs_attention")
        if href:
            status = A(status, href=safe_url(f"{href}#{_ATTENTION_ID}"))
    parts = [relative_time(finished.isoformat()), status, counts]
    if attention:
        parts.append(t("connectors.attention_count", n=attention))
    joined = [parts[0]]
    for part in parts[1:]:
        joined += [" · ", part]
    return Span(*joined, cls=f"connector-sync-info {status_cls}")


def _entity_direction_rows(cid: str, directions: dict, lang: str = "en", detail: bool = False,
                           error: str | None = None) -> FT:
    """One row per kind of record the connector carries, each offering only the
    directions this connector can sync it in. On the detail page (`detail`) the rows
    swap themselves; on the connectors list, the connector's card. ``error`` says why
    the last change was refused, under the rows."""
    from celerp.connectors.base import SyncDirection, direction_label, entity_allowed, entity_flow_label

    connector = get_connector(cid)
    rows = []
    for key, flow in connector.entity_flows.items():
        current = directions.get(key, SyncDirection.OFF.value)
        rows.append(Div(
            Span(entity_flow_label(key, lang), cls="connector-label"),
            *[Button(
                direction_label(connector, value, lang),
                cls=f"btn btn--xs {'btn--primary' if value.value == current else 'btn--outline'}",
                hx_post=f"/settings/connectors/{cid}/direction" + ("?detail=1" if detail else ""),
                hx_vals=hx_vals({"entity": key, "direction": value.value}),
                hx_target=f"#connector-directions-{cid}" if detail else f"#connector-card-{cid}",
                hx_swap="outerHTML",
            ) for value in flow.allowed()],
            id=f"connector-flow-{cid}-{key}",
            cls="connector-direction-toggle",
        ))
    products_out = entity_allowed(connector, "products_out", directions)
    return Div(
        P(t("connectors.direction", lang), cls="settings-section-title"),
        *rows,
        *([P(t("connectors.products_rule", lang, service=connector.display_name), cls="settings-hint")]
          if products_out and cid in PRODUCT_CHANNEL_PLATFORMS else []),
        Span(error, cls="flash flash--warning") if error else Span(),
        id=f"connector-directions-{cid}",
        cls="connector-direction-rows",
    )


def _frequency_select(cid: str, current: str, lang: str = "en", detail: bool = False) -> FT:
    """Sync frequency selector for accounting connectors; swaps like _entity_direction_rows."""
    options = [
        (SyncFrequency.MANUAL.value, t("connectors.freq_manual", lang, default="Manual")),
        (SyncFrequency.DAILY.value, t("connectors.freq_daily", lang, default="Daily")),
    ]
    opts = [Option(label, value=val, selected=(val == current)) for val, label in options]
    return Div(
        Span(t("connectors.frequency", lang, default="Sync") + ": ", cls="connector-label"),
        Select(
            *opts,
            name="sync_frequency",
            cls="select select--sm",
            hx_post=f"/settings/connectors/{cid}/frequency" + ("?detail=1" if detail else ""),
            hx_target="closest .connector-frequency-select" if detail else f"#connector-card-{cid}",
            hx_swap="outerHTML",
            hx_include="closest div",
        ),
        cls="connector-frequency-select",
    )


async def _fetch_catalog(relay_url: str, instance_id: str, token: str = "") -> tuple[list[dict], str, bool]:
    """Fetch connector catalog via API process proxy (which holds the gateway token).
    Returns (connectors, error_detail, needs_plan) - error_detail is "" on
    success; needs_plan means the relay refused with 402 (no entitled plan)."""
    from ui.api_client import APIError, get_connectors_catalog
    try:
        return await get_connectors_catalog(token)
    except APIError as exc:
        return [], _refusal_message(exc), False
    except Exception as exc:
        return [], str(exc), False


async def _get_last_runs(company_id: str) -> dict[str, object]:
    """Return latest SyncRun per connector platform."""
    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun
    import sqlalchemy as sa

    result: dict[str, object] = {}
    try:
        async with get_session_ctx() as session:
            rows = await session.execute(
                sa.select(SyncRun)
                .where(
                    SyncRun.company_id == company_id,
                    SyncRun.entity != CONNECTOR_RESET_ENTITY,
                )
                .order_by(SyncRun.started_at.desc())
            )
            seen: set[str] = set()
            for (run,) in rows:
                if run.connector not in seen:
                    result[run.connector] = run
                    seen.add(run.connector)
    except Exception:
        pass
    return result


async def _attention(company_id: str, platform: str) -> list[dict]:
    """Records waiting on a person for one connector. The page still renders
    when the list cannot be read; the failure is logged."""
    from celerp.connectors.sync_runner import attention_entries
    try:
        return await attention_entries(company_id, platform)
    except Exception:
        log.warning("could not read the attention list for %s", platform, exc_info=True)
        return []


def _open_attention_count(entries: list[dict]) -> int:
    """Entries not yet marked reconciled."""
    return sum(1 for e in entries if not e.get("reconciled"))


def _open_attention_by_entity(entries: list[dict]) -> dict[str, int]:
    """Entries not yet marked reconciled, counted per entity."""
    counts: dict[str, int] = {}
    for e in entries:
        if not e.get("reconciled"):
            counts[e.get("entity", "")] = counts.get(e.get("entity", ""), 0) + 1
    return counts


def _refusal(exc: Exception) -> str:
    """What a refused connector change tells the user: the ownership reason, or the
    API's reason when the caller's access changed before the write (403)."""
    return str(getattr(exc, "detail", None) or exc)


def _request_company_id(request: Request) -> str:
    """Return the API-verified company id cached by the permission gate."""
    company = getattr(request.state, "auth_company", None)
    company_id = company.get("id") if isinstance(company, dict) else None
    if not company_id:
        raise RuntimeError(t("error.company_unavailable"))
    return str(company_id)


def get_connector(platform: str):
    """The connector registered as ``platform``; imported where used, as the registry is
    protected."""
    from celerp.connectors.registry import get
    return get(platform)


async def _get_connector_config(company_id: str, connector: str):
    """Return company-owned state, adopting a lone legacy row safely."""
    import sqlalchemy as sa
    from celerp.config import ensure_instance_id
    from celerp.connectors.ownership import ConnectorOwnershipError, claim_connector_ownership
    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    from celerp.models.connector_config import ConnectorConfig

    async with get_session_ctx() as session:
        row = await session.scalar(
            sa.select(ConnectorConfig).where(
                ConnectorConfig.company_id == str(company_id),
                ConnectorConfig.connector == connector,
            ).limit(1)
        )
        if row is not None:
            return row

        legacy_id = ensure_instance_id()
        companies = (await session.execute(sa.select(Company.id).limit(2))).scalars().all()
        if (
            legacy_id != str(company_id)
            and len(companies) == 1
            and str(companies[0]) == str(company_id)
        ):
            try:
                row = await claim_connector_ownership(
                    session, company_id, connector, create=False
                )
                await session.commit()
                return row
            except ConnectorOwnershipError:
                await session.rollback()
        return None


# How each connector is connected when not by OAuth: an API key, or (Stripe) the account
# already connected for card payments.
_AUTH_TYPES = {"woocommerce": "api_key", CELERP: "api_key", STRIPE: "payments_account"}


def _local_connector_entry(platform: str) -> dict:
    """Build display metadata for a locally known connector."""
    connector = get_connector(platform)
    category = getattr(connector.category, "value", connector.category)
    return {
        "id": platform,
        "name": connector.display_name,
        "category": category,
        "auth_type": "store_link" if connector.connects_by_link else _AUTH_TYPES.get(platform, "oauth"),
        "connected": False,
        "entities": [
            key for key, flow in connector.entity_flows.items() if flow.inbound or flow.outbound
        ],
    }


def _store_linked(view: dict | None) -> bool:
    """Whether the link *view* names a linked store: the one answer to "is a store linked",
    read by the link panel and by the card's status alike."""
    return bool(view and view.get("shop"))


async def _with_link_state(token: str, entry: dict) -> dict:
    """*entry*, a store link's `connected` taken from the link view, so the card's badge,
    steps and actions agree with the panel on both rails. When Celerp Connect cannot say,
    the entry stays as it is."""
    if entry.get("auth_type") != "store_link":
        return entry
    from ui.api_client import APIError, shopify_link
    try:
        view = await shopify_link(token)
    except APIError:
        return entry
    return {**entry, "connected": _store_linked(view)}


async def _catalog_entry(catalog: list, platform: str, token: str) -> dict:
    """The catalog's entry for *platform*, or its local entry when the catalog has none
    (no Connect plan: the relay lists nothing), its link state from the link view."""
    entry = next((c for c in catalog if c["id"] == platform), None) or _local_connector_entry(platform)
    return await _with_link_state(token, entry)


async def _owned_connector_configs(company_id: str) -> list:
    """Return connector configuration rows owned by the current company."""
    import sqlalchemy as sa
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    async with get_session_ctx() as session:
        return list((await session.execute(
            sa.select(ConnectorConfig).where(
                ConnectorConfig.company_id == str(company_id)
            )
        )).scalars().all())


async def _kickoff_connector_sync(company_id: str, platform: str, token: str) -> None:
    """Start the connector's canonical sync plan in the API process."""
    from ui.api_client import start_connector_sync
    result = await start_connector_sync(token, platform)
    if not result.get("ok"):
        raise RuntimeError(refusal_text(result.get("detail")) or "Could not start connector sync")


# "How it works" steps per connector. Values are i18n keys resolved at render time
# (see _connector_card), so the steps translate to the request language. The shared
# accounting-sync step (quickbooks + xero) reuses one key.
_HOW_IT_WORKS: dict[str, list[str]] = {
    "shopify": [
        "connectors.how_shopify_1",
        "connectors.how_shopify_2",
        "connectors.how_shopify_3",
    ],
    "woocommerce": [
        "connectors.how_woocommerce_1",
        "connectors.how_woocommerce_2",
        "connectors.how_woocommerce_3",
    ],
    "quickbooks": [
        "connectors.how_quickbooks_1",
        "connectors.how_quickbooks_2",
        "connectors.how_accounting_sync",
    ],
    "xero": [
        "connectors.how_xero_1",
        "connectors.how_xero_2",
        "connectors.how_accounting_sync",
    ],
}

# Sync entity types -> display-label i18n key, resolved at render time (see
# _entity_label). Common entities reuse existing app-wide labels; push-direction and
# products get connector-scoped keys. The raw entity value stays canonical elsewhere.
_ENTITY_LABELS: dict[str, str] = {
    "products": "connectors.entity_products",
    "subscriptions": "connectors.flow_subscriptions",
    "payouts": "connectors.flow_payouts",
    "orders": "dashboard.orders",
    "contacts": "dashboard.contacts",
    "inventory": "nav.inventory",
    "journals": "connectors.entity_journals",
    "period_lock": "connectors.entity_period_lock",
    "products_out": "connectors.entity_products_out",
    "contacts_out": "dashboard.contacts",
    "journals_out": "connectors.entity_journals_out",
    "invoices_out": "connectors.entity_invoices_out",
    "documents_out": "connectors.entity_documents_out",
    "inventory_out": "connectors.entity_inventory_out",
    "attachments_out": "connectors.entity_attachments_out",
    # Kinds of record a connection sets a direction for.
    "stock": "connectors.flow_stock",
    "customers": "connectors.flow_customers",
    "invoices": "connectors.flow_invoices",
    "documents": "connectors.flow_documents",
    "attachments": "connectors.flow_attachments",
}


def _entity_label(platform: str, entity: str, lang: str = "en") -> str:
    """Translated display label for a sync entity type, resolved at render time. A sync
    that comes in reads as the kind of record the connector sets its direction on (Stripe's
    journals sync is its Payouts), so the card names it as the direction picker does;
    a push keeps its own label. Unknown entities degrade honestly to their raw value."""
    from celerp.connectors.base import entity_flow_label, flow_of
    try:
        flow = flow_of(get_connector(platform), entity) if entity in INBOUND_ENTITIES else None
    except KeyError:
        flow = None
    if flow is not None:
        return entity_flow_label(flow, lang)
    key = _ENTITY_LABELS.get(entity)
    return t(key, lang) if key else entity

_ENTITY_ORDER = [*INBOUND_ENTITIES, *OUTBOUND_ENTITIES]


async def _entity_runs(company_id: str, connector: str) -> dict:
    """Latest SyncRun per entity for a connector (entity -> SyncRun). Used by the detail
    view and the polling status fragment."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    out: dict = {}
    try:
        async with get_session_ctx() as session:
            rows = await session.execute(
                sa.select(SyncRun)
                .where(
                    SyncRun.company_id == company_id,
                    SyncRun.connector == connector,
                    SyncRun.entity != CONNECTOR_RESET_ENTITY,
                )
                .order_by(SyncRun.started_at.desc())
            )
            for (run,) in rows:
                out.setdefault(run.entity, run)
    except Exception:
        pass
    return out


def _any_in_progress(runs: dict) -> bool:
    """True if any entity has an unfinished (in-progress) run."""
    return any(getattr(r, "finished_at", True) is None for r in runs.values())


def _overall_status(runs: dict) -> str:
    """Aggregate status across entities (for the completion toast)."""
    statuses = {getattr(r, "status", "") for r in runs.values()}
    if "failed" in statuses:
        return "failed"
    if "partial" in statuses:
        return "partial"
    return "success"


def _sync_complete_toast(runs: dict, attention: list[dict], service: str,
                         lang: str = "en") -> tuple[str, str]:
    """The toast for a finished sync, and its kind: a sync that finished with records
    still waiting on a person says how many, so it never reads as all done."""
    if _overall_status(runs) == "failed":
        return t("connectors.sync_failed", lang, service=service), "error"
    if (waiting := _open_attention_count(attention)):
        return t("connectors.sync_complete_attention", lang, n=waiting), "warning"
    return t("connectors.sync_complete", lang), "success"


def _status_badge_for(status: str, lang: str = "en", has_reasons: bool = False,
                      attention: int = 0) -> FT:
    """Status badge; a Failed or Issues badge with reasons links to them below the table.
    A sync that finished with ``attention`` records waiting on a person says Needs
    attention with the count, linked to the list."""
    if status == "success" and attention:
        return A(t("connectors.status_needs_attention", lang, n=attention),
                 href=f"#{_ATTENTION_ID}", cls="badge badge--draft")
    cls = {"success": "badge--active", "partial": "badge--draft",
           "failed": "badge--overdue", "running": "badge--inactive"}.get(status, "badge--inactive")
    label = {"success": t("connectors.status_ok", lang), "partial": t("connectors.status_partial", lang),
             "failed": t("connectors.status_failed", lang), "running": t("connectors.syncing", lang)}.get(
        status, status or "-")
    if has_reasons and status in ("failed", "partial"):
        return A(label, href=f"#{_SYNC_REASONS_ID}", cls=f"badge {cls}")
    return Span(label, cls=f"badge {cls}")


def _entity_status_table(platform: str, runs: dict, lang: str = "en", attention: dict[str, int] | None = None) -> FT:
    """Per-entity sync status table. Shared by the detail view and the polling fragment.
    ``attention`` counts each entity's records still waiting on a person."""
    attention = attention or {}
    present = [e for e in _ENTITY_ORDER if e in runs]
    if not present:
        return P(t("connectors.never_synced", lang), cls="empty-state-msg")
    rows = []
    for e in present:
        r = runs[e]
        running = getattr(r, "finished_at", None) is None
        when = t("connectors.syncing", lang) if running else relative_time(r.finished_at.isoformat())
        counts = "…" if running else _changes(r, lang)
        errs = list(getattr(r, "errors", None) or [])
        rows.append(Tr(
            Td(_entity_label(platform, e, lang)),
            Td(when),
            Td(_status_badge_for("running" if running else r.status, lang, has_reasons=bool(errs),
                                 attention=attention.get(e, 0))),
            Td(counts),
            Td(str(len(errs)) if errs else "--", cls="cell--number"),
            cls="data-row",
        ))
    return Table(
        Thead(Tr(Th(t("connectors.entity", lang)), Th(t("connectors.last_sync", lang)),
                 Th(t("connectors.status", lang)),
                 Th(t("connectors.changes_header", lang)),
                 Th(t("connectors.issues_header", lang), cls="cell--number"))),
        Tbody(*rows),
        cls="data-table",
    )


def _cell(value) -> str:
    """A value as a table cell shows it: ``--`` when there is none."""
    return "--" if value in (None, "") else str(value)


# The reasons a record did not come in that themselves say what to do and what the next sync does.
_SAYS_WHAT_TO_DO = frozenset({"connectors.record_unreadable", "connectors.attention_figure_missing",
                              "connectors.attention_reread_refused"})


def _attention_item(platform: str, entry: dict, lang: str = "en", error: str | None = None) -> FT:
    """One record waiting on a person. A change only a person can reconcile
    (it carries a signature) offers Mark reconciled, and Undo once marked or while an earlier
    mark on it still counts (marked: a Stripe balance move listed again); an order whose
    number another record holds links to that record and also offers Import as the next
    free number; one the import kept as a draft (its ``entity_id``, such as an invoice waiting
    for an exchange rate) links to that draft; one the lock date holds links to Period lock.
    ``error`` explains why the
    last action did not apply."""
    from celerp.connectors.upsert import STOCK_HELD, STOCK_UNKNOWN, UNWRITTEN, VALUES_KEPT

    record_id = str(entry.get("id", ""))
    # A button redraws its own row: records of two kinds can carry the same number.
    common = {"hx_target": "closest li", "hx_swap": "outerHTML"}
    action = Span()
    held = entry.get("number_held")
    if entry.get("signature"):
        url = f"/settings/connectors/{platform}/attention/{record_id}/reconciled"
        undo = Button(t("btn.undo", lang) if entry.get("reconciled") else t("connectors.attention_undo_mark", lang),
                      cls="btn btn--xs btn--outline", hx_delete=url, **common)
        if entry.get("reconciled"):
            action = Span(
                # A Stripe balance move never changes, so its mark has no "until it changes".
                " ", Em(t("connectors.stripe_balance_reconciled" if platform == STRIPE
                          else "connectors.attention_reconciled", lang)), " ", undo,
            )
        else:
            action = Span(" ", Button(
                t("connectors.attention_mark_reconciled", lang),
                cls="btn btn--xs btn--outline", hx_post=url,
                hx_vals=hx_vals({"signature": entry["signature"]}), **common,
            ), *((" ", Button(
                t("connectors.attention_import_as", lang, number=held["next_number"]),
                cls="btn btn--xs btn--outline",
                hx_post=f"/settings/connectors/{platform}/attention/{record_id}/import-next",
                hx_vals=hx_vals({"signature": entry["signature"]}), **common,
            )) if held else ()), *((" ", undo) if entry.get("marked") else ()))
    if entry.get("kind") == "conflict":
        url = f"/settings/connectors/{platform}/attention/{record_id}/resolve"
        service = get_connector(platform).display_name
        action = Span(
            Ul(*[Li(t(f"connectors.conflict_field_{key}", lang), ": ",
                    t("connectors.conflict_values", lang, service=service,
                      celerp=_cell(both.get("celerp")), remote=_cell(both.get("remote"))))
                 for key, both in (entry.get("fields") or {}).items()]),
            Button(t("connectors.conflict_keep_store", lang, service=service),
                   cls="btn btn--xs btn--outline", hx_post=url,
                   hx_vals=hx_vals({"keep": "store"}), **common),
            " ",
            Button(t("connectors.conflict_keep_celerp", lang),
                   cls="btn btn--xs btn--outline", hx_post=url,
                   hx_vals=hx_vals({"keep": "celerp"}), **common),
            # A new sell unit comes with the quantity in that unit, which the item edit takes.
            *((" ", A(t("connectors.conflict_sell_by_on_item", lang),
                      href=safe_url(f"/inventory/{entry['entity_id']}")))
              if "sell_by" in (entry.get("fields") or {}) and entry.get("entity_id") else ()),
        )
    from ui.components.shell import flash
    locked = Span(" ", t("connectors.attention_locked", lang), " ",
                  A(t("page.period_lock", lang), href=PERIOD_LOCK_PATH)) if entry.get("locked") else Span()
    # The document that holds the number, or the draft the import kept for a person to finish.
    opens = (held["holder"], held["holder_id"]) if held else (
        (entry.get("label", record_id), entry["entity_id"])
        if entry.get("kind") != "conflict" and str(entry.get("entity_id") or "").startswith("doc:") else None)
    holder = Span(" ", A(t("connectors.attention_open_holder", lang, holder=opens[0]),
                         href=safe_url(doc_href(opens[1])))) if opens else Span()
    label = Strong(str(entry.get("label", record_id)))
    if entry.get("kind") == STOCK_UNKNOWN:  # its quantity is set on the item
        label = A(label, href=safe_url(f"/inventory/{entry['entity_id']}"))
    reason = entry.get("reason", "")
    if entry.get("kind") == UNWRITTEN and not entry.get("reconciled") and not (
            isinstance(reason, dict) and reason.get("message_key") in _SAYS_WHAT_TO_DO):
        action = Span(" ", t("connectors.attention_retried", lang, service=get_connector(platform).display_name), action)
    kept = Span()
    if entry.get(STOCK_HELD) and not entry.get("reconciled"):
        kept = Span(" ", t("connectors.attention_stock_held", lang, service=get_connector(platform).display_name))
    if entry.get(VALUES_KEPT):  # the first sync's choice, which a later sync does not act on
        label = A(label, href=safe_url(f"/inventory/{entry[VALUES_KEPT]}"))
        kept = Span(" ", t("connectors.attention_celerp_values_kept", lang,
                           service=get_connector(platform).display_name))
    if entry.get("doc_id"):  # the imported document the reason is about
        label = A(label, href=safe_url(doc_href(entry["doc_id"])))
    return Li(
        label, ": ", refusal_text(reason),
        holder, locked, action, kept, flash(error) if error else Span(),
    )


def _attention_list(platform: str, entries: list[dict], lang: str = "en") -> FT:
    """Records the connector could not import and is holding for a person (an
    order whose customer or product is missing, a refund to reconcile, or a record
    the receiving company could not take, named by its number or name). The
    list is kept until a sync produces a new one, so a failed run never hides it.
    Orders a person marked reconciled sit in a collapsed section under the open
    ones, with Undo, until the order changes in the store."""
    if not entries:
        return Span()
    open_entries = [e for e in entries if not e.get("reconciled")]
    reconciled = [e for e in entries if e.get("reconciled")]
    # Stripe's balance moves sit under their own heading, with what they add up to.
    moves = [e for e in open_entries if platform == STRIPE and str(e.get("id") or "").startswith("txn_")]
    records = [e for e in open_entries if e not in moves]

    def section(key: str, rows: list[dict], *above: FT) -> FT:
        return Div(P(t(key, lang), cls="settings-section-title"), *above,
                   Ul(*[_attention_item(platform, e, lang) for e in rows])) if rows else Span()

    return Div(
        # A store connector holds orders; Stripe, Celerp and the accounting apps hold other records too.
        section("connectors.attention_header" if platform not in ("celerp", STRIPE, "quickbooks", "xero")
                and all(e.get("entity", "orders") == "orders" for e in records)
                else "connectors.attention_header_records", records),
        section("connectors.attention_header_balance_moves", moves, _stripe_unrecorded_totals(moves, lang)),
        # Undoing a mark under Reconciled redraws the totals in place, so they always have a place.
        _stripe_unrecorded_totals([], lang) if platform == STRIPE and not moves else Span(),
        Details(
            Summary(t("connectors.attention_reconciled_header", lang, n=len(reconciled)),
                    cls="text-muted mt-md"),
            Ul(*[_attention_item(platform, e, lang) for e in reconciled]),
        ) if reconciled else Span(),
        id=_ATTENTION_ID,
        cls="connector-attention",
    )


_STRIPE_TOTALS_ID = "stripe-unrecorded-totals"


def _stripe_unrecorded_totals(open_entries: list[dict], lang: str, **attrs) -> FT:
    """One line per currency for the Stripe balance moves listed for a person to record and
    not yet marked reconciled: how many, and what they add to or take from the Stripe balance
    that the books do not show yet."""
    from celerp.services.money import money_total
    from celerp.services.payments import signed_stripe_amount

    nets: dict[str, list[int]] = {}
    for e in open_entries:
        move = e.get("move")
        if move and e.get("signature"):
            nets.setdefault(str(move[CURRENCY]).upper(), []).append(int(move["net"]))
    return Div(*[P(t("connectors.stripe_balance_unrecorded_total", lang, n=len(moves), currency=currency,
                     total=signed_stripe_amount(int(money_total(moves)), currency)),
                   cls="text-muted")
                 for currency, moves in sorted(nets.items())], id=_STRIPE_TOTALS_ID, **attrs)


def _connector_status_view(
    platform: str, runs: dict, lang: str = "en", force_poll: bool = False,
    attention: list[dict] = (),
) -> FT:
    """Status table wrapped in a self-re-triggering container. While a sync is in progress
    (or force_poll, right after kicking one off) the fragment re-fetches itself every 2s
    via the one-shot `load delay` idiom - fine here because the polled endpoint is the
    local app, so requests succeed and each swap re-arms the trigger (an `every` trigger
    is needed only where a request can fail mid-poll, as in the modules restart panel);
    when all entities are terminal it renders WITHOUT the trigger, stopping the poll.
    aria-live announces it."""
    polling = force_poll or _any_in_progress(runs)
    attrs: dict = {}
    if polling:
        attrs = {"hx_get": f"/settings/connectors/{platform}/status?polling=1",
                 "hx_trigger": "load delay:2s", "hx_swap": "outerHTML"}
    return Div(
        _entity_status_table(platform, runs, lang, _open_attention_by_entity(attention)),
        _sync_reasons(runs, platform, lang),
        _attention_list(platform, list(attention), lang),
        id=f"connector-status-{platform}",
        cls="connector-status-view",
        **{"aria-live": "polite"},
        **attrs,
    )


def _deposit_select_row(cid: str, current: str, bank_accounts: list[dict], lang: str = "en") -> FT:
    """Which account payments recorded from this store's orders are booked to.
    Blank keeps the company's online-payments default; the searchable list is
    the same active bank accounts the payments settings page offers."""
    from ui.components.table import searchable_select

    options = [("", t("connectors.deposit_default", lang))] + [
        (ba.get("chart_account_code", ""),
         f"{ba.get('chart_account_code', '')} - {ba.get('bank_name', '')}")
        for ba in bank_accounts
    ] + [("__new__", t("acct.add_bank_account", lang))]
    return Div(
        Span(t("connectors.deposit_label", lang) + ": ", cls="connector-label"),
        searchable_select(
            "woocommerce_deposit_account", options, value=current,
            aria_label=t("connectors.deposit_label", lang),
            hx_post=f"/settings/connectors/{cid}/deposit-account",
            hx_trigger="change",
            hx_target=f"#connector-deposit-{cid}",
            hx_swap="outerHTML",
        ),
        id=f"connector-deposit-{cid}",
        cls="connector-deposit-select",
    )


def _connector_detail_body(
    c: dict, runs: dict, config, lang: str = "en", deposit: dict | None = None,
    attention: list[dict] = (),
) -> FT:
    """The reusable detail body (header actions + config + live status table). Used by the
    full-page detail route. ``deposit`` ({"current", "bank_accounts"}) renders the
    payment deposit account row for stores whose orders record payments."""
    cid = c["id"]
    category = c.get("category", "website")
    frequency = config.sync_frequency if config else _DEFAULT_FREQUENCY.get(category, SyncFrequency.MANUAL).value

    sync_btn = Button(
        Span(t("connectors.sync_now", lang)), Span(cls="btn-spinner"),
        cls="btn btn--sm btn--primary",
        hx_post=f"/settings/connectors/{cid}/sync",
        hx_target=f"#connector-status-{cid}",
        hx_swap="outerHTML",
        hx_disabled_elt="this",
    )
    disconnect_btn = Button(
        t("connectors.disconnect", lang),
        cls="btn btn--sm btn--outline btn--danger",
        hx_delete=f"/settings/connectors/{cid}/disconnect?redirect=1",
        hx_confirm=_disconnect_confirm(cid, lang, kept=_links_holding_store_values(config)),
        hx_target=f"#connector-disconnect-result-{cid}",
        hx_swap="innerHTML",
    )
    config_rows = [_entity_direction_rows(
        cid, config.entity_directions if config else {}, lang, detail=True)]
    if category == ConnectorCategory.ACCOUNTING.value:
        config_rows.append(_frequency_select(cid, frequency, lang, detail=True))
    if deposit is not None:
        config_rows.append(_deposit_select_row(cid, deposit["current"], deposit["bank_accounts"], lang))

    if config is not None and config.first_sync_state in (None, "pending"):
        sync_btn = _first_sync_link(cid, lang)
    return Div(
        _connect_lapsed_notice(cid, config, lang),
        (c.get("stripe_account") or (Span(),))[0],
        c.get("stripe_books") or Span(),
        c.get("stripe_opening") or Span(),
        Div(sync_btn, disconnect_btn, cls="connector-action-area"),
        Div(id=f"connector-disconnect-result-{cid}"),
        Div(*config_rows, cls="connector-connected-details"),
        P(t("connectors.status", lang), cls="settings-section-title"),
        _connector_status_view(cid, runs, lang, attention=attention),
        P(A(t("connectors.view_synced"), href=f"/inventory?source={cid}",
            cls="btn btn--sm btn--outline"), cls="connector-synced-link"),
        cls="settings-card",
    )


async def _stripe_account(token: str, lang: str) -> tuple[FT, bool]:
    """The Stripe account Stripe sync uses, read from the relay at each render, and whether
    sync can be turned on for it. While card payments for another company go to the account,
    why sync cannot run here (Turn on still answers with that reason). With none connected,
    how to connect one on the Payments page; when the relay cannot say, its reason."""
    from ui.api_client import APIError, raise_if_signed_out, stripe_account

    try:
        account = await stripe_account(token)
    except APIError as e:
        raise_if_signed_out(e)
        return P(refusal_text(e.detail), cls="flash flash--warning"), False
    if account is None:
        return Div(
            P(t("connectors.stripe_connect_intro", lang)),
            A(t("connectors.stripe_connect", lang), href="/settings/payments", cls="btn btn--sm btn--primary"),
            cls="connector-stripe-account",
        ), False
    name = account.get("name") or t("connectors.stripe_name_unavailable", lang)
    shared = account.get("shared")
    return Div(
        P(t("connectors.stripe_uses_account", lang, name=name, account=account.get(ACCOUNT) or "")),
        P(refusal_text(shared), cls="flash flash--warning") if shared else Span(),
        P(t("connectors.stripe_switch_hint", lang), cls="settings-hint"),
        cls="connector-stripe-account",
    ), True


async def _stripe_views(token: str, lang: str) -> dict:
    """What the Stripe card shows beside its status, each read at render: the account sync
    uses, the accounts its money books to and the opening balance check."""
    return {"stripe_account": await _stripe_account(token, lang),
            "stripe_books": await _stripe_books(token, lang),
            "stripe_opening": await _stripe_opening(token, lang)}


async def _stripe_books(token: str, lang: str) -> FT:
    """The three accounts Stripe money books to, read at each render, each linked to where
    it is chosen: the Stripe balance (the deposit account, blank meaning the default
    deposit account) and the payout bank on the Payments page, the fees on the posting
    accounts. "--" when one is unset or cannot be read."""
    from celerp.accounting_roles import ROLE_LABELS, AccountRole, account_label
    from ui.api_client import APIError, get_bank_accounts, get_company, get_posting_accounts
    from ui.components.table import bank_account_labels
    from ui.i18n import role_label
    from ui.routes.settings_payments import BOOKS_CELLS

    try:
        company = await get_company(token)
        banks = bank_account_labels((await get_bank_accounts(token, include_inactive=True)).get("items"))
    except APIError:
        company, banks = None, {}
    try:
        roles = (await get_posting_accounts(token)).get("roles", [])
    except APIError:
        roles = []
    fee_role = AccountRole.ONLINE_PAYMENT_FEES
    fees = next((r for r in roles if r.get("role") == fee_role.value), {})

    def line(label: str, link: FT) -> FT:
        return P(Span(f"{label}: "), link, cls="settings-hint")

    deposit = (company or {}).get(ONLINE_DEPOSIT_ACCOUNT_KEY) or ""
    payout = (company or {}).get("stripe_payout_bank") or ""
    blank_deposit = t("pay.deposit_default_option", lang) if company is not None else ""
    return Div(
        line(t(BOOKS_CELLS[ONLINE_DEPOSIT_ACCOUNT_KEY], lang),
             A((banks.get(deposit, deposit) if deposit else blank_deposit) or "--", href="/settings/payments")),
        line(t(BOOKS_CELLS["stripe_payout_bank"], lang), A(banks.get(payout, payout) or "--", href="/settings/payments")),
        line(role_label(fee_role.value, ROLE_LABELS[fee_role]),
             A(account_label(fees) if fees.get("code") else "--", href="/settings/accounting?tab=posting-accounts")),
        cls="connector-stripe-books",
    )


async def _stripe_opening(token: str, lang: str, result: FT | None = None) -> FT:
    """The Stripe balance on the day before the connection's first import day (the opening
    balance date, or the day before a later import-from date) beside the Stripe bank's books, read at
    each render, with a button that sets the opening figure that makes them agree. The
    figure and date the button carries are checked against a fresh read when it is pressed.
    Setting it or undoing it redraws this block with ``result``, the answer, under the
    figures, so the books figure shown is the one after the change."""
    from ui.api_client import APIError, stripe_opening_balance

    try:
        answer = await stripe_opening_balance(token)
    except APIError:
        return Div(result, id="stripe-opening") if result is not None else Span()
    day, balances = answer.get("date"), answer.get("balances")
    if balances is None:
        rows = [P(_opening_unavailable(answer, lang))]
    else:
        rows = []
        for row in balances:
            books = row.get("books")
            parts = [Span(t("connectors.stripe_balance_on", lang, date=day, figure=row["figure"],
                            currency=row[CURRENCY], books=books if books is not None else "--"))]
            if row.get("amount") is not None and books != row["figure"]:
                parts.append(Button(
                    t("connectors.stripe_set_opening", lang), cls="btn btn--sm btn--outline",
                    hx_post="/settings/connectors/stripe/opening-balance", **_OPENING_TARGET,
                    hx_vals=hx_vals({"bank_id": row["bank_id"], "amount": row["amount"], "date": day,
                                     "key": uuid.uuid4().hex})))
            rows.append(P(*parts))
    if not rows and result is None:
        return Span()
    return Div(*rows, Div(result, id="stripe-opening-result"), id="stripe-opening", cls="connector-stripe-opening")


_OPENING_TARGET = {"hx_target": "#stripe-opening", "hx_swap": "outerHTML"}


def _opening_unavailable(answer: dict, lang: str | None = None) -> str:
    """Why the Stripe balance on the opening balance date cannot be shown: the reason the
    answer gives, else that Stripe cannot say right now."""
    return (refusal_text(answer.get("reason"))
            or t("connectors.stripe_balance_unavailable", lang, date=answer.get("date")))


def _opening_form(form) -> tuple[str, "Decimal", str] | None:
    """The bank id, amount and key of a Set as opening balance (or Undo) press, each
    checked; None when one is missing or not what the button sends. A date, when sent,
    must be a date; the date used is always the company's own."""
    from datetime import date

    from celerp.services.money import money_number

    try:
        bank_id = str(uuid.UUID(str(form.get("bank_id", ""))))
        if "date" in form:
            date.fromisoformat(str(form.get("date")))
    except ValueError:
        return None
    if (amount := money_number(str(form.get("amount", "")))) is None:
        return None
    key = str(form.get("key", "")).strip()
    if not amount.is_finite() or not key:
        return None
    return bank_id, amount, key


def _connect_lapsed_notice(cid: str, config, lang: str) -> FT:
    """While Celerp Connect has ended a store connection is paused: say so, and how to
    resume it, where it cannot be missed."""
    if config is None or getattr(config, "connect_lapsed_at", None) is None:
        return Span()
    from ui.components.cloud_gate import commercial_cta
    href, label = commercial_cta("subscribe", "cloud", t("btn.get_connect", lang), lang)
    return Div(
        P(t("connectors.connect_lapsed", lang, service=get_connector(cid).display_name)),
        A(label, href=safe_url(href), target="_blank", cls="btn btn--sm btn--primary"),
        cls="flash flash--warning connector-entitlement-cta",
    )


async def _first_sync_summary(token: str, platform: str, config, lang: str) -> FT:
    """What the connection's first sync did, once it started, and the changes waiting to
    be sent to the store; the page still renders when it cannot be read, saying so."""
    if config is None:
        return ""
    from ui.api_client import APIError, get_first_sync_summary
    from ui.routes.settings_connectors_first_sync import first_sync_summary_card

    try:
        return first_sync_summary_card(platform, await get_first_sync_summary(token, platform), lang)
    except APIError as exc:
        return P(refusal_text(exc.detail) or str(exc.detail), cls="flash flash--warning")


def _first_sync_link(cid: str, lang: str) -> FT:
    """A connection's one next step until its first sync starts."""
    return A(t("connectors.review_first_sync", lang), href=f"/settings/connectors/{cid}/first-sync",
             cls="btn btn--sm btn--primary")


def _links_holding_store_values(config) -> int:
    return config.links_holding_store_values if config is not None else 0


def _disconnect_confirm(platform: str, lang: str, *, anyway: bool = False, kept: int = 0) -> str:
    """What a Disconnect asks before it goes. The accountant connection has no store and
    no webhooks, so it asks in its own words. ``kept``: items still holding values the
    first sync took from the store; disconnecting forgets its undo record, so it says so."""
    key = "disconnect_anyway_confirm" if anyway else "disconnect_confirm"
    text = t(f"connectors.{'peer_' if platform == 'celerp' else ''}{key}", lang)
    if not kept:
        return text
    service = get_connector(platform).display_name
    return f"{text} {t('connectors.disconnect_keeps_store_values', lang, n=kept, service=service)}"


def _disconnect_failed(
    result: dict, lang: str, *, platform: str, force: bool, retry: str, target: str, swap: str,
    **wrapper,
) -> FT:
    """The outcome of a disconnect that changed nothing. Unless it was already
    forced, it offers to disconnect anyway, with a warning."""
    detail = refusal_text(result.get("detail")) or result.get("error") or "disconnect_failed"
    return Div(
        Span(t("connectors.disconnect_failed", lang, detail=detail), cls="flash flash--warning"),
        *([] if force else [Button(
            t("connectors.disconnect_anyway", lang),
            cls="btn btn--danger btn--sm",
            hx_delete=retry,
            hx_target=target,
            hx_swap=swap,
            hx_confirm=_disconnect_confirm(platform, lang, anyway=True),
        )]),
        **wrapper,
    )


def _cancel_claim_button(cid: str, lang: str) -> FT:
    """Cancel on a connection this company started but never finished: the disconnect
    releases the company's claim, so another company of the installation can connect."""
    return Button(
        t("btn.cancel", lang),
        cls="btn btn--sm btn--outline",
        hx_delete=f"/settings/connectors/{cid}/disconnect",
        hx_target=f"#connector-card-{cid}",
        hx_swap="outerHTML",
    )


def _connector_card(
    c: dict,
    last_run,
    relay_url: str,
    instance_id: str,
    config=None,
    lang: str = "en",
    attention: int = 0,
) -> FT:
    cid = c["id"]
    coming_soon = c.get("status") == "coming-soon"
    connected = c.get("connected", False)
    ownership = c.get("ownership")
    ambiguous = ownership == "ambiguous"
    # An authorization this company started that never finished: the company owns the
    # claim, and Cancel releases it. A store link's claim is the link panel's to show.
    pending = config is not None and not connected and not ambiguous and c.get("auth_type") == "oauth"
    category = c.get("category", "website")
    name = c.get("name", cid)
    description = c.get("description", "")
    entities = c.get("entities", [])

    frequency = config.sync_frequency if config else _DEFAULT_FREQUENCY.get(category, SyncFrequency.MANUAL).value

    # ── Status badge ──────────────────────────────────────────────────────────
    if connected:
        status_badge = Span("● " + t("connectors.connected", lang), cls="connector-badge connector-badge--connected")
    elif pending:
        status_badge = Span("◐ " + t("connectors.pending_title", lang), cls="connector-badge connector-badge--idle")
    elif coming_soon:
        status_badge = Span(t("connectors.coming_soon", lang), cls="connector-badge connector-badge--soon")
    else:
        status_badge = Span(status_icon("hourglass"), " ", t("connectors.not_connected", lang),
                            cls="connector-badge connector-badge--idle")

    # ── Synced entities pills ─────────────────────────────────────────────────
    entity_pills = Div(
        *[Span(_entity_label(cid, e, lang), cls="connector-entity-pill") for e in entities],
        cls="connector-entity-row",
    )

    # ── How it works steps ────────────────────────────────────────────────────
    steps = _HOW_IT_WORKS.get(cid, [])
    steps_section = Ol(
        *[Li(t(s, lang), cls="connector-step") for s in steps],
        cls="connector-steps",
    ) if steps and not connected else Span()

    # ── Connected details ─────────────────────────────────────────────────────
    connected_details = Span()
    if connected:
        sync_info = _last_sync_info(last_run, attention, href=f"/settings/connectors/{cid}")
        paused = _connect_lapsed_notice(cid, config, lang)
        dir_row = _entity_direction_rows(cid, config.entity_directions if config else {}, lang)
        freq_row = _frequency_select(cid, frequency, lang) if category == ConnectorCategory.ACCOUNTING.value else Span()
        connected_details = Div(
            Div(
                Span(t("connectors.last_sync", lang) + ": ", cls="connector-meta-label"),
                Div(sync_info, id=f"connector-sync-info-{cid}", cls="connector-meta-value"),
                cls="connector-meta-row",
            ),
            paused,
            dir_row,
            freq_row,
            cls="connector-connected-details",
        )

    # ── Action area ───────────────────────────────────────────────────────────
    if coming_soon:
        action_area = Div(
            Span(t("connectors.coming_soon", lang), cls="connector-badge connector-badge--soon"),
            cls="connector-action-area",
        )
    elif connected:
        action_area = Div(
            _first_sync_link(cid, lang) if config is not None and config.first_sync_state in (None, "pending")
            else A(
                t("connectors.open", lang),
                href=f"/settings/connectors/{cid}",
                cls="btn btn--sm btn--primary",
            ),
            Button(
                t("connectors.disconnect", lang),
                cls="btn btn--sm btn--outline btn--danger",
                hx_delete=f"/settings/connectors/{cid}/disconnect",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                hx_confirm=_disconnect_confirm(cid, lang, kept=_links_holding_store_values(config)),
            ),
            cls="connector-action-area",
        )
    elif ownership == "unassigned":
        action_area = Div(
            P(
                t("connectors.unassigned" if c.get("can_reset") else "connectors.unassigned_ask_owner", lang),
                cls="flash flash--warning",
            ),
            *([Button(
                t("connectors.reset", lang),
                cls="btn btn--sm btn--outline btn--danger",
                hx_delete=f"/settings/connectors/{cid}/reset",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                hx_confirm=t("connectors.reset_confirm", lang),
            )] if c.get("can_reset") else []),
            cls="connector-action-area",
        )
    elif ambiguous:
        action_area = Div(
            P(t("connectors.ambiguous", lang), cls="flash flash--warning"),
            *([Button(
                t("connectors.disconnect", lang),
                cls="btn btn--sm btn--outline btn--danger",
                hx_delete=f"/settings/connectors/{cid}/disconnect",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                hx_confirm=_disconnect_confirm(cid, lang, kept=_links_holding_store_values(config)),
            )] if c.get("local_claim") else []),
            cls="connector-action-area",
        )
    elif c.get("auth_type") == "payments_account":
        account_view, can_turn_on = c.get("stripe_account") or (Span(), False)
        action_area = Div(
            account_view,
            *([Button(
                t("connectors.stripe_turn_on", lang),
                cls="btn btn--sm btn--primary",
                hx_post=f"/settings/connectors/{cid}/connect",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                hx_disabled_elt="this",
            )] if can_turn_on else []),
            Div(id=f"connector-connect-result-{cid}"),
            cls="connector-action-area",
        )
    elif c.get("auth_type") == "store_link":
        # Connected by a link code: the store link panel, the same one the detail page shows.
        action_area = Div(
            Div(id="shopify-panel", hx_get=f"{SETTINGS_PAGE}/panel", hx_trigger="load",
                hx_swap="outerHTML"),
            cls="connector-action-area",
        )
    elif c.get("auth_type") == "oauth":
        connect_label = t("connectors.finish", lang) if pending else t("connectors.connect", lang)
        connect = Button(
            connect_label,
            cls="btn btn--sm btn--primary",
            hx_post=f"/settings/connectors/{cid}/oauth-redirect",
            hx_target=f"#connector-card-{cid}",
            hx_swap="outerHTML",
        )
        if pending:
            action_area = Div(
                P(t("connectors.pending_hint", lang, name=name), cls="flash flash--info"),
                connect,
                _cancel_claim_button(cid, lang),
                cls="connector-action-area",
            )
        else:
            action_area = Div(
                *([P(t("connectors.other_company", lang), cls="settings-hint")]
                  if ownership == "other" else []),
                connect,
                cls="connector-action-area",
            )
    else:
        # API key auth (WooCommerce)
        disconnect = (
            Button(
                t("connectors.disconnect", lang),
                cls="btn btn--sm btn--outline btn--danger",
                hx_delete=f"/settings/connectors/{cid}/disconnect",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                hx_confirm=_disconnect_confirm(cid, lang, kept=_links_holding_store_values(config)),
            )
            if config is not None else None
        )
        if cid == "celerp":
            fields = [secret_input("pairing_link", lang=lang, cls="input input--sm",
                                   placeholder=t("accountant_access.pairing_link", lang))]
        else:
            fields = [
                Input(name="store_url", placeholder="https://mystore.com",
                      cls="input input--sm settings-connector-address"),
                Input(name="consumer_key", placeholder=t("connectors.consumer_key_placeholder", lang),
                      cls="input input--sm settings-connector-input"),
                Input(name="consumer_secret", placeholder=t("connectors.consumer_secret_placeholder", lang),
                      type="password", cls="input input--sm settings-connector-secret"),
            ]
        action_area = Div(
            *([P(t("accountant_access.connector_source_help", lang), cls="settings-hint")]
              if cid == "celerp" else []),
            Form(
                *fields,
                Button(t("connectors.connect", lang),
                       type="submit", cls="btn btn--sm btn--primary"),
                hx_post=f"/settings/connectors/{cid}/connect-apikey",
                hx_target=f"#connector-card-{cid}",
                hx_swap="outerHTML",
                cls="settings-connector-credentials",
            ),
            Div(id=f"connector-connect-result-{cid}"),
            *([disconnect] if disconnect is not None else []),
            cls="connector-action-area",
        )

    # ── Card assembly ─────────────────────────────────────────────────────────
    card_cls = "connector-card"
    if coming_soon:
        card_cls += " connector-card--coming-soon"
    if connected:
        card_cls += " connector-card--connected"

    return Div(
        # Header row: icon + name + status
        Div(
            Span(_connector_icon(cid), cls="connector-icon"),
            Div(
                Div(
                    Strong(name, cls="connector-name"),
                    status_badge,
                    cls="connector-name-row",
                ),
                P(description, cls="connector-desc"),
                cls="connector-info",
            ),
            cls="connector-header",
        ),
        # Entity pills
        entity_pills,
        # How it works (pre-connect only)
        steps_section,
        # Connected details (post-connect)
        connected_details,
        # Action area
        action_area,
        *([P(A(t("connectors.send_to_accountant", lang), href=ACCOUNTANTS_URL,
               target="_blank", rel="noopener"), cls="settings-hint")]
          if cid == "celerp" else []),
        id=f"connector-card-{cid}",
        cls=card_cls,
    )


# The Shopify store link (Celerp Connect's /shopify/link): Connect Shopify opens the app in the
# store's Shopify Admin with a code, Link takes a code the app showed, and a linked store
# shows its scopes and Unlink, below why Celerp Connect does not sync it yet when it does not.


def _shopify_button(label: str, path: str) -> FT:
    return Button(label, type="button", cls="btn btn--sm btn--secondary", hx_post=f"{SETTINGS_PAGE}/{path}",
                  hx_target="#shopify-panel", hx_swap="outerHTML", hx_disabled_elt="this")


def _shopify_form(path: str, field: str, placeholder: str, label: str) -> FT:
    return Form(Input(name=field, placeholder=placeholder, required=True, cls="input input--sm settings-connector-key"),
                Button(label, type="submit", cls="btn btn--sm btn--primary"),
                hx_post=f"{SETTINGS_PAGE}/{path}", hx_target="#shopify-panel", hx_swap="outerHTML",
                hx_disabled_elt="find button", cls="settings-action-group")


def _shopify_follow(on_return: bool = False) -> FT:
    """The whole page comes back with what the store linked now needs next: at once, or
    *on_return* to this window."""
    return Div(hx_post=f"{SETTINGS_PAGE}/follow", hx_trigger="focus from:window" if on_return else "load",
               hx_swap="none")


def _shopify_panel(view: dict | None, lang: str, notice: FT | str = "", claim_held: bool = False) -> FT:
    """The panel for the link *view* (None when Celerp Connect could not say), *notice* above it.
    *claim_held*: this company owns the Shopify connection; with no store linked yet, the
    panel says so and offers Cancel, which releases the claim."""
    if view is None:
        body = ""
    elif _store_linked(view):
        from celerp.connectors.relay_token import store_sync_refusal
        refused = store_sync_refusal(view.get("sync_refused"))
        body = Div(P(t(refused.detail["message_key"], lang, **refused.detail["params"]), cls="flash flash--warning")
                   if refused is not None else "",
                   P(Strong(view["shop"])),
                   P(f"{t('field.scopes', lang)}: {', '.join(view.get('scopes') or []) or '--'}"),
                   # Another store was linked in Shopify: the page comes back with its first sync to review.
                   _shopify_follow() if view.get("other_store") else "",
                   _shopify_button(t("connectors.shopify_unlink", lang), "unlink"))
    else:
        name = _local_connector_entry("shopify")["name"]
        body = Div(*([P(t("connectors.store_link_pending_hint", lang, name=name), cls="flash flash--info")]
                     if claim_held else []),
                   _shopify_form("connect", "shop", t("connectors.shop_url_placeholder", lang),
                                 t("connectors.shopify_connect", lang)),
                   _shopify_form("link", "code", t("connectors.shopify_link_code", lang),
                                 t("connectors.shopify_link", lang)),
                   *([_cancel_claim_button("shopify", lang)] if claim_held else []))
    return Div(notice, body, id="shopify-panel", cls="card settings-card")


def _shopify_refusal(exc: Exception, lang: str) -> FT:
    """What a refused link call shows: the refusal's own words."""
    from ui.api_client import APIError, error_message
    return P(error_message(exc) if isinstance(exc, APIError) else str(exc), cls="flash flash--warning")


async def _shopify_view(token: str, company_id: str, lang: str, notice: FT | str = "") -> FT:
    """The panel as Celerp Connect has the link now, *notice* above it."""
    from ui.api_client import APIError, error_message, shopify_link
    try:
        view = await shopify_link(token)
        claim_held = any(c.connector == "shopify" for c in await _owned_connector_configs(company_id))
        return _shopify_panel(view, lang, notice, claim_held=claim_held)
    except APIError as exc:
        return _shopify_panel(None, lang, Div(notice, P(error_message(exc), cls="flash flash--warning")))


def _entitlement_cta(lang: str = "en") -> FT:
    """Shown when connecting is blocked by no active/trialing subscription - the trial
    paywall moment. A clear CTA to start the trial, not a raw error. Links straight to
    the commercial handoff resolved for this install (same policy used on the
    status/plans pages) rather than back to /settings/cloud, which would cost the user
    an extra click to find the actual subscribe button."""
    from ui.components.cloud_gate import commercial_cta
    href, label = commercial_cta("subscribe", "cloud", t("connectors.start_trial", lang), lang)
    return Div(
        P(t("connectors.no_subscription", lang), cls="settings-hint"),
        A(label, href=safe_url(href), target="_blank", cls="btn btn--sm btn--primary"),
        cls="flash flash--warning connector-entitlement-cta",
    )


def _connect_refused(platform: str, reason: str | FT) -> Response:
    """A refused connect answers beside the form, so the values typed or pasted into it
    stay where they are for the user to check."""
    if isinstance(reason, str):
        reason = Span(reason, cls="flash flash--warning")
    return html_response(reason, headers={
        "HX-Retarget": f"#connector-connect-result-{platform}", "HX-Reswap": "innerHTML"})


def _connect_required(platform: str, exc: Exception, lang: str) -> FT | None:
    """Accountant Sync's answer when this installation has no Connect session: what
    it needs and the way to get it, in place of the session gate's own advice."""
    from ui.api_client import APIError, connect_refused
    if platform != "celerp" or not (isinstance(exc, APIError) and connect_refused(exc)):
        return None
    from ui.components.cloud_gate import commercial_cta
    href, label = commercial_cta("subscribe", "cloud", t("btn.get_connect", lang), lang)
    return Div(
        P(t("connectors.peer_needs_connect", lang), cls="settings-hint"),
        A(label, href=safe_url(href), target="_blank", cls="btn btn--sm btn--primary"),
        cls="flash flash--warning connector-entitlement-cta",
    )


async def _awaiting_reconnect(company_id: str) -> list[str]:
    """Connectors this company lost when it was deactivated and has not reconnected."""
    from celerp.connectors.ownership import connectors_awaiting_reconnect
    from celerp.db import get_session_ctx

    try:
        async with get_session_ctx() as session:
            return await connectors_awaiting_reconnect(session, company_id)
    except Exception:
        return []


def _reconnect_banner(names: list[str], lang: str = "en") -> FT:
    return P(
        t("connectors.reconnect_after_deactivation", lang, names=", ".join(names)),
        cls="flash flash--warning",
    )


async def _deposit_context(token: str) -> dict | None:
    """Current deposit-account choice plus the active bank accounts to pick from; None while
    Accounting is off, when there are none."""
    from ui.api_client import APIError, get_bank_accounts, get_company

    company = await get_company(token)
    try:
        banks = await get_bank_accounts(token)
    except APIError as exc:
        if exc.status != 404:
            raise
        return None
    return {
        "current": str(company.get("woocommerce_deposit_account") or ""),
        "bank_accounts": list(banks.get("items", [])),
    }


async def _connector_cards(entries: list[dict], configs: dict, relay_url: str,
                           company_id: str, lang: str) -> list[FT]:
    """The card of each catalog entry, with its last run and, when connected, the count
    of records waiting on a person; the same on both rails."""
    last_runs = await _get_last_runs(company_id)
    return [
        _connector_card(c, last_runs.get(c["id"]), relay_url, company_id,
                        config=configs.get(c["id"]), lang=lang,
                        attention=_open_attention_count(await _attention(company_id, c["id"]))
                        if c.get("connected") else 0)
        for c in entries
    ]


async def connectors_tab_content(lang: str, token: str, category: str, company_id: str) -> FT:
    """Render one connectors tab: the catalog entries of a single category
    ("website" or "accounting" - each has its own tab on the Web Access page)."""
    from ui.config import RELAY_URL

    relay_url = RELAY_URL
    catalog, fetch_err, needs_plan = await _fetch_catalog(relay_url, company_id, token=token)

    if not catalog:
        if needs_plan:
            owned, configs = [], {}
            for config in await _owned_connector_configs(company_id):
                try:
                    entry = await _with_link_state(token, _local_connector_entry(config.connector))
                except KeyError:
                    continue
                if entry["category"] != category:
                    continue
                owned.append(entry)
                configs[entry["id"]] = config
            return Div(_entitlement_cta(lang),
                       *await _connector_cards(owned, configs, relay_url, company_id, lang),
                       cls="settings-card")
        return Div(
            P(fetch_err or t("connectors.fetch_error", lang),
              cls="flash flash--warning"),
            cls="settings-card",
        )

    catalog = [await _with_link_state(token, c) for c in catalog
               if c.get("category", "website") == category]
    # Stripe sync runs on the account connected for card payments, never through the
    # relay's catalog, so the tab of its category lists its card itself.
    stripe = _local_connector_entry(STRIPE)
    if stripe["category"] == category and all(c["id"] != STRIPE for c in catalog):
        catalog.append({**stripe, "connected": await _get_connector_config(company_id, STRIPE) is not None,
                        **await _stripe_views(token, lang)})
    if not catalog:
        return Div(
            P(t("connectors.none_in_category", lang), cls="settings-hint"),
            cls="settings-card",
        )

    configs: dict[str, object] = {}
    for c in catalog:
        cfg = await _get_connector_config(company_id, c["id"])
        if cfg is not None:
            configs[c["id"]] = cfg
        elif c.get("connected"):
            c["connected"] = False

    # The tab label already names the category, so the cards render directly.
    cards = await _connector_cards(catalog, configs, relay_url, company_id, lang)
    names = {c["id"]: c.get("name", c["id"]) for c in catalog}
    lost = [names[cid] for cid in await _awaiting_reconnect(company_id) if cid in names]

    from ui.api_client import get_company, role_from_company
    show_recipient_access = False
    if category == "accounting":
        try:
            show_recipient_access = role_from_company(await get_company(token)) == "owner"
        except Exception:
            pass
    return Div(
        *([_reconnect_banner(lost, lang)] if lost else []),
        *cards,
        *([Div(
            H3(t("accountant_access.title", lang)),
            P(t("accountant_access.description", lang)),
            A(t("accountant_access.manage", lang), href="/settings/accountant-access",
              cls="btn btn--secondary"),
            cls="settings-card",
        )] if show_recipient_access else []),
        cls="settings-card",
    )


def _pairing_card(company_id: str, name: str, lang: str) -> FT:
    """The sending company's pairing code, copied once and pasted by the receiving owner."""
    import uuid
    from celerp.services.peer_access import pairing_code
    return Div(
        P(t("accountant_access.your_code", lang)),
        Div(
            Code(pairing_code(uuid.UUID(company_id), name), cls="cell--mono",
                 id="peer-pairing-code"),
            Button(t("btn.copy", lang), type="button",
                   **{"data-copy": "#peer-pairing-code"},
                   cls="btn btn--xs btn--secondary ml-sm"),
            cls="flex-row align-center gap-sm",
        ),
        P(t("accountant_access.give_code", lang), cls="settings-hint"),
        cls="settings-card",
    )


def _from_accountant_action(item: dict, lang: str) -> FT:
    """Reverse an entry the accountant posted, or undo its reversal; each confirm names
    the date it posts on, and says so when a locked period moves it to today; an entry
    with no open date says so instead."""
    common = {"hx_target": "#from-accountant", "hx_swap": "outerHTML"}
    if item.get("status") == "void":
        return Span(t("accountant_access.from_voided", lang))
    reversal = item.get("reversal")
    target, original, day = ((reversal["id"], reversal["ts"], reversal.get("undo_on")) if reversal
                             else (item["id"], item.get("ts"), item.get("reverse_on")))
    if day is None:
        return Span(t("accountant_access.from_no_open_date", lang, date=item.get("locked_through") or "--"),
                    " ", A(t("page.period_lock", lang), href=PERIOD_LOCK_PATH))
    url = f"/settings/connectors/celerp/from-accountant/{quote(target, safe='')}/reverse"
    key = f"accountant_access.from_{'undo' if reversal else 'reverse'}_confirm{'_moved' if day != original else ''}"
    confirm = t(key, lang, memo=item["memo"] or "--", date=day, original=original)
    if reversal:
        return Span(
            Em(t("accountant_access.from_reversed_on", lang, date=reversal["ts"])), " ",
            Button(t("btn.undo", lang), cls="btn btn--xs btn--outline", hx_post=url, hx_confirm=confirm, **common))
    return Button(t("accountant_access.from_reverse", lang), cls="btn btn--xs btn--outline", hx_post=url,
                  hx_confirm=confirm, **common)


def _from_accountant(items: list[dict] | None, lang: str, error: str | None = None) -> FT:
    """The journal entries the accountant posted in these books, newest first; None when
    they could not be read."""
    from ui.components.shell import flash
    from ui.components.table import EMPTY, fmt_money
    notice = [flash(error)] if error else []
    if items is None:
        body = []
    elif not items:
        body = [P(t("accountant_access.from_empty", lang), cls="empty-state-msg")]
    else:
        body = [Table(
            Thead(Tr(Th(t("th.date", lang)), Th(t("th.memo", lang)),
                     Th(t("accountant_access.from_lines", lang)),
                     Th(t("th.total", lang), cls="cell--number"), Th(t("th.actions", lang)))),
            Tbody(*[Tr(
                Td(item.get("ts") or EMPTY), Td(item.get("memo") or EMPTY),
                Td(item.get("lines") or EMPTY),
                Td(fmt_money(item.get("total")), cls="cell--number"),
                Td(_from_accountant_action(item, lang)),
                cls="data-row",
            ) for item in items]),
            cls="data-table",
        )]
    return Div(
        H3(t("accountant_access.from_title", lang)),
        P(t("accountant_access.from_hint", lang), cls="settings-hint"),
        *notice, *body,
        id="from-accountant", cls="settings-card",
    )


async def _defaults_view(token: str, platform: str) -> tuple[DefaultsView, list[dict]] | None:
    """The standing funds of ``platform``'s page and the connections it holds them for; None
    with funds off (the page shows no default control then)."""
    from celerp.services.journal_accounts import funds_enabled
    from celerp.services.permissions import role_has_permission
    from ui import api_client as api

    company = await api.get_company(token)
    settings = company.get("settings") or {}
    if not funds_enabled(settings):
        return None
    items = connection_defaults_of((await api.list_connection_defaults(token)).get("items") or [], platform)
    funds = (await api.list_funds(token)).get("items") or []
    users = {u["id"]: u.get("name") or u.get("email") or u["id"] for u in (await api.get_users(token)).get("items") or []}
    editable = role_has_permission(settings, api.role_from_company(company), "manage_accounting")
    return DefaultsView(platform, funds, users, editable), items


async def _fund_defaults_card(token: str, platform: str) -> FT | str:
    """The connection's standing funds, left out when they can't be read."""
    from ui.api_client import APIError
    try:
        found = await _defaults_view(token, platform)
    except APIError as e:
        if e.status == 401:
            raise
        return ""
    return connection_defaults_card(*found) if found else ""


def _sync_accounts_card(lang: str) -> FT:
    """Where records held for an account, and accounts sync added, are settled."""
    from ui.routes.sync_accounts import PAGE
    return Div(
        H3(t("sync_accounts.title", lang)),
        P(t("sync_accounts.card_hint", lang), cls="settings-hint"),
        A(t("sync_accounts.open", lang), href=PAGE, cls="btn btn--secondary btn--sm"),
        cls="settings-card",
    )


async def _from_accountant_section(token: str, lang: str, error: str | None = None) -> FT:
    from ui.api_client import APIError, journals_from_accountant
    try:
        items = await journals_from_accountant(token)
    except APIError as exc:
        return _from_accountant(None, lang, error or refusal_text(exc.detail))
    return _from_accountant(items, lang, error)


def _grant_form(lang: str, firm: str) -> FT:
    from celerp.config import settings
    from celerp.services.peer_access import SCOPE_ORDER
    return Form(
        Label(t("accountant_access.firm", lang)),
        Input(name="firm", maxlength="160", value=firm, cls="form-input"),
        P(t("accountant_access.firm_hint", lang), cls="form-hint"),
        Label(t("accountant_access.pairing_code", lang)),
        Input(name="pairing_code", type="text", maxlength="1024", cls="form-input"),
        Label(t("accountant_access.address", lang)),
        Input(name="address", type="url", maxlength="512",
              value=settings.celerp_public_url or "", cls="form-input"),
        P(t("accountant_access.address_hint", lang), cls="form-hint"),
        Label(t("accountant_access.label", lang)),
        Input(name="label", maxlength="128",
              placeholder=t("accountant_access.label_example", lang),
              cls="form-input"),
        Div(*(
            Label(Input(type="checkbox", name="scopes", value=scope,
                        checked=scope in ("contacts", "products")),
                  t(f"accountant_access.{scope}", lang))
            for scope in SCOPE_ORDER
        ), cls="flex-col gap-sm"),
        Button(t("accountant_access.issue", lang), type="submit",
               cls="btn btn--primary"),
        hx_post="/settings/accountant-access/grants",
        hx_target="#accountant-access-result",
        hx_swap="innerHTML",
        hx_disabled_elt="find button",  # a second click would issue a second key nobody holds
        id="accountant-access-form", cls="form-card",
    )


def _grant_status(g: dict, lang: str, now: datetime) -> FT:
    """How long a key still works, so the owner can renew it before synchronization stops."""
    from celerp.services.peer_access import RENEW_WITHIN
    if g.get("revoked"):
        return Span(t("accountant_access.revoked", lang), cls="badge badge--neutral")
    try:
        expires = datetime.fromisoformat(str(g.get("expires_at")))
    except ValueError:
        return Span("--")
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        return Span(t("accountant_access.expired", lang), cls="badge badge--expired")
    days = (expires - now).days + (1 if (expires - now).seconds else 0)
    label = (t("accountant_access.expires_in", lang, days=days) if days > 1
             else t("accountant_access.expires_in_one", lang))
    return Span(label,
                cls="badge badge--soon" if expires - now <= RENEW_WITHIN else "badge badge--active")


def _grant_actions(g: dict, lang: str) -> FT:
    if g.get("revoked"):
        return Span("--")
    path = f"/settings/accountant-access/grants/{g['id']}"
    swap = {"hx_target": "#accountant-access-grants", "hx_swap": "outerHTML"}
    return Div(
        Button(t("accountant_access.renew", lang), type="button", hx_post=f"{path}/renew",
               cls="btn btn--secondary btn--sm", **swap),
        Button(t("accountant_access.revoke", lang), type="button", hx_post=f"{path}/revoke",
               hx_confirm=t("accountant_access.revoke_confirm", lang),
               cls="btn btn--danger btn--sm", **swap),
        cls="flex-row gap-sm",
    )


def _grants_table(grants: list[dict], lang: str, now: datetime | None = None, **attrs) -> FT:
    """The receiving company's keys, newest first; Renew key and Revoke swap this table in place."""
    from ui.components.table import format_value
    when = now or datetime.now(timezone.utc)
    if not grants:
        return Div(P(t("accountant_access.none", lang)), id="accountant-access-grants", **attrs)
    rows = [
        Tr(
            Td(g.get("label") or "--"),
            Td(", ".join(t(f"accountant_access.{scope}", lang) for scope in g.get("scopes") or []) or "--",
               cls="grant-scopes"),
            Td(format_value(g.get("created_at"), "date")),
            Td(format_value(g.get("expires_at"), "date")),
            Td(_grant_status(g, lang, when)),
            Td(_grant_actions(g, lang)),
        )
        for g in sorted(grants, key=lambda g: str(g.get("created_at") or ""), reverse=True)
    ]
    return Div(
        Table(
            Thead(Tr(
                Th(t("accountant_access.label", lang)),
                Th(t("accountant_access.scopes", lang)),
                Th(t("accountant_access.issued", lang)),
                Th(t("accountant_access.expires", lang)),
                Th(t("th.status", lang)),
                Th(t("th.actions", lang)),
            )),
            Tbody(*rows),
            cls="data-table",
        ),
        P(t("accountant_access.revoke_reason", lang), cls="settings-hint"),
        id="accountant-access-grants", **attrs,
    )


async def _owner_token(request: Request):
    """The owner's token for a key action, or the response refusing it."""
    from ui import api_client as api
    from ui.security import not_permitted_redirect
    token = _token(request)
    if not token:
        return None, RedirectResponse("/login", status_code=302)
    if (denied := await _check_permission(request, "manage_integrations")):
        return None, denied
    if api.role_from_company(getattr(request.state, "auth_company", {})) != "owner":
        return None, not_permitted_redirect(request)
    return token, None


async def _grant_action(request: Request, grant_id: str, action):
    """Run Extend or Revoke and answer with the refreshed table."""
    import uuid
    from ui import api_client as api
    from starlette.responses import Response
    token, refused = await _owner_token(request)
    if refused is not None:
        return refused
    try:
        grant_id = str(uuid.UUID(grant_id))
    except ValueError:
        return Response(status_code=404)
    lang = get_lang(request)
    errors, grants = [], []
    try:
        await action(token, grant_id)
    except api.APIError as exc:
        errors.append(_refusal_message(exc))
    try:
        grants = (await api.accountant_peer_grants(token)).get("items", [])
    except api.APIError as exc:
        errors.append(_refusal_message(exc))
    table = _grants_table(grants, lang)
    table.children = (*(P(e, cls="flash flash--warning") for e in errors), *table.children)
    return html_response(table)


def setup_routes(app):
    from ui.routes.settings_connectors_first_sync import setup_first_sync_routes

    setup_first_sync_routes(app)

    @app.get("/settings/accountant-access")
    async def accountant_access_page(request: Request):
        from ui.api_client import APIError, accountant_peer_grants, company_backup_sender, role_from_company
        from ui.components.shell import base_shell, page_header
        from ui.config import get_role
        from ui.security import company_owner, not_permitted_redirect
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        lang = get_lang(request)
        back = A(t("connectors.back_to_connectors", lang), href="/settings/cloud?tab=accounting",
                 cls="btn btn--secondary btn--sm")
        # Anyone but the owner stays here and learns whom to ask; the checks below still
        # confirm the owner from the API before anything is shown.
        if get_role(request) != "owner":
            owner = await company_owner(token, lang)
            page = await base_shell(
                page_header(t("accountant_access.title", lang), back),
                P(t("accountant_access.owner_only", lang, owner=owner), cls="flash flash--warning"),
                title=t("accountant_access.title", lang), nav_active="settings", request=request)
            return html_response(page, status_code=403)
        if (denied := await _check_permission(request, "manage_integrations")):
            return denied
        company = getattr(request.state, "auth_company", {})
        if role_from_company(company) != "owner":
            return not_permitted_redirect(request)
        try:
            grants = (await accountant_peer_grants(token)).get("items", [])
        except APIError as exc:
            grants = []
            notice = P(_refusal_message(exc), cls="flash flash--warning")
        else:
            notice = ""
        # The firm name starts as the one this installation last sent a company copy with.
        try:
            firm = (await company_backup_sender(token)).get("firm_name") or ""
        except APIError:
            firm = ""
        return await base_shell(
            page_header(t("accountant_access.title", lang), back),
            P(t("accountant_access.description", lang)),
            P(t("accountant_access.direction_warning", lang), cls="settings-hint"),
            P(t("accountant_access.source_help", lang)),
            _grant_form(lang, firm),
            Div(id="accountant-access-result"),
            notice,
            H3(t("accountant_access.active_grants", lang)),
            _grants_table(grants, lang),
            title=t("accountant_access.title", lang), nav_active="settings",
            request=request,
        )

    @app.post("/settings/accountant-access/grants")
    async def accountant_access_issue(request: Request):
        from celerp.services.peer_access import SCOPES, is_https_origin, pairing_link, parse_pairing_code
        from ui import api_client as api
        token, refused = await _owner_token(request)
        if refused is not None:
            return refused
        lang = get_lang(request)
        form = await request.form()
        address = str(form.get("address") or "").strip().rstrip("/")
        if not is_https_origin(address):
            return Span(t("accountant_access.address_invalid", lang),
                        cls="flash flash--warning")
        if not form.getlist("scopes"):
            return Span(t("accountant_access.no_scopes", lang), cls="flash flash--warning")
        firm = str(form.get("firm") or "").strip()
        if not 1 <= len(firm) <= 160:
            return Span(t("accountant_access.firm_missing", lang), cls="flash flash--warning")
        try:
            source, source_name = parse_pairing_code(form.get("pairing_code"))
            source_id = str(source)
            label = str(form.get("label") or "").strip() or source_name
            scopes = sorted(set(str(scope) for scope in form.getlist("scopes")))
            if not (1 <= len(label) <= 128 and scopes and set(scopes) <= SCOPES):
                raise ValueError("Invalid grant selection")
        except (ValueError, TypeError):
            return Span(t("accountant_access.invalid", lang),
                        cls="flash flash--warning")
        try:
            issued = await api.issue_accountant_peer_grant(token, {
                "source_company_id": source_id, "label": label, "firm": firm,
                "scopes": scopes,
            })
        except api.APIError as exc:
            return Span(_refusal_message(exc), cls="flash flash--warning")
        try:
            link = pairing_link(address, issued.get("credential"))
        except (ValueError, TypeError, AttributeError):
            return Span(t("accountant_access.unavailable", lang),
                        cls="flash flash--warning")
        content = Div(
            P(t("accountant_access.copy_now", lang)),
            Div(
                Code(link, cls="cell--mono", id="issued-pairing-link"),
                Button(t("accountant_access.copy_link", lang), type="button",
                       **{"data-copy": "#issued-pairing-link"},
                       cls="btn btn--xs btn--secondary ml-sm"),
                cls="flex-row align-center gap-sm",
            ),
            P(t("accountant_access.one_time", lang)),
            cls="settings-card",
        )
        try:
            grants = (await api.accountant_peer_grants(token)).get("items", [])
        except api.APIError:
            grants = None
        refreshed = [] if grants is None else [_grants_table(grants, lang, hx_swap_oob="true")]
        return html_response(Div(content, *refreshed), headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.post("/settings/accountant-access/grants/{grant_id}/renew")
    async def accountant_access_renew(request: Request, grant_id: str):
        from ui import api_client as api
        return await _grant_action(request, grant_id, api.renew_accountant_peer_grant)

    @app.post("/settings/accountant-access/grants/{grant_id}/revoke")
    async def accountant_access_revoke(request: Request, grant_id: str):
        from ui import api_client as api
        return await _grant_action(request, grant_id, api.revoke_accountant_peer_grant)

    @app.post("/settings/connectors/{platform}/oauth-redirect")
    async def connector_oauth_redirect(request: Request, platform: str):
        """HTMX: get OAuth authorize URL and return JS to open it in a new tab."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        lang = get_lang(request)

        from celerp.connectors.registry import service_name
        from ui.api_client import APIError, get_connector_authorize_url
        try:
            result = await get_connector_authorize_url(token, platform)
        except APIError as exc:
            if exc.status == 402:  # no active/trialing subscription
                return _entitlement_cta(lang)
            return Span(_refusal_message(exc), cls="flash flash--warning")
        except Exception as exc:
            return Span(str(exc), cls="flash flash--warning")

        if "error" in result:
            return Span(result["error"], cls="flash flash--warning")

        url = result.get("authorize_url", "")
        if not url:
            return Span(t("connectors.authorize_error", lang, service=service_name(platform)), cls="flash flash--warning")

        if not is_safe_authorize_url(url):
            return Span(t("connectors.authorize_error", lang, service=service_name(platform)), cls="flash flash--warning")

        # Open the authorize URL in a new tab AND show an on-screen next step + fallback
        # link, so nothing is silently lost if the popup is blocked (GDR: users must
        # always know what comes next and have a visible way forward).
        return Div(
            Script(call("celerpOpen", str(url), "_blank", "noopener")),
            Span(t("connectors.authorize_opened", lang,
                   default="Opening authorization in a new tab, complete it there, then return here."),
                 cls="flash flash--info"),
            A(t("connectors.authorize_link", lang, default="If nothing opened, click here to authorize"),
              href=safe_url(url), target="_blank", rel="noopener", cls="btn btn--sm btn--outline"),
        )

    @app.post("/settings/connectors/{platform}/frequency")
    async def connector_set_frequency(request: Request, platform: str):
        """HTMX: update sync frequency for an accounting connector through the API."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from ui.api_client import APIError, set_connector_frequency
        from ui.config import RELAY_URL
        from ui.i18n import get_lang

        company_id = _request_company_id(request)
        lang = get_lang(request)
        form = await request.form()
        try:
            frequency = (await set_connector_frequency(
                token, platform, str(form.get("sync_frequency") or "")))["sync_frequency"]
        except APIError as exc:
            return Span(refusal_text(exc.detail) or str(exc.detail), cls="flash flash--warning")
        if request.query_params.get("detail"):
            return _frequency_select(platform, frequency, lang, detail=True)

        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c_data = await _catalog_entry(catalog, platform, token)
        last_runs = await _get_last_runs(company_id)
        config = await _get_connector_config(company_id, platform)
        return _connector_card(c_data, last_runs.get(platform), RELAY_URL, company_id,
                              config=config, lang=lang,
                              attention=_open_attention_count(await _attention(company_id, platform)))

    @app.post("/settings/connectors/{platform}/direction")
    async def connector_set_direction(request: Request, platform: str):
        """HTMX: set the direction one kind of record syncs in. The API saves it and
        refuses a direction the connector cannot sync that record in; the refusal
        shows under the rows, which stay as they were."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from ui.api_client import APIError, set_connector_direction
        from ui.config import RELAY_URL

        company_id = _request_company_id(request)
        lang = get_lang(request)
        form = await request.form()
        error = None
        try:
            saved = await set_connector_direction(
                token, platform, str(form.get("entity") or ""), str(form.get("direction") or ""))
        except APIError as exc:
            saved, error = None, refusal_text(exc.detail) or str(exc.detail)
        detail = bool(request.query_params.get("detail"))
        if detail or error is not None:
            # A refusal answers under the rows, wherever they are; nothing else changes.
            if saved is None:
                config = await _get_connector_config(company_id, platform)
                directions = config.entity_directions if config else {}
            else:
                directions = saved["entity_directions"]
            rows = _entity_direction_rows(platform, directions, lang, detail=detail, error=error)
            if detail:
                # A first sync's preview on the same page shows the new directions.
                return html_response(rows, headers={} if error else {
                    "HX-Trigger": "connectorDirectionsChanged"})
            return html_response(rows, headers={
                "HX-Retarget": f"#connector-directions-{platform}", "HX-Reswap": "outerHTML"})

        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c_data = await _catalog_entry(catalog, platform, token)
        last_runs = await _get_last_runs(company_id)
        config = await _get_connector_config(company_id, platform)
        return _connector_card(c_data, last_runs.get(platform), RELAY_URL, company_id,
                              config=config, lang=lang,
                              attention=_open_attention_count(await _attention(company_id, platform)))

    @app.delete("/settings/connectors/{platform}/disconnect")
    async def connector_disconnect(request: Request, platform: str):
        """HTMX: disconnect a connector by deleting its tokens on relay."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from ui.config import RELAY_URL
        from ui.i18n import get_lang

        company_id = _request_company_id(request)
        lang = get_lang(request)

        from ui.api_client import APIError, delete_connector_credentials
        force = request.query_params.get("force") == "1"
        try:
            revoke_result = await delete_connector_credentials(token, platform, force=force)
        except APIError as exc:
            revoke_result = {"ok": False, "detail": exc.detail}
        except Exception as exc:
            revoke_result = {"ok": False, "detail": str(exc)}
        if not revoke_result.get("ok"):
            # The detail page shows the outcome under its buttons; the overview
            # replaces the connector's card.
            if request.query_params.get("redirect"):
                return _disconnect_failed(
                    revoke_result, lang, platform=platform, force=force,
                    retry=f"/settings/connectors/{platform}/disconnect?force=1&redirect=1",
                    target=f"#connector-disconnect-result-{platform}", swap="innerHTML",
                )
            return _disconnect_failed(
                revoke_result, lang, platform=platform, force=force,
                retry=f"/settings/connectors/{platform}/disconnect?force=1",
                target=f"#connector-card-{platform}", swap="outerHTML",
                id=f"connector-card-{platform}", cls="connector-card",
            )

        if request.query_params.get("redirect"):
            # Disconnected from the full-page detail view -> return to the connector's tab.
            from starlette.responses import Response
            tab = _local_connector_entry(platform)["category"]
            return Response(status_code=204, headers={"HX-Redirect": f"/settings/cloud?tab={tab}"})

        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c_data = await _catalog_entry(catalog, platform, token)
        last_runs = await _get_last_runs(company_id)
        return _connector_card(c_data, last_runs.get(platform), RELAY_URL, company_id, lang=lang)

    @app.delete("/settings/connectors/{platform}/reset")
    async def connector_reset(request: Request, platform: str):
        """HTMX: reset a connection no company owns, for the whole installation."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from ui.api_client import APIError, reset_unassigned_connector
        from ui.config import RELAY_URL
        from ui.i18n import get_lang

        company_id = _request_company_id(request)
        lang = get_lang(request)
        force = request.query_params.get("force") == "1"
        try:
            result = await reset_unassigned_connector(token, platform, force=force)
        except APIError as exc:
            result = {"ok": False, "detail": exc.detail}
        except Exception as exc:
            result = {"ok": False, "detail": str(exc)}
        if not result.get("ok"):
            return _disconnect_failed(
                result, lang, platform=platform, force=force,
                retry=f"/settings/connectors/{platform}/reset?force=1",
                target=f"#connector-card-{platform}", swap="outerHTML",
                id=f"connector-card-{platform}", cls="connector-card",
            )

        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c_data = await _catalog_entry(catalog, platform, token)
        last_runs = await _get_last_runs(company_id)
        return _connector_card(c_data, last_runs.get(platform), RELAY_URL, company_id, lang=lang)

    @app.post("/settings/connectors/{platform}/sync")
    async def connector_sync_now(request: Request, platform: str):
        """HTMX: kick off a sync (background) and return the live status view, which polls
        itself until terminal. Setup failures (bad token, unknown connector) return inline;
        per-entity sync failures surface in the status table + the completion toast."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err


        from ui.api_client import APIError

        company_id = _request_company_id(request)
        lang = get_lang(request)

        try:
            await _kickoff_connector_sync(company_id, platform, token)
        except APIError as exc:
            return (_connect_required(platform, exc, lang)
                    or Span(status_icon("x"), " ", refusal_text(exc.detail) or str(exc.detail),
                            cls="flash flash--warning"))
        except Exception as exc:
            return Span(status_icon("x"), " ", str(exc), cls="flash flash--warning")

        # Force the first poll so the view picks up the in-progress rows the background
        # task is writing.
        runs = await _entity_runs(company_id, platform)
        return _connector_status_view(platform, runs, lang, force_poll=True,
                                      attention=await _attention(company_id, platform))

    @app.get("/settings/connectors/{platform}/status")
    async def connector_status(request: Request, platform: str):
        """Live per-entity status fragment. Self-re-triggers while in progress; on the poll
        that first sees all-terminal it stops polling and fires a one-time completion toast
        (only when ?polling=1, so opening the detail page never fires a stale toast)."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from celerp.connectors.registry import service_name
        company_id = _request_company_id(request)
        lang = get_lang(request)
        runs = await _entity_runs(company_id, platform)
        attention = await _attention(company_id, platform)
        view = _connector_status_view(platform, runs, lang, attention=attention)
        polling = request.query_params.get("polling") == "1"
        if polling and runs and not _any_in_progress(runs):
            msg, kind = _sync_complete_toast(runs, attention, service_name(platform), lang)
            from ui.components.shell import toast_header
            return html_response(view, headers=toast_header(msg, kind))
        return view

    @app.post("/settings/connectors/{platform}/deposit-account")
    async def connector_set_deposit_account(request: Request, platform: str):
        """HTMX: choose the account payments from this store's orders are booked to."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if platform != "woocommerce":
            return Span(t("connectors.unknown_connector", platform=platform), cls="flash flash--warning")

        from starlette.responses import Response
        from ui.api_client import APIError, patch_company
        from ui.components.shell import flash

        lang = get_lang(request)
        form = await request.form()
        code = str(form.get("woocommerce_deposit_account", "")).strip()
        if code == "__new__":
            return Response(status_code=204, headers={"HX-Redirect": "/settings/accounting/bank-accounts/new"})

        deposit = await _deposit_context(token)
        if deposit is None:  # turned off since the page was opened
            return P(t("posting.needs_accounting", lang), cls="flash flash--warning",
                     id=f"connector-deposit-{platform}")
        known = {ba.get("chart_account_code") for ba in deposit["bank_accounts"]}
        if code and code not in known:
            return Div(
                flash(t("connectors.deposit_unknown_account", lang, code=code)),
                _deposit_select_row(platform, deposit["current"], deposit["bank_accounts"], lang),
                id=f"connector-deposit-{platform}",
            )
        try:
            await patch_company(token, {"woocommerce_deposit_account": code})
        except APIError as exc:
            return Div(
                flash(str(exc.detail)),
                _deposit_select_row(platform, deposit["current"], deposit["bank_accounts"], lang),
                id=f"connector-deposit-{platform}",
            )
        return Div(
            flash(t("flash.saved", lang), "success"),
            _deposit_select_row(platform, code, deposit["bank_accounts"], lang),
            id=f"connector-deposit-{platform}",
        )

    async def _not_applied(request: Request, platform: str, record_id: str, lang: str, exc, conflict: bool = False):
        """The entry an action was refused for, with why. Of the records that share ``record_id``
        it is the one with that action: a product changed in both systems, else a signed record."""
        named = [e for e in await _attention(_request_company_id(request), platform)
                 if str(e.get("id")) == record_id]
        acted_on = [e for e in named if (e.get("kind") == "conflict" if conflict else e.get("signature"))]
        entry = (acted_on or named or [{"id": record_id}])[0]
        return _attention_item(platform, entry, lang, error=refusal_text(exc.detail) or str(exc.detail))

    async def _set_reconciled(request: Request, platform: str, record_id: str, mark: bool):
        """HTMX: mark or unmark one attention entry as reconciled by hand, then
        re-render it. The orders of a store or accounting system, the Stripe balance moves Celerp
        does not post and the Stripe payments no Celerp action can record carry this action."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        from ui import api_client

        lang = get_lang(request)
        signature = str((await request.form()).get("signature", "")).strip() if mark else None
        try:
            if platform == STRIPE:
                result = await (api_client.set_stripe_balance_move_reconciled if record_id.startswith("txn_")
                                else api_client.set_stripe_payment_reconciled)(token, record_id, signature)
            else:
                result = await api_client.set_order_reconciled(token, platform, record_id, signature)
        except api_client.APIError as exc:
            api_client.raise_if_signed_out(exc)
            return await _not_applied(request, platform, record_id, lang, exc)
        item = _attention_item(platform, result["entry"], lang)
        if platform != STRIPE:
            return item
        # The mark changes what the Stripe balance holds beyond the books, so redraw its totals.
        entries = await _attention(_request_company_id(request), platform)
        return item, _stripe_unrecorded_totals(
            [e for e in entries if not e.get("reconciled")], lang, hx_swap_oob="true")

    @app.post("/settings/connectors/{platform}/attention/{record_id}/import-next")
    async def connector_import_next(request: Request, platform: str, record_id: str):
        """HTMX: import a WooCommerce order whose number another record holds under the next
        free number, for the order state the person reviewed, then show the number it took in
        the entry's place, linked to the order. Only WooCommerce orders carry this action."""
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if platform != "woocommerce":
            return Span(t("connectors.unknown_connector", platform=platform), cls="flash flash--warning")
        token = _token(request)
        from ui.api_client import APIError, import_woocommerce_order_next

        lang = get_lang(request)
        signature = str((await request.form()).get("signature", ""))
        try:
            result = await import_woocommerce_order_next(token, record_id, signature)
        except APIError as exc:
            return await _not_applied(request, platform, record_id, lang, exc)
        return Li(A(t("connectors.attention_imported_as", lang, number=result["number"]),
                    href=f"/docs/{result['doc_id']}"))

    @app.post("/settings/connectors/{platform}/attention/{record_id}/resolve")
    async def connector_resolve_conflict(request: Request, platform: str, record_id: str):
        """HTMX: keep the store's or Celerp's values of a product changed in both, then
        show what was kept in the entry's place."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err
        from ui.api_client import APIError, resolve_product_conflict

        lang = get_lang(request)
        keep = str((await request.form()).get("keep", ""))
        try:
            result = await resolve_product_conflict(token, platform, record_id, keep)
        except APIError as exc:
            return await _not_applied(request, platform, record_id, lang, exc, conflict=True)
        entry = result["entry"]
        kept = t("connectors.conflict_kept_store" if result["kept"] == "store"
                 else "connectors.conflict_kept_celerp", lang,
                 service=get_connector(platform).display_name)
        return Li(Strong(str(entry.get("label", record_id))), ": ", kept)

    @app.post("/settings/connectors/{platform}/attention/{record_id}/reconciled")
    async def connector_mark_reconciled(request: Request, platform: str, record_id: str):
        return await _set_reconciled(request, platform, record_id, mark=True)

    @app.delete("/settings/connectors/{platform}/attention/{record_id}/reconciled")
    async def connector_unmark_reconciled(request: Request, platform: str, record_id: str):
        return await _set_reconciled(request, platform, record_id, mark=False)

    @app.post("/settings/connectors/celerp/from-accountant/{je_id}/reverse")
    async def from_accountant_reverse(request: Request, je_id: str):
        """HTMX: reverse an entry the accountant posted, or undo its reversal, then show
        the section again with what happened."""
        from ui.api_client import APIError, reverse_from_accountant
        from ui.components.shell import toast_header

        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        lang = get_lang(request)
        try:
            result = await reverse_from_accountant(token, je_id)
        except APIError as exc:
            return await _from_accountant_section(token, lang, refusal_text(exc.detail))
        section = await _from_accountant_section(token, lang)
        date = result.get("ts") or "--"
        if result.get("already"):  # a stale tab repeated it; nothing new was posted
            return html_response(section, headers=toast_header(
                t("accountant_access.from_already", lang, date=date), "info"))
        return html_response(section, headers=toast_header(
            t("accountant_access.from_posted", lang, date=date), "success"))

    async def _shopify_press(request: Request, action, field: str | None = None):
        """One press of a panel button: the action, then the panel as Celerp Connect has it now
        with what the action answered (or why it was refused) above it."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        from ui.api_client import APIError
        lang = get_lang(request)
        form = await request.form()
        value = str(form.get(field) or "").strip() if field else ""
        try:
            notice = await action(token, value, lang)
        except APIError as exc:
            notice = _shopify_refusal(exc, lang)
        return await _shopify_view(token, _request_company_id(request), lang, notice or "")

    async def _connect(token, shop, lang):
        from ui.api_client import shopify_link_code
        answer = await shopify_link_code(token, shop)
        url = answer.get("url") or ""
        return Div(Script(call("celerpOpen", url, "_blank", "noopener")) if url.startswith("https://admin.shopify.com/") else "",
                   P(t("connectors.shopify_paste_code", lang)), P(Strong(answer.get("code") or "")),
                   # The code is used in Shopify: coming back from there shows the linked store.
                   _shopify_follow(on_return=True),
                   cls="flash flash--info")

    async def _link(token, code, lang):
        from ui.api_client import APIError, shopify_link_redeem
        refusal = ""
        try:
            await shopify_link_redeem(token, code)
        except APIError as exc:  # the store may be linked all the same, when only the answer was lost
            refusal = _shopify_refusal(exc, lang)
        return Div(refusal, _shopify_follow())

    async def _unlink(token, _value, _lang):
        from ui.api_client import shopify_unlink
        answer = await shopify_unlink(token)
        if answer.get("ok") is False:
            return P(answer.get("detail") or answer.get("error") or "", cls="flash flash--warning")

    @app.get(f"{SETTINGS_PAGE}/panel")
    async def shopify_panel(request: Request):
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        return await _shopify_view(token, _request_company_id(request), get_lang(request))

    @app.post(f"{SETTINGS_PAGE}/follow")
    async def shopify_follow(request: Request):
        """The page is shown again for the store linked now; when that is another store than the
        connection's, the connection starts over first. While it cannot yet, or no store is
        linked, the page stays as it is."""
        from starlette.responses import Response

        from ui.api_client import APIError, shopify_link_follow
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        try:
            view = await shopify_link_follow(_token(request) or "")
        except APIError as exc:
            log.info("the Shopify store was not followed: %s", exc)
            view = None
        if not _store_linked(view) or view.get("other_store"):
            return Response(status_code=204)
        return Response(headers={"HX-Refresh": "true"})

    @app.get(f"{SETTINGS_PAGE}/privacy-export")
    async def shopify_privacy_export_download(request: Request):
        """The download a Shopify customer's data request notice links to."""
        from starlette.responses import Response

        from ui.api_client import APIError, refusal_response, shopify_privacy_export
        try:
            data = await shopify_privacy_export(_token(request) or "", list(request.query_params.multi_items()))
        except APIError as e:
            return refusal_response(e)
        return Response(content=data, media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=shopify-data-request.csv"})

    @app.post(f"{SETTINGS_PAGE}/connect")
    async def shopify_connect(request: Request):
        return await _shopify_press(request, _connect, "shop")

    @app.post(f"{SETTINGS_PAGE}/link")
    async def shopify_link_press(request: Request):
        return await _shopify_press(request, _link, "code")

    @app.post(f"{SETTINGS_PAGE}/unlink")
    async def shopify_unlink_press(request: Request):
        return await _shopify_press(request, _unlink)

    @app.get("/settings/connectors/{platform}")
    async def connector_detail_page(request: Request, platform: str):
        """Full-page connector detail (status + config + actions). Reached from the overview
        'Open' link; the back-link returns to the connectors settings tab."""
        from starlette.responses import RedirectResponse

        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if _validate_platform(platform) is not None:
            return RedirectResponse("/settings/cloud?tab=website", status_code=302)

        from ui.components.shell import base_shell, page_header
        from ui.components.table import breadcrumbs
        from ui.config import RELAY_URL

        company_id = _request_company_id(request)
        lang = get_lang(request)
        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c = await _catalog_entry(catalog, platform, token)
        if platform == STRIPE:
            c = {**c, **await _stripe_views(token, lang)}
        config = await _get_connector_config(company_id, platform)
        runs = await _entity_runs(company_id, platform)
        deposit = await _deposit_context(token) if platform == "woocommerce" else None
        name = c.get("name", platform.title())
        # Never connected here: the card says so and offers Connect; the detail body's
        # Sync now, Disconnect and directions would only refuse.
        body = (_connector_card(c, None, RELAY_URL, company_id, None, lang) if config is None
                else _connector_detail_body(c, runs, config, lang, deposit=deposit,
                                            attention=await _attention(company_id, platform)))
        if platform == "shopify":
            body = Div(await _shopify_view(token, company_id, lang), body if config is not None else "",
                       id=f"connector-card-{platform}")
        return await base_shell(
            breadcrumbs([(t("settings_cloud.web_access", lang), f"/settings/cloud?tab={c.get('category', 'website')}"), (name, None)]),
            page_header(
                _connector_title(platform, name),
                A(t("connectors.back_to_connectors", lang), href=f"/settings/cloud?tab={c.get('category', 'website')}",
                      cls="btn btn--secondary btn--sm"),
            ),
            _pairing_card(company_id, str(getattr(request.state, "auth_company", {}).get("name") or ""), lang)
            if platform == "celerp" else "",
            body,
            await _first_sync_summary(token, platform, config, lang),
            await _from_accountant_section(token, lang) if platform == "celerp" else "",
            await _fund_defaults_card(token, platform),
            _sync_accounts_card(lang) if platform == "celerp" else "",
            title=f"{name} - Celerp",
            nav_active="settings",
            request=request,
        )

    async def _fund_default_of(request: Request, platform: str, origin: str, source_key: str):
        """The page's view and the connection (``origin``, ``source_key``) it shows, or the
        reason there is none as a cell error."""
        from ui.api_client import APIError
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error"), None
        try:
            found = await _defaults_view(token, platform)
        except APIError as e:
            return P(refusal_text(e.detail), cls="cell-error"), None
        if found is None:
            return P(t("fund.not_enabled"), cls="cell-error"), None
        view, items = found
        item = next((i for i in items if i["origin"] == origin and i["source_key"] == source_key), None)
        if item is None:
            return P(t("fund.connection_unknown"), cls="cell-error"), None
        return view, item

    @app.get("/settings/connectors/{platform}/fund-default")
    async def connection_default_field(request: Request, platform: str, origin: str = "", source_key: str = "",
                                       edit: int = 0):
        """A connection's standing fund: its display, or (``edit``) its fund select."""
        view, item = await _fund_default_of(request, platform, origin, source_key)
        if item is None:
            return view
        return connection_default(view, item, saving={} if edit and view.editable else None)

    @app.post("/settings/connectors/{platform}/fund-default")
    async def connection_default_save(request: Request, platform: str):
        """Set, change or clear (no value) a connection's standing fund. The saved default is
        drawn again with a toast; a refusal keeps the choice in the select with the reason and
        Try again."""
        from ui import api_client as api
        from ui.components.shell import toast_header
        form = dict(await request.form())
        view, item = await _fund_default_of(request, platform, form.get("origin") or "", form.get("source_key") or "")
        if item is None:
            return view
        value = form.get("value") or None
        body = {"origin": item["origin"], "source_key": item["source_key"], "value": value,
                "expected_version": int(form.get("expected_version") or 0), "request_key": form.get("request_key") or ""}
        try:
            await api.set_connection_default(_token(request), body)
        except api.APIError as e:
            return connection_default(view, item, saving=form, error=refusal_text(e.detail))
        _, saved = await _fund_default_of(request, platform, item["origin"], item["source_key"])
        message = t("fund.default_saved" if value else "fund.default_cleared", source=item.get("label") or "")
        return html_response(connection_default(view, saved or item), headers=toast_header(message, "success"))

    async def _opening_press(request: Request):
        """The checked press and the fresh Stripe read for its bank, or the answer to give."""
        from ui.api_client import APIError, raise_if_signed_out, stripe_opening_balance

        token = _token(request)
        if not token:
            return None, Span(t("error.session_expired"), cls="flash flash--warning")
        press = _opening_form(await request.form())
        if press is None:
            return None, html_response(P(t("error.invalid_value"), cls="flash flash--warning"), status_code=422)
        try:
            answer = await stripe_opening_balance(token)
        except APIError as e:
            raise_if_signed_out(e)
            return None, await _opening_answer(request, P(refusal_text(e.detail), cls="flash flash--warning"))
        if answer.get("balances") is None:
            return None, await _opening_answer(
                request, P(_opening_unavailable(answer, get_lang(request)), cls="flash flash--warning"))
        row = next((b for b in answer["balances"] if b.get("bank_id") == press[0]), None)
        if row is None:
            return None, await _opening_answer(
                request, P(t("acct.err_bank_account_not_found"), cls="flash flash--warning"))
        return (token, press, row, answer["date"]), None

    async def _opening_answer(request: Request, message: FT) -> FT:
        """The card's opening balance block redrawn from a fresh read, with ``message``."""
        return await _stripe_opening(_token(request), get_lang(request), message)

    @app.post("/settings/connectors/stripe/opening-balance")
    async def connector_stripe_set_opening(request: Request):
        """HTMX: set the Stripe bank's opening balance to the figure the card showed. The
        figure and date come from a fresh Stripe read; a shown figure that no longer matches
        it is refused as stale. The answer names the figure before, with Undo."""
        from celerp.services.money import to_decimal
        from ui.api_client import APIError, raise_if_signed_out, set_bank_opening, typed_amount

        pressed, refused = await _opening_press(request)
        if refused is not None:
            return refused
        token, (bank_id, amount, key), row, day = pressed
        if row.get("amount") is None or amount != to_decimal(row["amount"]):
            return await _opening_answer(request, P(t("connectors.stripe_balance_moved"), cls="flash flash--warning"))
        try:
            result = await set_bank_opening(token, bank_id, typed_amount(row["amount"]), day, key)
        except APIError as e:
            raise_if_signed_out(e)
            return await _opening_answer(request, P(refusal_text(e.detail), cls="flash flash--warning"))
        previous = result.get("previous_opening")
        return await _opening_answer(request, P(
            Span(t("connectors.stripe_opening_set", bank=row["bank_name"], amount=row["amount"], previous=previous)),
            Button(t("btn.undo"), cls="btn btn--sm btn--outline",
                   hx_post="/settings/connectors/stripe/opening-balance/undo", **_OPENING_TARGET,
                   hx_vals=hx_vals({"bank_id": bank_id, "amount": previous, "key": uuid.uuid4().hex})),
            cls="flash flash--success",
        ))

    @app.post("/settings/connectors/stripe/opening-balance/undo")
    async def connector_stripe_undo_opening(request: Request):
        """HTMX: put the Stripe bank's opening balance back to the figure the answer to
        setting it named. The figure is the one that answer showed; setting a bank's opening
        balance needs the same permission either way."""
        from ui.api_client import APIError, raise_if_signed_out, set_bank_opening, typed_amount

        pressed, refused = await _opening_press(request)
        if refused is not None:
            return refused
        token, (bank_id, amount, key), row, day = pressed
        try:
            await set_bank_opening(token, bank_id, typed_amount(amount), day, key)
        except APIError as e:
            raise_if_signed_out(e)
            return await _opening_answer(request, P(refusal_text(e.detail), cls="flash flash--warning"))
        return await _opening_answer(request, P(
            t("connectors.stripe_opening_undone", bank=row["bank_name"], amount=str(amount)),
            cls="flash flash--success"))

    @app.post("/settings/connectors/stripe/connect")
    async def connector_connect_stripe(request: Request):
        """HTMX: turn on Stripe sync for the Stripe account connected for card payments. The
        answer is the connection's detail, whose next step is reviewing the first sync."""
        from ui.api_client import APIError, connect_stripe, raise_if_signed_out

        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        company_id = _request_company_id(request)
        lang = get_lang(request)
        try:
            await connect_stripe(token)
        except APIError as e:
            raise_if_signed_out(e)
            return _connect_refused(STRIPE, refusal_text(e.detail))
        c = {**_local_connector_entry(STRIPE), **await _stripe_views(token, lang)}
        config = await _get_connector_config(company_id, STRIPE)
        return Div(
            _connector_detail_body(c, await _entity_runs(company_id, STRIPE), config, lang),
            id="connector-card-stripe",
        )

    @app.post("/settings/connectors/{platform}/connect-apikey")
    async def connector_connect_apikey(request: Request, platform: str):
        """HTMX: save API key credentials for a connector (e.g. WooCommerce)."""
        token = _token(request)
        if not token:
            return Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if (err := _validate_platform(platform)):
            return err

        from ui.config import RELAY_URL
        from ui.i18n import get_lang

        company_id = _request_company_id(request)
        lang = get_lang(request)
        form = await request.form()
        # Canonicalise (no trailing slash) so the stored handle matches the store
        # URL WooCommerce sends in webhook deliveries (X-WC-Webhook-Source).
        store_url = form.get("store_url", "").strip().rstrip("/")
        consumer_key = form.get("consumer_key", "").strip()
        consumer_secret = form.get("consumer_secret", "").strip()

        if platform not in ("woocommerce", "celerp"):
            return Span(t("connectors.unknown_connector", lang, platform=platform))
        if platform == "celerp":
            from celerp.services.peer_access import parse_pairing_link
            try:
                store_url, consumer_key = parse_pairing_link(form.get("pairing_link"))
            except ValueError:
                return _connect_refused(platform, t("accountant_access.pairing_link_invalid", lang))
            store_url = store_url.rstrip("/")
        if not consumer_key or (platform == "woocommerce" and not consumer_secret):
            return _connect_refused(platform, t("connectors.missing_credentials", lang))

        if (url_err := _store_url_error(store_url, platform)) is not None:
            return _connect_refused(platform, t(url_err, lang))

        # Validation + storage run in the API process, which holds the live relay
        # session (the UI process has none). The proxy probes the store first, so a
        # bad key/secret/URL fails here with a clear message instead of silently
        # failing on the first background sync.
        from ui.api_client import delete_connector_credentials, store_connector_credentials
        try:
            result = await store_connector_credentials(
                token, platform, consumer_key, consumer_secret, store_url)
        except Exception as exc:
            return _connect_refused(platform, _connect_required(platform, exc, lang) or Span(status_icon("x"), " ", str(exc), cls="flash flash--warning"))

        if not result.get("ok"):
            # Surface a failed store rather than silently rendering "connected".
            err = result.get("error", "")
            detail = refusal_text(result.get("detail"))
            if err == "subscription_required":
                msg = t("connectors.no_subscription", lang)
            elif err in ("store_rejected", "store_unreachable"):
                msg = t("connectors.connect_check_failed", lang, detail=detail.rstrip("."))
            elif err in ("already_connected", "store_changed") and detail:
                msg = detail
            else:
                msg = t("connectors.connect_failed", lang)
            return _connect_refused(platform, msg)

        # Create connector config with defaults
        catalog, _fetch_err, _needs_plan = await _fetch_catalog(RELAY_URL, company_id, token=token)
        c_data = await _catalog_entry(catalog, platform, token)
        config = await _get_connector_config(company_id, platform)
        if config is None:
            return Div(
                Span(
                    t("connectors.connect_failed", lang),
                    cls="flash flash--warning",
                ),
                id=f"connector-card-{platform}",
                cls="connector-card",
            )

        # Connecting starts nothing: the card's one next step is reviewing the first sync.
        last_runs = await _get_last_runs(company_id)
        return _connector_card(c_data, last_runs.get(platform), RELAY_URL, company_id,
                              config=config, lang=lang,
                              attention=_open_attention_count(await _attention(company_id, platform)))
