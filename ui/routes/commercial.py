# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Commercial checkout route.

Hosts /commercial/checkout, the click-time handoff for every in-app subscribe or
top-up CTA. It resolves the destination through the central commercial policy
(``build_commercial_handoff``). For a direct celerp.com checkout it asks the API,
the process that holds the Connect credential, for a single-use handoff token and
302-bounces the browser to the checkout URL with that token appended. An
installation with no Celerp account opens the public checkout instead. Asking at
click (not at banner render) starts the 15-minute token clock at click and avoids a
relay round-trip on every render.

Only the short-lived single-use handoff token ever rides the URL.
"""
from __future__ import annotations

from urllib.parse import urlparse

from fasthtml.common import A, Div, H1, P
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.shell import auth_shell, page_title, refusal_line
from ui.config import get_token as _token
from ui.i18n import t
from ui.components.encode import html_response, safe_url

# The direct-checkout paths on the trusted Celerp handoff host that take a
# handoff token. A destination outside these (the Enterprise route, a partner
# support URL that happens to contain "/subscribe" in its own path) is not a
# self-serve Celerp checkout, so no token is minted for it.
_DIRECT_CHECKOUT_PATHS = ("/subscribe", "/subscribe/topup")


def _is_direct_checkout(destination: str) -> bool:
    """True only for a destination on the trusted Celerp handoff host at one of
    the allowed direct-checkout paths.

    Parses the URL rather than substring-matching it: a partner support URL such
    as ``https://partner.example/subscribe/help`` contains "/subscribe" but is not
    on the Celerp host, so it must never be classified as a direct checkout.
    ``HANDOFF_BASE`` (``celerp.gateway.state``) is the single source of truth for
    the trusted host, reused here rather than duplicated.
    """
    from celerp.gateway.state import HANDOFF_BASE

    trusted_host = urlparse(HANDOFF_BASE).hostname
    try:
        parsed = urlparse(destination)
    except ValueError:
        return False
    return parsed.hostname == trusted_host and parsed.path in _DIRECT_CHECKOUT_PATHS


def _checkout_page(title_key: str, *content, back: str):
    """A page in place of the checkout: *content*, then the way back. Renders through the
    standard app shell (auth_shell) and the same auth-card pattern as
    ui/routes/auth.py::_api_error_page."""
    return html_response(auth_shell(
        Div(
            Div(
                H1(t(title_key), cls="auth-title"),
                *content,
                P(A(t("stars.back_to_celerp"), href=safe_url(back), cls="auth-link"), cls="auth-alt-action"),
                cls="auth-header",
            ),
            cls="auth-card",
        ),
        title=page_title(title_key),
    ))


def _public_checkout(public_url: str, hint: str) -> tuple:
    return (P(hint, cls="auth-subtitle"),
            A(t("commercial.checkout_public"), href=safe_url(public_url), cls="btn btn--secondary mt-md"))


def _checkout_failed_page(error: APIError, retry_url: str, public_url: str | None):
    """Shown when no handoff token could be had: why, the same checkout again, the public
    checkout when there is one for this purchase, and the way back to Remote Access."""
    hint = t("commercial.checkout_public_hint", link_subscription=t("btn.link_subscription"))
    return _checkout_page(
        "commercial.checkout_unavailable_title",
        P(refusal_line(error), cls="auth-subtitle"),
        A(t("btn.try_again"), href=safe_url(retry_url), cls="btn btn--primary mt-md"),
        *(_public_checkout(public_url, hint) if public_url else ()),
        back="/settings/cloud")


def _ask_owner_page(public_url: str | None):
    """Shown to anyone but the installation owner: who links the plan, said before they pay,
    then the public checkout when there is one for this purchase. The way back is the start
    page, because not everyone here may open Remote Access."""
    return _checkout_page(
        "commercial.ask_owner_title",
        *(_public_checkout(public_url, t("commercial.owner_links_plan")) if public_url
          else (P(t("commercial.owner_buys_credits"), cls="auth-subtitle"),)),
        back="/")


def _append_token(url: str, token: str) -> str:
    """Append the handoff token as a query param, keeping every existing param."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}handoff_token={token}"


def setup_routes(app):

    @app.get("/commercial/checkout")
    async def commercial_checkout(request: Request):
        """Click-time commercial handoff. Resolves the destination through the
        commercial policy, then opens a direct celerp.com checkout for this
        installation's account, the public checkout when it has none yet, or a
        partner or Enterprise destination token-free. Anyone but the installation
        owner reads who links the plan first. No app session bounces to login
        (mirrors ``/stars/claim``)."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        from celerp.config import ensure_instance_id
        from celerp.gateway.state import build_commercial_handoff, build_public_acquisition_url

        intent = "topup" if request.query_params.get("intent") == "topup" else "subscribe"
        sku = request.query_params.get("sku", "")

        # A partner support URL or the Enterprise route is not a self-serve
        # checkout, so no token is asked for: bounce straight through.
        destination = build_commercial_handoff(ensure_instance_id(), intent, sku)
        if not _is_direct_checkout(destination):
            return RedirectResponse(destination, status_code=302)

        public_url = build_public_acquisition_url(sku or "cloud")
        # Credits belong to a plan this account already has, so a top-up that cannot go on
        # never points at the public page, which would sell a second one.
        offered_url = public_url if intent == "subscribe" else None
        # Only a confirmed "no": when the check fails, asking for the token fails as well and
        # that page says why.
        if await api.installation_owner(token) is False:
            return _ask_owner_page(offered_url)
        try:
            handoff = await api.get_checkout_handoff(token, intent)
        except APIError as e:
            return _checkout_failed_page(e, f"{request.url.path}?{request.url.query}", offered_url)
        if not handoff["handoff_token"]:
            return RedirectResponse(public_url, status_code=302)
        # The token is bound to the account's own id, which this process may hold an older copy of.
        destination = build_commercial_handoff(handoff["instance_id"], intent, sku)
        if _is_direct_checkout(destination):
            destination = _append_token(destination, handoff["handoff_token"])
        return RedirectResponse(destination, status_code=302)
