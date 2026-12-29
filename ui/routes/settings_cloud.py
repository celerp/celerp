# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Settings - Web Access: Celerp Connect connection, TOS, Team infrastructure."""

from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

from ui.components.icons import icon
from fasthtml.common import *
from sqlalchemy.engine import URL, make_url
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from celerp.config_store import merge_packaged_config
from celerp.gateway.state import PAID_TIERS
from ui.components.shell import base_shell, flash, page_header, page_title
from ui.i18n import t, get_lang
from ui.config import get_role as _get_role
from ui.security import owner_refusal

from ui.routes.settings import (
    _check_permission,
    _token,
    _cloud_relay_tab,
    _manage_subscription_link,
    claim_notice_text,
)
from ui.routes.settings_general import _section_breadcrumb
from ui.components.encode import safe_url

logger = logging.getLogger(__name__)

# The only storage backends the infra form and its handlers accept. A value
# outside this set is rejected before it ever reaches celerp-config.json or
# config.toml, since both files are trusted verbatim by the reader that
# selects the storage implementation at startup.
_VALID_STORAGE_BACKENDS = {"local", "s3"}


def _relay_has_paid_access(status: dict) -> bool:
    """Interpret /cloud-status once for UI capability gating.

    Authoritative entitlement wins when available. The legacy transport/token
    fallback is retained only for status-read gaps so existing UI behavior does
    not change; this helper is not an authorization boundary.
    """
    if status.get("entitlement_known"):
        return bool(status.get("entitled"))
    return bool(status.get("connected") or status.get("gateway_token_set"))


def _has_team_features(state: dict) -> bool:
    """Whether Team-tier infrastructure controls should be shown.

    Active entitlement comes from the fetched commercial state's feature flags.
    During grace and after grace those flags are false, so also consult the
    cross-build local infra state: infrastructure stays reachable while grace is
    open, and after grace (an external database still configured on a lapsed
    install) so the user can read the fallback notice and restore a backup.
    get_local_infra_state serves both the packaged (Electron) and self-hosted
    builds, so Team infra visibility is not packaged-only. Fail-closed on a
    neutral state.
    """
    from celerp.gateway.state import get_local_infra_state
    flags = state.get("feature_flags") or {}
    if flags.get("external_db") or flags.get("external_storage"):
        return True
    infra = get_local_infra_state()
    return bool(
        infra["in_grace"]
        or (infra["has_external_url"] and not infra["external_db_entitled"])
        or infra["storage_in_grace"]
        or (infra["has_external_storage"] and not infra["external_storage_entitled"])
    )


def _active_team_entitlement(state: dict) -> bool:
    """Whether the install currently holds an ACTIVE external-infra entitlement.

    The ACTIVE clause only: one of the live feature flags (external_db or
    external_storage) grants it. Unlike the lenient _has_team_features, this
    does NOT pass a lapsed-but-configured install, so it is the predicate that
    authorizes a write which ESTABLISHES external infra. Fail-closed on a
    neutral state.
    """
    flags = state.get("feature_flags") or {}
    return bool(flags.get("external_db") or flags.get("external_storage"))


async def _commercial_state(request: Request) -> dict:
    """Fetch the live commercial state from the API once per request, memoized on
    request.state so both the tab decision and any consumer share one call.

    Fails closed to a neutral empty state: a missing token or any fetch error
    yields {} so the page renders with the neutral (no-team) tab set rather than
    fabricating entitlement or 500-ing."""
    cached = getattr(request.state, "commercial_state", None)
    if cached is not None:
        return cached
    from ui.config import get_token
    import ui.api_client as _api
    token = get_token(request)
    if not token:
        request.state.commercial_state = {}
        return {}
    try:
        state = await _api.get_commercial_state(token)
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    request.state.commercial_state = state
    return state


def _is_owner_admin(request: Request) -> bool:
    return _get_role(request) in ("owner", "admin")


def _can_claim_partner(request: Request) -> bool:
    """Every unmanaged install can adopt a partner, with Web Access on or off; a
    partner-managed install already has one."""
    from celerp.gateway.state import get_commercial_mode
    return _is_owner_admin(request) and get_commercial_mode() != "partner_managed"


async def _manage_subscription(token: str, token_bound: bool) -> FT | str:
    """The way to billing for the installation owner of a saved account that Celerp bills.
    Disconnecting or a lost connection does not stop billing, so the connection state has
    no say, and the link stays outside the connection card that those changes replace."""
    import ui.api_client as api
    from celerp.gateway.state import get_commercial_mode
    if (token_bound and get_commercial_mode() != "partner_managed"
            and await api.installation_owner(token)):
        return P(_manage_subscription_link())
    return ""


async def _partner_tab(token: str, token_bound: bool, lang: str) -> FT:
    """The claim form, or the free account a claim needs first, which returns here."""
    if token_bound:
        return _partner_claim_card(lang=lang)
    from ui.routes.account import account_panel, signup_methods
    methods = await signup_methods(token)
    return account_panel(lang, google=bool(methods.get("google")),
                         next_action="partner", counts=methods)


def _cloud_tabs(active: str, has_team_features: bool = False, can_claim: bool = False,
                lang: str = "en", connected: bool = True) -> FT:
    """The Web Access tab row, the same on every page of the row. While Web Access is off
    (``connected`` False) the row is the page itself and the partner tab."""
    tabs = [("status", t("settings.team_url" if connected else "settings_cloud.web_access", lang))]
    if connected:
        if has_team_features:
            tabs.append(("infrastructure", t("cloud.tab_infrastructure", lang)))
        # One tab per connector category, labelled by what the sync does for the
        # customer (same keys as the old in-tab section headings).
        tabs.append(("website", t("connectors.group_website", lang)))
        tabs.append(("accounting", t("connectors.group_accounting", lang)))
        # Payments lives with Web Access: it only works cloud-connected, and a
        # not-yet-connected visitor lands amid the plans/features pitch instead of
        # a dead Connect button. Links to its own page (needs live status).
        tabs.append(("payments", t("nav.payments", lang)))
    if can_claim:
        tabs.append(("partner", t("settings_cloud.partner_tab", lang)))
    return Div(
        *[
            A(label,
              href="/settings/payments" if key == "payments" else f"/settings/cloud?tab={key}",
              cls=f"tab {'tab--active' if key == active else ''}")
            for key, label in tabs
        ],
        cls="settings-tabs",
    )


def _feature_card(glyph, title: str, desc: str, lang: str = "en") -> FT:
    return Div(
        Div(glyph, cls="cloud-feature-card__icon"),
        Div(title, cls="cloud-feature-card__title"),
        Div(desc, cls="cloud-feature-card__desc"),
        cls="cloud-feature-card",
    )


def _plan_card(name: str, price: str, desc: str, bullets: list[str], subscribe_url: str, interval_label: str, featured: bool = False, lang: str = "en", cta_label: str | None = None) -> FT:
    card_cls = "cloud-plan-card cloud-plan-card--featured" if featured else "cloud-plan-card"
    return Div(
        Div(name, cls="cloud-plan-card__name"),
        *([Div(price, Span(interval_label), cls="cloud-plan-card__price")] if price else []),
        Div(desc, cls="cloud-plan-card__desc"),
        Ul(*[Li(b) for b in bullets]),
        A(cta_label or t("cloud.start_trial", lang), href=safe_url(subscribe_url), target="_blank", cls="btn btn--primary btn--sm"),
        cls=card_cls,
    )


def _value_prop_page(iid: str, lang: str = "en",
                     catalog: dict | None = None) -> FT:
    """Full value-proposition landing page shown when not connected to cloud."""
    return Div(
        # Hero - explain the relay concept simply
        Div(
            H2(t("cloud.hero_title", lang)),
            P(t("cloud.hero_desc1", lang)),
            P(
                t("cloud.hero_desc2", lang),
                cls="settings-cloud-ready",
            ),
            cls="cloud-hero",
        ),
        _plans_ad(iid, lang=lang, catalog=catalog),
        # Already subscribed / connect section
        _connect_section(iid, lang=lang),
        cls="content-area",
    )


def _plans_ad(iid: str, lang: str = "en", catalog: dict | None = None) -> FT:
    """Render partner target-tier offers or the direct live-price grid."""
    from celerp.gateway.state import get_commercial_mode
    if get_commercial_mode() == "partner_managed":
        return _partner_offer(iid, lang=lang)
    return _direct_plans(iid, lang=lang, catalog=catalog)


def _partner_offer(iid: str, lang: str = "en") -> FT:
    from ui.components.cloud_gate import commercial_cta
    from celerp.gateway.state import get_offer, get_partner_identity
    from ui.components.table import fmt_money

    identity = get_partner_identity() or {}
    partner_name = identity.get("display_name") or ""
    partner_url, partner_label = commercial_cta(
        "subscribe", "", t("cloud.start_trial", lang), lang)
    children: list = []
    if partner_name:
        children.append(Div(partner_name, cls="cloud-partner-offer__partner"))

    cards = []
    target_offers = [(tier, get_offer(tier)) for tier in PAID_TIERS]
    # Rolling-deploy compatibility: an older relay exposes only the legacy
    # current-tier offer. Use it only when no target-tier map arrived.
    if not any(offer for _, offer in target_offers):
        target_offers = [("", get_offer())]
    for tier, offer in target_offers:
        if not offer:
            continue
        amount = offer.get("retail_amount")
        currency = offer.get("currency")
        exponent = offer.get("currency_exponent")
        if not (
            isinstance(amount, int) and not isinstance(amount, bool)
            and isinstance(currency, str)
            and isinstance(exponent, int) and not isinstance(exponent, bool)
            and 0 <= exponent <= 4
            and offer.get("display_name")
        ):
            continue
        bullets = [b for b in (offer.get("service_bullets") or []) if isinstance(b, str)]
        interval_label = (
            t("settings_cloud.per_year", lang)
            if offer.get("billing_interval") == "year"
            else t("settings_cloud.per_mo", lang))
        cards.append(_plan_card(
            offer["display_name"],
            fmt_money(amount / 10 ** exponent, currency),
            offer.get("service_description") or "",
            bullets, partner_url, interval_label,
            featured=tier == "ai", cta_label=partner_label, lang=lang))
    if cards:
        children.append(Div(*cards, cls="cloud-plans"))
    else:
        children.append(A(
            partner_label, href=safe_url(partner_url), target="_blank",
            cls="btn btn--primary btn--sm cloud-partner-offer__contact"))
    children.append(Div(
        t("cloud.partner_managed_note", lang), cls="cloud-partner-offer__note"))
    return Div(*children, cls="cloud-partner-offer")


def _direct_plan_price(catalog: dict | None, sku: str, lang: str) -> tuple[str, str]:
    from ui.components.table import fmt_money
    plans = catalog.get("plans") if isinstance(catalog, dict) else None
    data = plans.get(sku) if isinstance(plans, dict) else None
    if not isinstance(data, dict):
        return "", ""
    amount = data.get("unit_amount")
    currency = data.get("currency")
    exponent = data.get("currency_exponent")
    interval = data.get("billing_interval")
    if not (
        isinstance(amount, int) and not isinstance(amount, bool) and amount >= 0
        and isinstance(currency, str)
        and isinstance(exponent, int) and not isinstance(exponent, bool)
        and 0 <= exponent <= 4 and interval in ("month", "year")
    ):
        return "", ""
    return (
        fmt_money(amount / 10 ** exponent, currency),
        t("settings_cloud.per_year", lang)
        if interval == "year" else t("settings_cloud.per_mo", lang))


def _direct_plans(iid: str, lang: str = "en", catalog: dict | None = None) -> FT:
    from ui.components.cloud_gate import subscribe_url
    cloud_price, cloud_interval = _direct_plan_price(
        catalog, "cloud_monthly", lang)
    ai_price, ai_interval = _direct_plan_price(
        catalog, "ai_monthly", lang)
    return Div(
        Div(
            _feature_card(icon("link"), t("cloud.feature_url_title", lang), t("cloud.feature_url_desc", lang), lang=lang),
            _feature_card(icon("hard-drive"), t("cloud.feature_backup_title", lang), t("cloud.feature_backup_desc", lang), lang=lang),
            _feature_card(icon("bot"), t("cloud.feature_ai_title", lang), t("cloud.feature_ai_desc", lang), lang=lang),
            cls="cloud-features"),
        Div(
            _feature_card(icon("shopping-cart"), t("cloud.feature_website_title", lang), t("cloud.feature_website_desc", lang), lang=lang),
            _feature_card(icon("chart-column"), t("cloud.feature_accounting_title", lang), t("cloud.feature_accounting_desc", lang), lang=lang),
            _feature_card(icon("credit-card"), t("cloud.feature_payments_title", lang), t("cloud.feature_payments_desc", lang), lang=lang),
            cls="cloud-features"),
        Div(
            Div(t("cloud.trial_head", lang), cls="cloud-trial-banner__head"),
            Div(t("cloud.trial_sub", lang), cls="cloud-trial-banner__sub"),
            cls="cloud-trial-banner"),
        Div(
            _plan_card(
                t("cloud.plan_cloud_name", lang), cloud_price,
                t("cloud.plan_cloud_desc", lang),
                [t("cloud.plan_cloud_b1", lang), t("cloud.plan_cloud_b2", lang),
                 t("cloud.plan_cloud_b3", lang), t("cloud.plan_cloud_b4", lang)],
                subscribe_url("cloud"), cloud_interval, lang=lang),
            _plan_card(
                t("cloud.plan_ai_name", lang), ai_price,
                t("cloud.plan_ai_desc", lang),
                [t("cloud.plan_ai_b1", lang), t("cloud.plan_ai_b2", lang),
                 t("cloud.plan_ai_b3", lang)],
                subscribe_url("ai"), ai_interval, featured=True, lang=lang),
            cls="cloud-plans"))


def _connect_section(iid: str, lang: str = "en") -> FT:
    """The Celerp-account surface in its claim-led variant (this page's context
    is an existing/prospective subscriber). ONE component app-wide - see
    ui/routes/account.py. Keeps id="cloud-relay-tab" so the shipped
    cloud-activate/cloud-claim responses replace the same element."""
    from ui.routes.account import account_panel
    return account_panel(lang, intent="claim", panel_id="cloud-relay-tab")


def _parse_db_url(url: str) -> dict:
    """Parse a database URL into display components using SQLAlchemy's
    structural URL parser, which handles percent-encoding, IPv6 host
    literals, and reserved characters in the password correctly instead of a
    naive urlparse that only works for the simplest case."""
    try:
        parsed = make_url(url)
        return {
            "host": parsed.host or "",
            "port": str(parsed.port or 5432),
            "name": parsed.database or "",
            "user": parsed.username or "",
            "has_password": bool(parsed.password),
        }
    except Exception:
        return {"host": "", "port": "5432", "name": "", "user": "", "has_password": False}


def _build_db_url(host: str, port: int, name: str, user: str, password: str | None) -> str:
    """Build a postgresql+asyncpg URL from components with SQLAlchemy's URL
    builder, which percent-encodes the user, password, and host correctly
    (reserved characters, IPv6 literals) instead of hand-built interpolation."""
    return URL.create(
        "postgresql+asyncpg",
        username=user,
        password=password or None,
        host=host,
        port=port,
        database=name,
    ).render_as_string(hide_password=False)


def _masked_db_url(url: str) -> str:
    """Return the URL with its password redacted for display, via the
    structural parser so a password containing '@' or other reserved
    characters cannot break the mask (a plain string.replace could match the
    wrong '@' or miss an encoded one)."""
    if not url:
        return url
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        # An unparseable DSN can still carry an embedded secret, so it is never
        # echoed back: it fails closed to an inert marker that names nothing and
        # cannot be mistaken for a usable connection target.
        return "***"


def _url_password(url: str) -> str | None:
    """Return the password embedded in a database URL, or None when there is
    none or the URL cannot be parsed."""
    if not url:
        return None
    try:
        return make_url(url).password
    except Exception:
        return None


def _valid_s3_endpoint(endpoint: str) -> bool:
    """An S3-compatible endpoint must be a well-formed https URL: a plain
    http endpoint would send the access key and secret key in the clear."""
    if not endpoint:
        return False
    try:
        parsed = urlparse(endpoint)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.hostname)


# Sentinel distinguishing "caller passed no packaged config" (read it here) from
# an explicit None ("not a packaged build, use runtime settings"), so the render
# path can read the packaged config once and pass it to both infra sections.
_UNSET = object()

# Escape-to-blur for click-to-edit-style fields (GDR 2j: Esc always exits a
# field). Matches the established convention already used elsewhere in the app
# (ui/routes/accounting.py, ui/routes/inventory.py) rather than inventing a new
# pattern for this screen.
_ESC_BLUR = "if(event.key==='Escape'){this.blur();event.preventDefault();}"


def _packaged_infra_or_none() -> dict | None:
    """The Electron-owned packaged config when this build is packaged
    (CELERP_DATA_DIR set), else None so the caller sources infra values from the
    runtime settings. A packaged build whose config is unreadable yields {},
    which each field treats the same as an absent key and falls back per field."""
    import os
    if not os.environ.get("CELERP_DATA_DIR"):
        return None
    return _read_packaged_config()


def _infra_db_section(packaged=_UNSET) -> FT:
    from celerp.config import settings, read_config
    if packaged is _UNSET:
        packaged = _packaged_infra_or_none()

    # In a packaged build the form must show the configured external target, not
    # the runtime database_url (which points at the local store while grace has
    # it running locally). The backup that gates the restore button lives in the
    # same packaged config; self-hosted keeps both in config.toml. An unset or
    # unreadable packaged URL falls back to the honest runtime URL.
    if packaged is not None:
        current_url = packaged.get("external_db_url") or settings.database_url
        prev_url = packaged.get("external_db_url_backup", "") or ""
    else:
        current_url = settings.database_url
        cfg = read_config()
        prev_url = cfg.get("database_backup", {}).get("previous_url", "") or ""
    db = _parse_db_url(current_url)
    masked_url = _masked_db_url(current_url)

    return Div(
        H3(t("page.database")),
        P(t("settings.current"),
            Code(masked_url, cls="settings-small-text"),
            cls="settings-hint",
        ),
        P(t("settings._changing_the_database_requires_a_restart_and_data"),
            cls="flash flash--warning settings-section-copy",
        ),
        Form(
            Div(
                Label(t("label.host"), For="db_host"),
                Input(id="db_host", name="db_host", placeholder="localhost",
                      value=db["host"], cls="input", onkeydown=_ESC_BLUR),
                cls="form-row",
            ),
            Div(
                Label(t("label.port"), For="db_port"),
                Input(id="db_port", name="db_port", type="number", value=db["port"], cls="input",
                      onkeydown=_ESC_BLUR),
                cls="form-row",
            ),
            Div(
                Label(t("label.database_name"), For="db_name"),
                Input(id="db_name", name="db_name", placeholder="celerp",
                      value=db["name"], cls="input", onkeydown=_ESC_BLUR),
                cls="form-row",
            ),
            Div(
                Label(t("label.username"), For="db_user"),
                Input(id="db_user", name="db_user", placeholder="celerp",
                      value=db["user"], cls="input", onkeydown=_ESC_BLUR),
                cls="form-row",
            ),
            Div(
                Label(t("label.password"), For="db_pass"),
                Input(id="db_pass", name="db_pass", type="password",
                      placeholder=t("settings_cloud.password_unchanged_placeholder")
                      if db["has_password"] else "••••••••",
                      cls="input", onkeydown=_ESC_BLUR),
                cls="form-row",
            ),
            Div(
                Label(
                    Input(type="checkbox", name="db_clear_password", value="1"),
                    Span(t("settings_cloud.clear_password_label")),
                    cls="settings-toggle",
                ),
                cls="form-group",
            ) if db["has_password"] else "",
            Div(
                Button(t("btn.test_connection"),
                    type="button",
                    cls="btn btn--outline btn--sm",
                    hx_post="/settings/cloud/test-db",
                    hx_include="closest form",
                    hx_target="#db-test-result",
                    hx_swap="innerHTML",
                    **{"hx-disabled-elt": "this"},
                ),
                Button(t("btn.save_restart"), type="submit", cls="btn btn--primary btn--sm",
                       hx_confirm=t("settings_cloud.restart_server_confirm")),
                cls="settings-action-group mt-xs",
            ),
            Div(id="db-test-result", cls="infra-test-result"),
            hx_post="/settings/cloud/save-infra",
            hx_target="#db-test-result",
            cls="infra-form",
            # A <form> has no cascading disabled, so target the submit button
            # itself: it is disabled for the duration of the request, single-
            # flighting a rapid second Save & Restart.
            **{"hx-disabled-elt": "find button[type='submit']"},
        ),
        # Restore previous button (GDR undo support)
        Div(
            Button(t("btn._restore_previous_db_settings"),
                cls="btn btn--outline btn--sm",
                hx_post="/settings/cloud/restore-db",
                hx_target="#restore-db-result",
                hx_swap="innerHTML",
                hx_confirm=t("settings_cloud.restore_db_confirm"),
                **{"hx-disabled-elt": "this"},
            ),
            Div(id="restore-db-result", cls="infra-test-result"),
            cls="mt-sm",
        ) if prev_url else "",
        cls="infra-section",
    )


def _infra_storage_section(packaged=_UNSET) -> FT:
    from celerp.config import settings
    if packaged is _UNSET:
        packaged = _packaged_infra_or_none()

    # Packaged builds store storage under storage_mode (mapped to the runtime
    # storage_backend) plus the storage_s3_* keys; self-hosted uses the runtime
    # settings. The secret key is never sourced into the form in either mode.
    if packaged is not None:
        backend = packaged.get("storage_mode") or "local"
        s3_endpoint = packaged.get("storage_s3_endpoint", "") or ""
        s3_bucket = packaged.get("storage_s3_bucket", "") or ""
        s3_access_key = packaged.get("storage_s3_access_key", "") or ""
    else:
        backend = settings.storage_backend or "local"
        s3_endpoint = settings.storage_s3_endpoint
        s3_bucket = settings.storage_s3_bucket
        s3_access_key = settings.storage_s3_access_key

    return Div(
        H3(t("page.file_storage")),
        Form(
            Div(
                Label(t("label.backend"), For="storage_backend"),
                Select(
                    Option(t("settings.local_filesystem"), value="local", selected=backend == "local"),
                    Option("S3-Compatible", value="s3", selected=backend == "s3"),
                    id="storage_backend",
                    name="storage_backend",
                    cls="input",
                    onchange="document.getElementById('s3-fields').style.display=this.value==='s3'?'block':'none';",
                ),
                cls="form-row",
            ),
            Div(
                Div(
                    Label(t("label.endpoint_url"), For="s3_endpoint"),
                    Input(id="s3_endpoint", name="s3_endpoint",
                          placeholder="https://s3.amazonaws.com", value=s3_endpoint,
                          cls="input", onkeydown=_ESC_BLUR),
                    cls="form-row",
                ),
                Div(
                    Label(t("label.bucket_name"), For="s3_bucket"),
                    Input(id="s3_bucket", name="s3_bucket", placeholder="my-celerp-bucket",
                          value=s3_bucket, cls="input", onkeydown=_ESC_BLUR),
                    cls="form-row",
                ),
                Div(
                    Label(t("label.access_key"), For="s3_access_key"),
                    Input(id="s3_access_key", name="s3_access_key", placeholder="AKIAIOSFODNN7EXAMPLE",
                          value=s3_access_key, cls="input", onkeydown=_ESC_BLUR),
                    cls="form-row",
                ),
                Div(
                    Label(t("label.secret_key"), For="s3_secret_key"),
                    Input(id="s3_secret_key", name="s3_secret_key", type="password",
                          placeholder="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", cls="input",
                          onkeydown=_ESC_BLUR),
                    cls="form-row",
                ),
                id="s3-fields",
                style=f"display:{'block' if backend == 's3' else 'none'};",
            ),
            Div(
                Button(t("btn.test_connection"),
                    type="button",
                    cls="btn btn--outline btn--sm",
                    hx_post="/settings/cloud/test-storage",
                    hx_include="closest form",
                    hx_target="#storage-test-result",
                    hx_swap="innerHTML",
                    **{"hx-disabled-elt": "this"},
                ),
                Button(t("btn.save_restart"), type="submit", cls="btn btn--primary btn--sm",
                       hx_confirm=t("settings_cloud.restart_server_confirm")),
                cls="settings-action-group mt-xs",
            ),
            Div(id="storage-test-result", cls="infra-test-result"),
            hx_post="/settings/cloud/save-infra",
            hx_target="#storage-test-result",
            cls="infra-form",
            # Disable the submit button (not the <form>, which does not cascade)
            # for the request, single-flighting a rapid second Save & Restart.
            **{"hx-disabled-elt": "find button[type='submit']"},
        ),
        cls="infra-section",
    )


def _format_deadline(value) -> str:
    """Format an ISO-8601 grace deadline as a plain date. An unparseable value
    falls back to its raw string rather than raising."""
    if not value:
        return ""
    from datetime import datetime, timezone
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return str(value)


def _append_renewal(children: list, lang: str) -> None:
    """Append the renewal affordance: a neutral renewal hint plus one actionable
    renewal control. The control's href and label come from commercial_cta, so it
    tracks the install's commercial mode - the in-app checkout on a direct install,
    the partner support URL/email (or Enterprise) on a partner-managed one - and
    never reads as a direct-price CTA that opens partner support."""
    from ui.components.cloud_gate import commercial_cta
    children.append(P(t("grace.renew", lang), cls="settings-hint"))
    href, label = commercial_cta("subscribe", "cloud", t("cloud.start_trial", lang), lang)
    children.append(A(label, href=safe_url(href), target="_blank", cls="btn btn--sm btn--primary"))


def _grace_notice(state: dict, lang: str = "en") -> FT | None:
    """Grace-period banner (during grace) or the after-grace persistent notice.

    Branched by which resource has lapsed - database, storage, or both - so the
    copy names the resource that is actually affected rather than always
    reading as a database notice when only storage lapsed. During grace: the
    renewal deadline, that the external resource stays customer-owned, and the
    renewal affordance. After grace: that the app has fallen back to local, that
    the external resource is still available to reselect, and a warning that
    reselecting risks divergence. Returns None when neither state applies.
    """
    db_in_grace = bool(state.get("in_grace"))
    storage_in_grace = bool(state.get("storage_in_grace"))
    db_lapsed = bool(state.get("has_external_url") and not state.get("external_db_entitled"))
    storage_lapsed = bool(
        state.get("has_external_storage") and not state.get("external_storage_entitled"))

    if db_in_grace and storage_in_grace:
        prefix = "both"
    elif storage_in_grace:
        prefix = "storage"
    elif db_in_grace:
        prefix = ""
    elif db_lapsed and storage_lapsed:
        prefix = "both"
    elif storage_lapsed and not db_lapsed:
        prefix = "storage"
    elif db_lapsed:
        prefix = ""
    else:
        return None

    def key(default_name: str, resource_name: str) -> str:
        return f"grace.{prefix}_{resource_name}" if prefix else f"grace.{default_name}"

    if db_in_grace or storage_in_grace:
        children = [
            P(t(key("deadline", "deadline"), lang,
                deadline=_format_deadline(state.get("grace_period_ends")))),
            P(t(key("external_owned", "owned"), lang), cls="settings-hint"),
        ]
        _append_renewal(children, lang)
        return Div(*children, cls="flash flash--warning settings-section-copy")

    children = [
        P(t(key("local_now", "local_now"), lang)),
        P(t(key("external_available", "available"), lang), cls="settings-hint"),
        P(t(key("divergence_warning", "divergence_warning"), lang), cls="settings-hint"),
    ]
    _append_renewal(children, lang)
    return Div(*children, cls="flash flash--warning settings-section-copy")


def _infrastructure_tab(grace_notice: FT | None = None, owner: bool = False) -> FT:
    """Team plan infrastructure config: external DB + S3 storage. The grace or
    after-grace notice, when present, sits above the config sections. Only the
    installation owner is offered the config sections."""
    children: list = []
    if grace_notice is not None:
        children.append(grace_notice)
    if not owner:
        children.append(P(t("settings_cloud.infra_owner_only"), cls="text-muted"))
        return Div(*children, cls="settings-card")
    _packaged_infra = _packaged_infra_or_none()
    children.extend([_infra_db_section(_packaged_infra), _infra_storage_section(_packaged_infra)])
    return Div(*children, cls="settings-card")


def _backup_summary_card(gw_ok: bool = False, backup_data: dict | None = None) -> FT | None:
    """Compact backup status card for the cloud settings page.

    Returns None when there is nothing to show (not connected, or no backup
    data yet) so the caller renders no empty card, rather than an empty
    .settings-card box."""

    if not gw_ok or backup_data is None:
        return None

    def _last_run(entry: dict) -> str:
        last = entry.get("last_run")
        ok = entry.get("ok")
        if last is None:
            return t("settings.pending")
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(last).astimezone(timezone.utc)
            stamp = dt.strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            stamp = last
        if ok is False:
            err = entry.get("error") or ""
            return f"{stamp} - {t('settings.failed')}{': ' + err if err else ''}"
        return " - ".join([stamp, *entry.get("warnings", [])])

    def _time_until(iso: str | None) -> str:
        if iso is None:
            return t("settings.not_scheduled")
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso)
        delta = dt - datetime.now(timezone.utc)
        hours = int(delta.total_seconds() // 3600)
        mins = int((delta.total_seconds() % 3600) // 60)
        return t("settings_cloud.in_hours_mins", hours=hours, mins=mins) if hours > 0 else t("settings_cloud.in_mins", mins=mins)

    cloud_section = Div(
        Div(
            H4(t("page.cloud_backups"), style="margin:0;"),
            A(t("system_recovery.title"), href="/settings/system-recovery",
              cls="settings-hint", style="font-size:0.82rem;"),
            cls="settings-infra-heading",
        ),
        Table(
            Tr(Td(t("settings.last_db_backup"), cls="detail-label"), Td(_last_run(backup_data["db"]))),
            Tr(Td(t("settings.next_db_backup"), cls="detail-label"), Td(_time_until(backup_data["next_db_utc"]))),
            cls="detail-table",
        ),
    )

    return Div(
        cloud_section,
        id="cloud-backup-card",
        cls="settings-card",
    )


async def _relay_state(token) -> tuple[str, str, str, bool, bool, bool, bool | None]:
    """Fetch transport state plus authoritative entitlement state when known."""
    from celerp.gateway.client import get_client as _local_get_client
    import ui.api_client as _api
    from ui.api_client import APIError as _APIError
    relay_status = "inactive"
    public_url = ""
    tier = ""
    disconnected = False
    token_bound = False
    entitlement_known = False
    entitled: bool | None = None
    try:
        rs = await _api.get_relay_status(token)
        relay_status = rs.get("relay_status", "inactive")
        public_url = rs.get("public_url", "")
        tier = rs.get("tier") or ""
        disconnected = bool(rs.get("cloud_disconnected"))
        token_bound = bool(rs.get("gateway_token_set"))
        entitlement_known = bool(rs.get("entitlement_known"))
        if entitlement_known and rs.get("entitled") is not None:
            entitled = bool(rs.get("entitled"))
    except (_APIError, Exception):
        lc = _local_get_client()
        relay_status = lc.relay_status if lc else "inactive"
    return (
        relay_status, public_url, tier, disconnected,
        token_bound, entitlement_known, entitled,
    )


def _partner_claim_card(lang: str = "en", error: str | None = None) -> FT:
    """Neutral partner-claim card: a claim-code field and a Review button.

    Distinct from the subscription email-claim flow. Resolving previews the
    partner behind a code without binding anything; nothing is committed until
    the owner accepts on the preview."""
    children = [
        H3(t("settings_cloud.partner_claim_title", lang), cls="settings-section-title"),
        P(t("settings_cloud.partner_claim_desc", lang), cls="settings-hint"),
    ]
    if error:
        # role="alert" announces the failed lookup to assistive tech, matching
        # the app's established error/flash semantics rather than a
        # visual-only paragraph.
        children.append(P(error, cls="text-error settings-form-notice", role="alert"))
    children.append(
        Form(
            Label(t("settings_cloud.partner_claim_label", lang), For="claim_token"),
            Input(name="claim_token", id="claim_token", type="text", autocomplete="off",
                  placeholder=t("settings_cloud.partner_claim_token_placeholder", lang),
                  cls="input settings-cloud-address", onkeydown=_ESC_BLUR),
            Button(t("settings_cloud.partner_claim_review", lang),
                   type="submit", cls="btn btn--primary"),
            Span(cls="spinner htmx-indicator", id="partner-claim-spinner"),
            hx_post="/settings/partner-claim/resolve",
            hx_target="#partner-claim-card",
            hx_swap="outerHTML",
            hx_indicator="#partner-claim-spinner",
            cls="settings-cloud-domain-form",
            # Disable the Review submit button (not the <form>) for the request,
            # single-flighting a rapid second claim lookup.
            **{"hx-disabled-elt": "find button[type='submit']"},
        )
    )
    return Div(*children, id="partner-claim-card", cls="settings-card")


def _partner_managed_note(lang: str = "en") -> FT:
    """Neutral note shown in place of the claim-entry control on a partner_managed
    install: the claim control is intentionally withheld, and its absence is stated
    with the generic managed-by note rather than left silent. No partner name is
    interpolated (no fabricated identity)."""
    return Div(
        P(t("cloud.partner_managed_note", lang), cls="settings-hint"),
        id="partner-managed-note", cls="settings-card",
    )


def _partner_claim_preview(identity: dict, claim_token: str, lang: str = "en") -> FT:
    """Preview of the partner behind a resolved claim, with Accept and Decline.

    Accept is the one deliberate commit; the disable-on-submit posture stops a
    double-click from double-submitting. Decline binds nothing and restores the
    neutral card."""
    # Both values are relay-controlled and reach an href, so each is routed
    # through the shared app-side validator before it can render: a hostile
    # email or URL is dropped to empty and its anchor is simply omitted, never
    # echoed raw. The outbound link carries rel="noopener noreferrer" so the
    # partner page cannot reach back through window.opener nor read the referrer.
    from celerp.gateway.state import safe_support_email, safe_support_url
    support_email = safe_support_email(identity.get("support_email"))
    support_url = safe_support_url(identity.get("support_url"))
    support_children: list = []
    if support_email:
        support_children.append(A(support_email, href=safe_url(f"mailto:{support_email}"),
                                   cls="settings-value settings-value-line"))
    if support_url:
        support_children.append(A(
            t("cloud.partner_support", lang),
            href=safe_url(support_url), target="_blank", rel="noopener noreferrer",
            cls="btn btn--outline btn--sm mt-xs"))
    return Div(
        H3(t("settings_cloud.partner_claim_title", lang), cls="settings-section-title"),
        P(t("settings_cloud.partner_claim_managed_by", lang), cls="settings-hint"),
        Div(identity.get("display_name") or "--", cls="settings-value settings-managed-name"),
        *([Div(*support_children, cls="settings-form-notice")] if support_children else []),
        Div(
            Button(t("btn.accept", lang),
                   cls="btn btn--primary",
                   hx_post="/settings/partner-claim/accept",
                   hx_vals=json.dumps({"claim_token": claim_token}),
                   hx_target="#partner-claim-card",
                   hx_swap="outerHTML",
                   hx_indicator="#partner-claim-spinner",
                   **{"hx-disabled-elt": "this"}),
            Button(t("btn.decline", lang),
                   cls="btn btn--outline",
                   hx_post="/settings/partner-claim/decline",
                   hx_target="#partner-claim-card",
                   hx_swap="outerHTML"),
            Span(cls="spinner htmx-indicator", id="partner-claim-spinner"),
            cls="settings-action-group settings-section-offset",
        ),
        id="partner-claim-card", cls="settings-card",
    )


def setup_routes(app):

    @app.get("/settings/cloud-relay-tab")
    async def cloud_relay_tab_fragment(request: Request):
        """HTMX fragment: re-render the relay tab with fresh state.

        Polled by the connecting card so the connection outcome (account view
        or the failure card) appears without a manual page reload.
        """
        token = _token(request)
        if not token:
            return Response(status_code=401)
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        relay_status, public_url, tier, disconnected, token_bound, known, entitled = await _relay_state(token)
        return _cloud_relay_tab(
            relay_status=relay_status, public_url=public_url,
            tier=tier, token_bound=token_bound, entitlement_known=known,
            entitled=entitled, disconnected=disconnected)

    @app.get("/settings/cloud")
    async def settings_cloud_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "manage_integrations")):
            return r

        import ui.api_client as _api
        lang = get_lang(request)
        is_owner_admin = _is_owner_admin(request)
        relay_status, public_url, tier, disconnected, token_bound, entitlement_known, entitled = await _relay_state(token)
        # Credential presence alone is not proof that the relay accepted it.
        # Non-inactive transport states keep their dedicated status/recovery
        # surface; an inactive stored credential counts as account-bound only
        # after entitlement was authoritatively read.
        gw_ok = (not disconnected and (
            relay_status in ("active", "tos_required", "connecting", "error")
            or (token_bound and entitlement_known)))

        from celerp.gateway.state import get_commercial_mode
        commercial_mode = get_commercial_mode()
        can_claim = _can_claim_partner(request)
        catalog: dict = {}
        if commercial_mode == "celerp_direct":
            try:
                catalog = await _api.get_billing_catalog(token)
            except Exception:
                catalog = {}

        tab = request.query_params.get("tab", "status")
        notice = claim_notice_text(request.query_params.get("notice"), lang)
        notice_flash = [flash(notice, kind="warning")] if notice else []
        if not gw_ok:
            from celerp.config import ensure_instance_id
            iid = ensure_instance_id()
            if tab == "partner" and can_claim:
                content = await _partner_tab(token, token_bound, lang)
            else:
                tab = "status"
                content = Div(await _manage_subscription(token, token_bound),
                              _value_prop_page(iid, lang=lang, catalog=catalog))
            return await base_shell(
                _section_breadcrumb("settings_cloud.web_access", request, tab),
                page_header(t("settings_cloud.web_access", lang)),
                *notice_flash,
                *([_cloud_tabs(tab, can_claim=True, lang=lang, connected=False)] if can_claim else []),
                content,
                title=page_title("settings_cloud.web_access"),
                nav_active="web-access",
                lang=lang,
                request=request,
            )

        # Connected or connecting - show tabs
        has_team = _has_team_features(await _commercial_state(request))
        from celerp.gateway.state import get_local_infra_state
        grace_notice = _grace_notice(get_local_infra_state(), lang=lang)

        if tab == "partner" and can_claim:
            content = await _partner_tab(token, token_bound, lang)
        elif tab == "infrastructure" and has_team:
            content = _infrastructure_tab(grace_notice=grace_notice,
                                          owner=await _api.installation_owner(token))
        elif tab in ("website", "accounting"):
            from ui.routes.settings_connectors import connectors_tab_content
            company = getattr(request.state, "auth_company", None)
            company_id = company.get("id") if isinstance(company, dict) else None
            if not company_id:
                return RedirectResponse("/login", status_code=302)
            content = await connectors_tab_content(
                lang, token=token, category=tab, company_id=str(company_id)
            )
        else:
            backup_data: dict | None = None
            try:
                backup_data = await _api.get_backup_status(token)
            except Exception:
                pass
            # Backups are a paid-tier feature (like connectors); a free instance has
            # no public_url and no backup entitlement, so the summary card is omitted
            # entirely rather than showing scheduler/pending state for a plan that
            # never runs backups.
            parts = [await _manage_subscription(token, token_bound)]
            if grace_notice is not None:
                parts.append(grace_notice)
            parts.append(_cloud_relay_tab(
                relay_status=relay_status, public_url=public_url, tier=tier,
                token_bound=token_bound, entitlement_known=entitlement_known,
                entitled=entitled, disconnected=disconnected))
            backup_card = _backup_summary_card(gw_ok=gw_ok and bool(public_url), backup_data=backup_data)
            if backup_card is not None:
                parts.append(backup_card)
            # Only an authoritatively entitled paid account suppresses the plan
            # offers. Free, lapsed, and unknown accounts keep a visible purchase/
            # renewal path even when their last-known tier name is paid.
            if entitled is not True:
                from celerp.config import ensure_instance_id
                parts.append(_plans_ad(
                    ensure_instance_id(), lang=lang, catalog=catalog))
            if is_owner_admin and commercial_mode == "partner_managed":
                parts.append(_partner_managed_note(lang=lang))
            content = Div(*parts)
            tab = "status"

        return await base_shell(
            _section_breadcrumb("settings_cloud.web_access", request, tab),
            page_header(t("settings_cloud.web_access", lang)),
            *notice_flash,
            _cloud_tabs(tab, has_team_features=has_team, can_claim=can_claim, lang=lang),
            content,
            title=page_title("settings_cloud.web_access"),
            nav_active="web-access",
            lang=lang,
            request=request,
        )

    @app.post("/settings/partner-claim/resolve")
    async def partner_claim_resolve_ui(request: Request):
        """HTMX: proxy to the API to preview the partner behind a claim code.
        Owner/admin only; binds nothing."""
        lang = get_lang(request)
        if not _is_owner_admin(request):
            return _partner_claim_card(lang=lang)
        import ui.api_client as _api
        token = _token(request)
        form = await request.form()
        claim_token = (form.get("claim_token") or "").strip()
        try:
            data = await _api.resolve_partner_claim(token, claim_token)
        except Exception:
            return _partner_claim_card(lang=lang, error=t("settings_cloud.partner_claim_error", lang))
        if err := data.get("error"):
            return _partner_claim_card(lang=lang, error=err)
        return _partner_claim_preview(data, claim_token, lang=lang)

    @app.post("/settings/partner-claim/accept")
    async def partner_claim_accept_ui(request: Request):
        """HTMX: proxy to the API to accept a partner claim. Owner/admin only. On
        success the relay pushes the new commercial context, so the page reloads
        to reflect it."""
        if refused := await owner_refusal(request):
            return refused
        lang = get_lang(request)
        if not _is_owner_admin(request):
            return _partner_claim_card(lang=lang)
        import ui.api_client as _api
        token = _token(request)
        form = await request.form()
        claim_token = (form.get("claim_token") or "").strip()
        try:
            data = await _api.accept_partner_claim(token, claim_token)
        except Exception:
            return _partner_claim_card(lang=lang, error=t("settings_cloud.partner_claim_error", lang))
        if err := data.get("error"):
            return _partner_claim_card(lang=lang, error=err)
        return Response(status_code=204, headers={"HX-Redirect": "/settings/cloud"})

    @app.post("/settings/partner-claim/decline")
    async def partner_claim_decline_ui(request: Request):
        """HTMX: decline a partner claim. A pure client-side dismissal - no relay
        or API call - that restores the neutral claim card, binding nothing."""
        return _partner_claim_card(lang=get_lang(request))

    @app.post("/settings/cloud/test-db")
    async def cloud_test_db(request: Request):
        """HTMX: test database connectivity, falling back to the currently
        configured password when the field is left blank so testing does not
        force retyping a password that is already saved."""
        token = _token(request)
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div()
        # RBAC alone is not enough: probing an external target establishes/
        # re-probes external infra, which requires a live Team entitlement.
        # A lapsed-but-configured install is rejected with the same neutral
        # fragment as the permission gate.
        if not _active_team_entitlement(await _commercial_state(request)):
            return Div()
        if not token:
            return P(t("error.session_expired"), cls="infra-test-result infra-test-result--err")

        form = await request.form()
        host = form.get("db_host", "").strip()
        name = form.get("db_name", "").strip()
        user = form.get("db_user", "").strip()

        if not all([host, name, user]):
            return Span(t("settings.please_fill_in_host_database_name_and_username"),
                        cls="infra-test-result--err")

        port_raw = (form.get("db_port", "5432") or "5432").strip()
        try:
            port = int(port_raw)
        except ValueError:
            return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")
        if not 1 <= port <= 65535:
            return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")

        from celerp.config import settings
        # A blank password preserves the saved credential. In a packaged build
        # that saved credential is the packaged external_db_url's password, not
        # the local runtime one, so testing a preserved external target does not
        # silently probe with the local secret.
        packaged = _packaged_infra_or_none()
        if packaged is not None:
            fallback_url = packaged.get("external_db_url") or settings.database_url
        else:
            fallback_url = settings.database_url
        password = form.get("db_pass", "") or (_url_password(fallback_url) or "")

        import asyncio
        try:
            await asyncio.wait_for(
                _try_db_connect(host, port, name, user, password),
                timeout=3.0,
            )
            return Span(t("settings_cloud.connected_to", target=f"{name}@{host}:{port}"), cls="infra-test-result--ok")
        except asyncio.TimeoutError:
            return Span(t("settings.connection_timed_out_3s"), cls="infra-test-result--err")
        except Exception:
            # Never echo the raw driver error: it can restate the host,
            # database name, or user back at an unauthenticated caller.
            return Span(t("settings_cloud.db_connection_failed"), cls="infra-test-result--err")

    @app.post("/settings/cloud/test-storage")
    async def cloud_test_storage(request: Request):
        """HTMX: test S3-compatible storage connectivity, falling back to the
        currently configured secret key when the field is left blank so
        testing does not force retyping a secret that is already saved."""
        token = _token(request)
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div()
        # As with test-db, probing external storage requires a live Team
        # entitlement, not RBAC alone; a lapsed install gets the neutral gate.
        if not _active_team_entitlement(await _commercial_state(request)):
            return Div()
        if not token:
            return P(t("error.session_expired"), cls="infra-test-result infra-test-result--err")

        form = await request.form()
        backend = form.get("storage_backend", "local")
        if backend not in _VALID_STORAGE_BACKENDS:
            return Span(t("settings_cloud.invalid_storage_backend"), cls="infra-test-result--err")
        if backend == "local":
            return Span(t("settings._local_filesystem_no_connection_needed"), cls="infra-test-result--ok")

        endpoint = form.get("s3_endpoint", "").strip()
        bucket = form.get("s3_bucket", "").strip()
        access_key = form.get("s3_access_key", "").strip()
        from celerp.config import settings
        # A blank secret preserves the saved one: the packaged storage secret in
        # a packaged build, the runtime setting otherwise.
        packaged = _packaged_infra_or_none()
        if packaged is not None:
            fallback_secret = packaged.get("storage_s3_secret_key") or settings.storage_s3_secret_key
        else:
            fallback_secret = settings.storage_s3_secret_key
        secret_key = form.get("s3_secret_key", "") or fallback_secret

        if not all([endpoint, bucket, access_key, secret_key]):
            return Span(t("settings.please_fill_in_all_s3_fields"), cls="infra-test-result--err")
        if not _valid_s3_endpoint(endpoint):
            return Span(t("settings_cloud.invalid_s3_endpoint"), cls="infra-test-result--err")

        import asyncio
        try:
            msg = await asyncio.wait_for(
                _try_s3_connect(endpoint, bucket, access_key, secret_key),
                timeout=3.0,
            )
            return Span(msg, cls="infra-test-result--ok")
        except asyncio.TimeoutError:
            return Span(t("settings.connection_timed_out_3s"), cls="infra-test-result--err")
        except Exception as exc:
            # _try_s3_connect already maps every outcome to a safe translated
            # RuntimeError message; str(exc) here is never a raw driver error.
            return Span(icon("x"), " ", str(exc), cls="infra-test-result--err")

    @app.post("/settings/cloud/save-infra")
    async def cloud_save_infra(request: Request):
        """Save infrastructure config (DB + storage).

        In the packaged Team build (CELERP_DATA_DIR set) writes go to the
        Electron-owned celerp-config.json, the only store the packaged launcher
        reads, and apply is a full Electron relaunch (no config.toml, no pkill).
        In the self-hosted build writes go to config.toml and apply is a server
        reload via SIGHUP.
        """
        token = _token(request)
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div()
        # Saving external infra ESTABLISHES it, so it requires a live Team
        # entitlement, not RBAC alone. A lapsed-but-configured caller is
        # rejected before any config write or relaunch (restore-db, the undo
        # path, deliberately keeps the lenient gate below).
        if not _active_team_entitlement(await _commercial_state(request)):
            return Div()
        if not token:
            return P(t("error.session_expired"), cls="infra-test-result infra-test-result--err")

        form = await request.form()
        import os
        if os.environ.get("CELERP_DATA_DIR"):
            return _save_infra_packaged(form)
        return await _save_infra_selfhosted(form)

    @app.post("/settings/cloud/restore-db")
    async def cloud_restore_db(request: Request):
        """Restore the previous database URL (GDR undo support).

        Packaged build swaps external_db_url with its backup in celerp-config.json
        and relaunches Electron; self-hosted swaps config.toml and reloads.
        """
        token = _token(request)
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div()
        if not token:
            return P(t("error.session_expired"), cls="infra-test-result infra-test-result--err")

        import os
        if os.environ.get("CELERP_DATA_DIR"):
            return _restore_db_packaged()
        return await _restore_db_selfhosted()


def _read_packaged_config() -> dict:
    """Read the Electron-owned celerp-config.json, degrading to {} on any error.
    Reads are only for computing backups and prior state; merge_packaged_config
    owns every write so the 0600 mode is never widened.

    Thin wrapper over celerp.config_store.read_packaged_config, which owns the
    read, so this module has one source of truth for the packaged-config shape
    instead of a second copy of the same read-and-degrade logic."""
    from celerp.config_store import read_packaged_config
    return read_packaged_config()


def _packaged_apply_fragment(message: str) -> FT:
    """Success fragment for a packaged save/restore. Carries a neutral factual
    message (shown as-is to a remote admin on a plain browser) plus a
    bridge-guarded script that triggers a full Electron relaunch when the
    window.celerp bridge is present, mirroring the existing openExternal/
    installUpdate presence guards. No OS process control is attempted on either
    path (pkill is dropped for the packaged build)."""
    return Div(
        Span(message, cls="infra-test-result--ok"),
        Script("if(window.celerp&&window.celerp.restartApp){window.celerp.restartApp();}"),
    )


def _save_infra_packaged(form) -> FT:
    """Persist DB/storage config to celerp-config.json in one atomic merge.
    Any failed write reports the error and leaves prior config intact; the
    packaged apply is a full Electron relaunch, never pkill.

    A blank password field preserves the currently configured password
    (the field is never pre-filled with the real secret); the explicit
    db_clear_password checkbox is the only way to actually clear it, so a
    save can never silently wipe a working credential.
    """
    current = _read_packaged_config()
    patch: dict[str, object] = {}

    host = form.get("db_host", "").strip()
    name = form.get("db_name", "").strip()
    user = form.get("db_user", "").strip()
    if host and name and user:
        port_raw = (form.get("db_port", "5432") or "5432").strip()
        try:
            port = int(port_raw)
        except ValueError:
            return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")
        if not 1 <= port <= 65535:
            return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")

        prev_url = current.get("external_db_url", "") or ""
        submitted_password = form.get("db_pass", "")
        if form.get("db_clear_password") == "1":
            effective_password = None
        elif submitted_password:
            effective_password = submitted_password
        else:
            effective_password = _url_password(prev_url)

        new_url = _build_db_url(host=host, port=port, name=name, user=user,
                                 password=effective_password)
        if new_url != prev_url:
            if prev_url:
                patch["external_db_url_backup"] = prev_url
            patch["db_mode"] = "external"
            patch["external_db_url"] = new_url

    storage_backend = form.get("storage_backend", "")
    if storage_backend:
        if storage_backend not in _VALID_STORAGE_BACKENDS:
            return Span(t("settings_cloud.invalid_storage_backend"), cls="infra-test-result--err")
        if storage_backend == "s3":
            endpoint = form.get("s3_endpoint", "").strip()
            if not _valid_s3_endpoint(endpoint):
                return Span(t("settings_cloud.invalid_s3_endpoint"), cls="infra-test-result--err")
        patch["storage_mode"] = storage_backend
        patch["storage_s3_endpoint"] = form.get("s3_endpoint", "")
        patch["storage_s3_bucket"] = form.get("s3_bucket", "")
        patch["storage_s3_access_key"] = form.get("s3_access_key", "")
        if form.get("s3_secret_key"):
            patch["storage_s3_secret_key"] = form.get("s3_secret_key")

    if patch and not merge_packaged_config(patch):
        return Span(t("settings_cloud.save_failed"),
                    cls="infra-test-result--err")
    return _packaged_apply_fragment(t("settings_cloud.saved_restart_to_apply"))


async def _save_infra_selfhosted(form) -> FT:
    """Persist DB/storage config to config.toml and reload the server via
    SIGHUP (self-hosted POSIX build).

    A blank password field preserves the currently configured password; the
    explicit db_clear_password checkbox is the only way to actually clear
    it (see _save_infra_packaged).
    """
    try:
        from celerp.config import _update_config, settings

        # Validation comes first, on the submitted form alone, so a rejected
        # submission never takes the config lock.
        host = form.get("db_host", "").strip()
        name = form.get("db_name", "").strip()
        user = form.get("db_user", "").strip()
        port = 5432
        if host and name and user:
            port_raw = (form.get("db_port", "5432") or "5432").strip()
            try:
                port = int(port_raw)
            except ValueError:
                return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")
            if not 1 <= port <= 65535:
                return Span(t("settings_cloud.invalid_port"), cls="infra-test-result--err")
        storage_backend = form.get("storage_backend", "")
        if storage_backend:
            if storage_backend not in _VALID_STORAGE_BACKENDS:
                return Span(t("settings_cloud.invalid_storage_backend"), cls="infra-test-result--err")
            if storage_backend == "s3":
                endpoint = form.get("s3_endpoint", "").strip()
                if not _valid_s3_endpoint(endpoint):
                    return Span(t("settings_cloud.invalid_s3_endpoint"), cls="infra-test-result--err")

        def _apply(cfg: dict):
            """Mutate the locked config snapshot. Returns None for a missing
            file (nothing is written) or the three reload flags."""
            if not cfg:
                return None
            db_url_changed = False
            storage_changed = False
            optin_newly_set = False

            # DB settings: compose URL when host+name+user are all present
            if host and name and user:
                previous_url = cfg.get("database", {}).get("url", settings.database_url)
                submitted_password = form.get("db_pass", "")
                if form.get("db_clear_password") == "1":
                    effective_password = None
                elif submitted_password:
                    effective_password = submitted_password
                else:
                    effective_password = _url_password(previous_url)

                new_url = _build_db_url(host=host, port=port, name=name, user=user,
                                         password=effective_password)
                if new_url != previous_url:
                    # Backup previous URL for undo support
                    cfg.setdefault("database_backup", {})["previous_url"] = previous_url
                    cfg.setdefault("database", {})["url"] = new_url
                    db_url_changed = True

                # Configuring a Team external DB opts this install into external-DB
                # infrastructure durably. This opt-in, not the runtime database_url,
                # is the self-hosted Team-infra visibility source, so cross-build
                # recovery survives an entitlement lapse (get_local_infra_state reads
                # settings.external_db, populated from this key by load_cloud_config).
                optin_newly_set = not bool(cfg.get("cloud", {}).get("external_db"))
                cfg.setdefault("cloud", {})["external_db"] = True

            # Storage settings
            if storage_backend:
                prev_storage = cfg.get("storage", {})
                new_s3_endpoint = form.get("s3_endpoint", "")
                new_s3_bucket = form.get("s3_bucket", "")
                new_s3_access_key = form.get("s3_access_key", "")
                new_s3_secret = form.get("s3_secret_key")
                # An effective storage change is any differing field, or a newly
                # supplied secret (the secret is never sourced back into the form, so
                # a submitted value is always a change).
                storage_changed = (
                    prev_storage.get("backend", "") != storage_backend
                    or prev_storage.get("s3_endpoint", "") != new_s3_endpoint
                    or prev_storage.get("s3_bucket", "") != new_s3_bucket
                    or prev_storage.get("s3_access_key", "") != new_s3_access_key
                    or bool(new_s3_secret)
                )
                cfg.setdefault("storage_backup", {}).update({
                    "backend": prev_storage.get("backend", ""),
                    "s3_endpoint": prev_storage.get("s3_endpoint", ""),
                    "s3_bucket": prev_storage.get("s3_bucket", ""),
                    "s3_access_key": prev_storage.get("s3_access_key", ""),
                    "s3_secret_key": prev_storage.get("s3_secret_key", ""),
                })
                cfg.setdefault("storage", {})["backend"] = storage_backend
                cfg["storage"]["s3_endpoint"] = new_s3_endpoint
                cfg["storage"]["s3_bucket"] = new_s3_bucket
                cfg["storage"]["s3_access_key"] = new_s3_access_key
                if new_s3_secret:
                    cfg["storage"]["s3_secret_key"] = new_s3_secret
            return db_url_changed, storage_changed, optin_newly_set

        import asyncio
        flags = await asyncio.to_thread(_update_config, _apply)
        if flags is None:
            return Span(t("settings.no_config_file_found"), cls="infra-test-result--err")

        # One reload for any effective infrastructure change: a new DB URL, a
        # storage change, or a newly set external-DB opt-in. Exactly one SIGHUP
        # regardless of how many of these changed together.
        if any(flags):
            import subprocess
            subprocess.Popen(["pkill", "-HUP", "-f", "uvicorn"])

        return Span(t("settings._saved"), cls="infra-test-result--ok")
    except Exception:
        logger.exception("saving infrastructure settings failed")
        return Span(t("settings_cloud.save_failed"), cls="infra-test-result--err")


def _restore_db_packaged() -> FT:
    """Swap external_db_url with its backup in celerp-config.json in one
    atomic merge, so a crash between the two writes can never leave the file
    with the backup slot and the live URL both pointing at the new value.
    Apply is a full Electron relaunch, never pkill."""
    current = _read_packaged_config()
    prev_url = current.get("external_db_url_backup", "") or ""
    if not prev_url:
        return Span(t("settings.no_previous_database_url_to_restore"), cls="infra-test-result--err")

    current_url = current.get("external_db_url", "") or ""
    patch = {"external_db_url_backup": current_url, "external_db_url": prev_url}
    if not merge_packaged_config(patch):
        return Span(t("settings_cloud.restore_failed"),
                    cls="infra-test-result--err")
    return _packaged_apply_fragment(t("settings_cloud.restored_restart_to_apply"))


async def _restore_db_selfhosted() -> FT:
    """Swap config.toml's database URL with its backup and reload via SIGHUP."""
    try:
        from celerp.config import _update_config

        def _swap(cfg: dict) -> str | None:
            """Swap the live URL with its backup under the config lock. Returns
            the error message key when nothing can be restored (and nothing is
            written), else None."""
            if not cfg:
                return "settings.no_config_file_found"
            prev_url = cfg.get("database_backup", {}).get("previous_url", "")
            if not prev_url:
                return "settings.no_previous_database_url_to_restore"
            current_url = cfg.get("database", {}).get("url", "")
            cfg.setdefault("database_backup", {})["previous_url"] = current_url
            cfg.setdefault("database", {})["url"] = prev_url
            return None

        import asyncio
        failure = await asyncio.to_thread(_update_config, _swap)
        if failure:
            return Span(t(failure), cls="infra-test-result--err")

        import subprocess
        subprocess.Popen(["pkill", "-HUP", "-f", "uvicorn"])

        return Span(t("settings._restored_previous_db_url_restarting"), cls="infra-test-result--ok")
    except Exception:
        logger.exception("restoring the previous database URL failed")
        return Span(t("settings_cloud.restore_failed"), cls="infra-test-result--err")


async def _try_db_connect(host: str, port: int, name: str, user: str, password: str) -> None:
    """Attempt an asyncpg connection to verify credentials."""
    import asyncpg  # type: ignore[import]
    conn = await asyncpg.connect(
        host=host, port=port, database=name, user=user, password=password
    )
    await conn.close()


async def _try_s3_connect(endpoint: str, bucket: str, access_key: str, secret_key: str) -> str:
    """Test S3-compatible storage connectivity with a real SigV4 head_bucket via
    the shared client helper, mapping outcomes to honest translated messages.

    Never leaks credentials or a raw botocore repr: every unmapped error degrades
    to a generic translated "connection failed", so the endpoint/access-key text
    the caller passed can never surface in the result span.
    """
    from celerp.services import attachments

    # botocore's exception classes drive the classification. In a build without
    # botocore they are unreachable, so fall back to a sentinel that never
    # matches - the connect attempt itself raises ImportError first and degrades.
    try:
        from botocore.exceptions import (
            ClientError,
            EndpointConnectionError,
            ConnectTimeoutError,
            ReadTimeoutError,
        )
    except ImportError:
        class _NoMatch(Exception):
            pass
        ClientError = EndpointConnectionError = ConnectTimeoutError = ReadTimeoutError = _NoMatch

    try:
        async with attachments.s3_client(endpoint, access_key, secret_key) as client:
            await client.head_bucket(Bucket=bucket)
    except ImportError:
        raise RuntimeError(t("settings_cloud.s3_support_unavailable"))
    except ClientError as exc:
        response = getattr(exc, "response", None)
        code = ""
        status = None
        if isinstance(response, dict):
            code = (response.get("Error") or {}).get("Code", "") or ""
            status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if code in ("AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
            raise RuntimeError(t("settings_cloud.invalid_credentials_403"))
        if code in ("NoSuchBucket", "404") or status == 404:
            raise RuntimeError(t("settings_cloud.bucket_not_found_404"))
        raise RuntimeError(t("settings_cloud.s3_connection_failed"))
    except (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError):
        raise RuntimeError(t("settings_cloud.cannot_reach_endpoint"))
    except RuntimeError:
        raise
    except Exception:
        # Never echo the raw error: it can carry the endpoint or access key.
        raise RuntimeError(t("settings_cloud.s3_connection_failed"))

    return t("settings_cloud.connected_to_bucket", bucket=bucket)
