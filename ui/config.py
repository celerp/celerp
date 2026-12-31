# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import os

from starlette.requests import Request

from celerp.config import settings as _settings

API_BASE = os.getenv("API_URL", os.getenv("CELERP_API_URL", "http://localhost:8000"))
RELAY_URL = os.getenv("CELERP_RELAY_URL", "https://relay.celerp.com")
PRIVACY_POLICY_URL = "https://relay.celerp.com/privacy"
# Payment terms are edited on the Contacts settings page.
PAYMENT_TERMS_URL = "/settings/contacts?tab=payment-terms"
COOKIE_NAME = "celerp_token"
REFRESH_COOKIE_NAME = "celerp_refresh"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}

# The one source for each session cookie's lifetime, derived from the token TTLs
# the API signs with so a cookie never outlives, or expires before, its token.
# Every writer (set_session_cookies and the refresh middleware's raw Set-Cookie
# builder) reads these instead of hardcoding its own seconds.
ACCESS_COOKIE_MAX_AGE = int(_settings.access_token_expire_minutes) * 60
REFRESH_COOKIE_MAX_AGE = int(_settings.refresh_token_expire_days) * 86400


def get_token(request) -> str | None:
    """Extract the auth token from a request's cookies. DRY helper used by all UI routes."""
    return request.cookies.get(COOKIE_NAME)


def cookie_domain(request) -> str | None:
    """Return the cookie domain to use for set_cookie calls.

    Returns None for local development hosts (no domain restriction needed).
    Returns the hostname for external/cloud URLs so cookies are correctly
    scoped when the app is accessed via a Cloudflare tunnel subdomain.
    """
    host = request.url.hostname or ""
    if host in _LOCAL_HOSTS:
        return None
    return host


def session_cookie_secure(request: Request) -> bool:
    """Decide whether session cookies get the ``Secure`` attribute for this request.

    Secure follows the actual request transport, not Connect linkage: an explicit
    ``COOKIE_SECURE`` override always wins, then native HTTPS, then a forwarded
    ``https`` proto from the relay/proxy. Direct HTTP/LAN access stays usable. A
    direct client can only spoof the forwarded header to make its own cookie
    stricter; it cannot strip Secure from an HTTPS cookie or gain authorization.
    """
    if _settings.cookie_secure:
        return True

    if request.url.scheme.lower() == "https":
        return True

    forwarded = request.headers.get("x-forwarded-proto", "")
    return any(part.strip().lower() == "https" for part in forwarded.split(","))


def set_session_cookies(resp, access_token: str, refresh_token: str, request: Request) -> None:
    """Write the auth + refresh cookies onto a response. The one authoritative
    session-cookie writer, reused by login, company switch, and the modules
    restart flow. ``request`` is required so every write carries the transport
    context that decides the Secure attribute."""
    domain = cookie_domain(request)
    secure = session_cookie_secure(request)
    resp.set_cookie(COOKIE_NAME, access_token, httponly=True, samesite="lax", max_age=ACCESS_COOKIE_MAX_AGE, secure=secure, domain=domain)
    resp.set_cookie(REFRESH_COOKIE_NAME, refresh_token, httponly=True, samesite="lax", max_age=REFRESH_COOKIE_MAX_AGE, secure=secure, domain=domain)


def clear_session_cookies(resp, request=None) -> None:
    """Delete the auth + refresh cookies from a response.

    The one authoritative session-cookie clearer, mirroring set_session_cookies.
    When *request* is given the cookies are deleted with the same domain they
    were set with, so the browser actually drops them behind a tunnel subdomain.
    """
    domain = cookie_domain(request) if request is not None else None
    resp.delete_cookie(COOKIE_NAME, path="/", domain=domain)
    resp.delete_cookie(REFRESH_COOKIE_NAME, path="/", domain=domain)


def get_claims(request) -> dict:
    """Decode the JWT cookie payload without signature verification.

    The API is the enforcement point for every claim; the UI reads them only to
    shape what it renders and which company's files it will fetch. Returns an
    empty dict when there is no cookie or the payload will not decode, so every
    caller's own fallback is the least-privilege one.
    """
    import base64
    import json as _json

    token = get_token(request)
    if not token:
        return {}
    try:
        payload_b64 = token.split(".")[1]
        payload_bytes = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
        claims = _json.loads(payload_bytes)
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def token_needs_refresh(access_token: str) -> bool:
    """Return True if the access token has consumed more than half its lifetime.

    Decodes the JWT payload without signature verification (the API already
    verified it). If decoding fails for any reason, returns False (safe default:
    let the route handler deal with it).
    """
    import base64
    import json as _json
    import time

    try:
        # JWT: header.payload.signature, where the payload is base64url-encoded
        payload_b64 = access_token.split(".")[1]
        # Pad to a multiple of 4
        padding = 4 - len(payload_b64) % 4
        payload_bytes = base64.urlsafe_b64decode(payload_b64 + "=" * (padding % 4))
        claims = _json.loads(payload_bytes)
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)):
            return False
        now = time.time()
        # iat is not always present; estimate iss time from settings TTL
        from celerp.config import settings as _settings
        total_ttl = int(_settings.access_token_expire_minutes) * 60
        issued_at = exp - total_ttl
        elapsed = now - issued_at
        return elapsed > total_ttl / 2
    except Exception:
        return False


def is_stale_cookie(request) -> bool:
    """Return True when the access cookie is a pre-v2 or wrong-type token that the
    API will reject outright.

    Non-authoritative cutover/cleanup logic only: it inspects the unverified
    payload to decide whether ``auth_ver == AUTH_TOKEN_VERSION`` and
    ``type == "access"``. It is NEVER proof that a token is valid - the API is
    the only authority for that. A missing cookie is not stale (there is nothing
    to clear); a present cookie that fails the version/type shape is stale so the
    UI can clear it and force one clean login instead of retrying a dead token.
    """
    from celerp.services.auth import AUTH_TOKEN_VERSION

    if not get_token(request):
        return False
    claims = get_claims(request)
    return claims.get("auth_ver") != AUTH_TOKEN_VERSION or claims.get("type") != "access"


def get_role(request) -> str:
    """Return the role claim (e.g. 'viewer', 'operator', 'manager', 'admin', 'owner').

    Falls back to 'viewer' (least privilege) when the claim is absent or unreadable.
    """
    from celerp.services.auth import normalize_role

    raw_role = get_claims(request).get("role", "viewer")
    return normalize_role(raw_role)


def get_user_email(request) -> str | None:
    """Return the email claim, or None when it is absent or unreadable."""
    return get_claims(request).get("email") or None


def get_company_id(request) -> str | None:
    """Return the company_id claim, or None when it is absent or unreadable."""
    company_id = get_claims(request).get("company_id")
    return str(company_id) if company_id else None


async def get_relay_info(request) -> dict:
    """Return relay status info for the topbar indicator.

    Returns a dict with keys:
      connected (bool), public_url (str | None)

    Best-effort: any failure returns connected=False.
    """
    token = get_token(request)
    if not token:
        return {"connected": False, "public_url": None}
    try:
        from ui.api_client import get_relay_status
        data = await get_relay_status(token)
        connected = data.get("connected", False)
        public_url = data.get("public_url") or None
        return {"connected": bool(connected), "public_url": public_url}
    except Exception:
        return {"connected": False, "public_url": None}
