# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from celerp import __version__
from celerp.accounting_roles import refusal_detail
from celerp.connectors.ownership import PRODUCT_CHANNEL_MODULES
from celerp.db import get_session
from celerp.modules.boundary import needs_modules_for
from celerp.modules.outcome import BOOT_TOKEN
from celerp.services.auth import (
    ROLE_LEVELS,
    get_current_company_id,
    get_current_role,
    get_current_user,
    is_install_owner,
    require_install_owner,
)
from celerp.services.permissions import require_permission
from celerp.services.system_health import get_system_health
from ui.i18n import t
from celerp.agent_markers import agent_excluded

logger = logging.getLogger(__name__)

router = APIRouter()

# Every /settings/* route requires an authenticated user.
settings_router = APIRouter(prefix="/settings", dependencies=[Depends(get_current_user)])


@router.get("/health", openapi_extra=agent_excluded("internal"))
async def health() -> dict:
    # C2: the version must read the same everywhere - desktop, cloud relay, and pip.
    # The desktop app (Electron) is the authoritative source of the user-facing version,
    # so it passes its app version to the spawned API via CELERP_APP_VERSION; /health
    # reports that when present, else the Python package version (pip installs / dev).
    # This is the version the relay/PC-browser path reads (it has no window.celerp), so it
    # no longer disagrees with the desktop.
    return {
        "status": "ok",
        "version": os.environ.get("CELERP_APP_VERSION") or __version__,
        "install_channel": os.environ.get("CELERP_INSTALL_CHANNEL", "pypi"),
        # Lets the UI process match the API's module record to this process.
        "boot": BOOT_TOKEN,
    }


@router.get("/health/ready", openapi_extra=agent_excluded("internal"))
async def readiness(session: AsyncSession = Depends(get_session)) -> dict:
    try:
        await session.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok"}
    except Exception:
        logger.exception("readiness probe: database not reachable")
        raise HTTPException(503, detail=t("error.err_service_not_ready"))


# ── Internal load-balancer probes (bypasses DrainMiddleware) ─────────────────

@router.get("/__celerp/health", include_in_schema=False, openapi_extra=agent_excluded("internal"))
async def lb_health() -> dict:
    """Always 200 - used by load balancer liveness probes. No DB check."""
    return {"status": "ok"}


@router.get("/__celerp/ready", include_in_schema=False, openapi_extra=agent_excluded("internal"))
async def lb_ready(session: AsyncSession = Depends(get_session)) -> dict:
    """503 if DB is unreachable - used by load balancer readiness probes."""
    try:
        await session.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok"}
    except Exception:
        logger.exception("lb readiness probe: database not reachable")
        raise HTTPException(503, detail=t("error.err_service_not_ready"))


@router.get("/__celerp/drain", include_in_schema=False, openapi_extra=agent_excluded("internal"))
async def drain_status(session: AsyncSession = Depends(get_session)) -> dict:
    """Return current drain state. Used by drain polling in SSE generator."""
    from celerp.services.runtime_state import get_runtime_state
    state = await get_runtime_state(session)
    return {"draining": state.get("draining", False)}


@router.get("/health/system", dependencies=[Depends(get_current_user)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Check the health of this installation, such as its database, disk space and background services.")
async def system_health() -> dict:
    # Host RAM/CPU/disk figures - authenticated only, never anonymous.
    import asyncio
    return await asyncio.to_thread(get_system_health)


@settings_router.get("/cloud-status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show whether this installation is connected to Celerp Connect and which paid plans it holds.")
async def cloud_status() -> dict:
    """Return transport and entitlement independently.

    A missing WS session never means a missing subscription. Durable bearer
    auth reads entitlement when possible; paid instances self-heal only when
    the owner has not explicitly disconnected Cloud.
    """
    from celerp.config import settings
    from celerp.gateway.client import get_client
    from celerp.gateway.state import (
        get_instance_id, get_subscription_state, relay_session_headers)
    from celerp.services.cloud_entitlement import subscription_status, sync_existing_entitlement

    gw = get_client()
    relay_status = (
        "active_elsewhere"
        if gw is not None and getattr(gw, "ownership_conflict", False) is True
        else (gw.relay_status if gw else "inactive")
    )
    connected = relay_status in ("active", "tos_required")
    ws_tier, ws_status = get_subscription_state()

    if settings.cloud_disconnected:
        return {
            "connected": False, "relay_status": relay_status,
            "tier": ws_tier or None, "subscription_status": ws_status or None,
            "entitlement_known": False, "entitled": None,
            "last_backup": None, "email_quota": 0, "email_used": 0,
            "email_resets_on": None, "public_url": "",
            "gateway_token_set": bool(await __import__("celerp.services.cloud_entitlement", fromlist=["stored_api_key"]).stored_api_key()),
            "cloud_disconnected": True,
        }

    authoritative = await subscription_status()
    authoritative_tier = (authoritative or {}).get("tier")
    tier = authoritative_tier or ws_tier or None
    sub_status = (authoritative or {}).get("status") or ws_status or None
    known = authoritative is not None
    entitled = (
        bool(authoritative.get("connect_entitled"))
        if authoritative is not None else None
    )

    runtime_iid = get_instance_id()
    runtime_headers = relay_session_headers()
    runtime_session_token = runtime_headers.get("X-Session-Token", "")
    identity_mismatch = bool(
        connected
        and runtime_iid
        and runtime_iid != (settings.gateway_instance_id or "")
    )
    paid_state_mismatch = bool(
        entitled
        and (
            not settings.celerp_public_url
            or (connected and not runtime_session_token)
        )
    )
    free_state_mismatch = bool(
        known
        and authoritative_tier == "free"
        and (
            settings.celerp_public_url
            or (connected and bool(runtime_session_token))
        )
    )
    runtime_free_with_stale_url = bool(
        connected
        and ws_tier == "free"
        and not runtime_session_token
        and settings.celerp_public_url
    )
    tier_mismatch = bool(
        connected
        and known
        and authoritative_tier
        and ws_tier
        and authoritative_tier != ws_tier
    )

    reconciled = False
    if entitled and not connected and gw is None:
        await sync_existing_entitlement(require_persisted_key=True)
        reconciled = True
    elif (identity_mismatch or paid_state_mismatch
          or free_state_mismatch or runtime_free_with_stale_url
          or tier_mismatch):
        # Automatic repair must never persist an environment-only override.
        await sync_existing_entitlement(require_persisted_key=True)
        reconciled = True

    if reconciled:
        gw = get_client()
        relay_status = (
            "active_elsewhere"
            if gw is not None and getattr(gw, "ownership_conflict", False) is True
            else (gw.relay_status if gw else "inactive")
        )
        connected = relay_status in ("active", "tos_required")

    last_backup = None
    email_quota = 0
    email_used = 0
    email_resets_on = None
    try:
        from celerp.services.cloud_entitlement import authenticated_request
        r = await authenticated_request("GET", "/billing/status", total_s=3.0)
        if r is not None and r.status_code == 200:
            live = r.json()
            tier = live.get("tier") or tier
            sub_status = live.get("status") or sub_status
            last_backup = live.get("last_backup")
            email_quota = int(live.get("email_quota", 0))
            email_used = int(live.get("email_used", 0))
            email_resets_on = live.get("email_resets_on")
    except Exception:
        pass

    return {
        "connected": connected, "relay_status": relay_status,
        "tier": tier, "subscription_status": sub_status,
        "entitlement_known": known, "entitled": entitled,
        "last_backup": last_backup, "email_quota": email_quota,
        "email_used": email_used, "email_resets_on": email_resets_on,
        "public_url": settings.celerp_public_url,
        "gateway_token_set": bool(await __import__("celerp.services.cloud_entitlement", fromlist=["stored_api_key"]).stored_api_key()),
        "cloud_disconnected": False,
    }

@settings_router.get("/billing-catalog", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the Celerp Connect plans and add-ons on offer, with their prices.")
async def billing_catalog_api() -> dict:
    """Non-secret display catalog. Failure omits prices rather than fabricating them."""
    from celerp.gateway.state import relay_http_url, with_relay_client
    async def _fetch(client):
        return await client.get(f"{relay_http_url()}/billing/catalog")
    try:
        response = await with_relay_client(5.0, _fetch)
        if response.status_code != 200:
            return {"plans": {}}
        data = response.json()
        return data if isinstance(data, dict) else {"plans": {}}
    except Exception:
        return {"plans": {}}


@settings_router.post("/cloud/billing-portal", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/cloud"}, summary="Open a billing portal link where the owner can manage the Celerp Connect subscription and payment card.")
async def cloud_billing_portal() -> dict:
    """Create a Stripe Billing Portal session via the relay so the merchant can
    manage their subscription (cancel, change card, download invoices)."""
    from celerp.services.payments import billing_portal_url
    url = await billing_portal_url()
    if not url:
        raise HTTPException(
            status_code=502,
            detail=t("error.billing_portal_failed"))
    return {"portal_url": url}


@settings_router.post("/cloud/checkout-handoff", dependencies=[Depends(require_install_owner)], openapi_extra=agent_excluded("secret"))
async def cloud_checkout_handoff(purpose: Literal["subscribe", "topup"] = Body(embed=True)) -> dict:
    """A single-use token that opens the website checkout for this installation's account,
    with the id it is bound to. The token is null when there is no account here to buy for."""
    import httpx
    from celerp.config import ensure_instance_id
    from celerp.services.cloud_entitlement import authenticated_request
    try:
        response = await authenticated_request(
            "POST", "/billing/checkout-handoff", json={"purpose": purpose}, total_s=8.0)
        if response is None:
            return {"instance_id": None, "handoff_token": None}
        token = response.json().get("handoff_token") if response.status_code == 200 else None
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable")) from exc
    except (RuntimeError, ValueError) as exc:
        logger.warning("checkout handoff failed: %s", exc)
        token = None
    if not token:
        raise HTTPException(status_code=502, detail=t("commercial.checkout_unavailable_body"))
    return {"instance_id": ensure_instance_id(), "handoff_token": token}


@settings_router.get("/backup-active", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show whether a cloud backup is running right now.")
async def backup_active() -> dict:
    """Whether a backup is running. Writes pause for every login while one does, so any
    signed-in login can read this, and nothing else about the backups."""
    from celerp.services import backup_state
    return {"active": backup_state.is_active()}


@settings_router.get("/backup-status", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True}, summary="Show the cloud backup schedule, the result of the last backups and when the next one runs.")
async def backup_status() -> dict:
    """Return backup scheduler state: last results and next scheduled run times."""
    from celerp.config import settings
    from celerp.services import backup_scheduler
    from celerp.services.backup_state import is_active
    from celerp.gateway.state import get_subscription_state
    tier, subscription_status = get_subscription_state()
    db = backup_scheduler.last_db_result()
    next_db = backup_scheduler.next_db_run_utc()
    running = backup_scheduler.db_backup_running()
    return {
        "running": running,
        "active": is_active(),
        "gateway_token_set": bool(settings.gateway_token),
        "public_url": settings.celerp_public_url,
        "subscription_tier": tier,
        "subscription_status": subscription_status,
        "enc_ok": bool(settings.backup_encryption_key),
        "db": {"ok": db.ok, "error": db.error, "size_bytes": db.size_bytes, "warnings": db.warnings,
               "last_run": db.last_run.isoformat() if db.last_run else None},
        "next_db_utc": next_db.isoformat() if next_db else None,
    }


@settings_router.post("/cloud-disconnect", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/cloud"}, summary="Disconnect this installation from Celerp Connect, stopping cloud backups, the relay and connected apps.")
async def cloud_disconnect() -> dict:
    """Persist sticky disconnect first, then stop all live cloud activity."""
    from celerp.config import settings as _s, set_cloud_disconnected
    from celerp.gateway.state import set_session_token as _set_session_token
    from celerp.services import backup_scheduler

    try:
        await asyncio.to_thread(set_cloud_disconnected, True)
    except Exception as exc:
        return {
            "error": f"Could not save the disconnect state: {type(exc).__name__}",
            "disconnected": False,
        }

    backup_scheduler.stop()
    _set_session_token("")
    _s.gateway_token = ""
    _s.celerp_public_url = ""
    from celerp.services.cloud_entitlement import reconfigure_gateway_runtime
    await reconfigure_gateway_runtime(restart=False)
    return {"disconnected": True}

async def _apply_gateway_token_api(
    token: str, iid: str, public_url: str | None = None,
    tos_version: str | None = None, *, authoritative_public_url: bool = True,
    backup_encryption_key: str | None = None,
    tier: str | None = None, status: str | None = None,
    expected_api_key: str | None = None,
    expected_verifier: str | None = None,
    keep_disconnected: bool = False,
    restart_transport: bool = False,
    acknowledged_copy_id: str | None = None,
) -> bool:
    from celerp.services.cloud_entitlement import apply_activation_state
    return await apply_activation_state(
        token, iid, public_url=public_url, tos_version=tos_version,
        authoritative_public_url=authoritative_public_url,
        backup_encryption_key=backup_encryption_key,
        tier=tier, status=status,
        expected_api_key=expected_api_key,
        expected_verifier=expected_verifier,
        keep_disconnected=keep_disconnected,
        restart_transport=restart_transport,
        acknowledged_copy_id=acknowledged_copy_id,
    )

@settings_router.post("/cloud-activate", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/cloud"}, summary="Connect this installation to Celerp Connect with the signed-in account.")
async def cloud_activate_api(payload: dict | None = None) -> dict:
    """Synchronise Connect using explicit authority and activation intent."""
    import httpx
    from celerp.config import (
        ensure_instance_id, set_cloud_disconnected, settings as _s)
    from celerp.gateway.state import (
        RelayCredentialError, activate_payload, fetch_relay_auth,
        relay_http_url as _rhu, with_relay_client)
    from celerp.services.cloud_entitlement import (
        persisted_api_key, stored_api_key)

    request = payload or {}
    intent = str(request.get("intent") or (
        "connect" if request.get("explicit") else "background"))
    if intent not in {"background", "connect", "account", "takeover"}:
        intent = "background"

    was_disconnected = bool(_s.cloud_disconnected)
    if intent == "takeover":
        from celerp.config import refresh_activation_verifier
        try:
            await asyncio.to_thread(refresh_activation_verifier)
        except Exception as exc:
            return {"error": f"Could not prepare account verification: {type(exc).__name__}"}
        return {
            "verification_required": True,
            "instance_id": await asyncio.to_thread(ensure_instance_id),
        }
    if intent == "connect":
        try:
            await asyncio.to_thread(set_cloud_disconnected, False)
        except Exception as exc:
            return {"error": f"Could not save reconnect state: {type(exc).__name__}"}
    elif intent == "background" and was_disconnected:
        return {
            "error": "Cloud is explicitly disconnected.",
            "disconnected": True,
            "instance_id": await asyncio.to_thread(ensure_instance_id),
        }

    local_iid = await asyncio.to_thread(ensure_instance_id)
    relay_base = _rhu()
    api_key = await stored_api_key()
    persisted_key = await persisted_api_key()
    verifier = _s.activation_verifier or ""
    live_gateway = __import__("celerp.gateway.client", fromlist=["get_client"]).get_client()
    prefer_verifier = bool(
        intent == "connect"
        and verifier
        and live_gateway is not None
        and getattr(live_gateway, "ownership_conflict", False)
    )
    authority = {"kind": "none"}
    target = {"iid": local_iid}

    async def _verifier_activate(c):
        authority["kind"] = "verifier"
        target["iid"] = local_iid
        return await c.post(
            f"{relay_base}/auth/activate",
            json=activate_payload(
                local_iid, activation_verifier=verifier, include_handoff=True),
            headers={},
        )

    async def _activate(c):
        if prefer_verifier:
            return await _verifier_activate(c)
        if api_key:
            try:
                jwt, authenticated_iid = await fetch_relay_auth(
                    c, api_key=api_key)
            except RelayCredentialError as exc:
                if not exc.refused:
                    return {"error": "Could not verify the stored relay credential. Try again."}
                if verifier:
                    return await _verifier_activate(c)
                return {
                    "error": "This computer needs a fresh account verification before it can reconnect. "
                             "Use the Link Subscription field below.",
                    "instance_id": local_iid,
                }

            if authenticated_iid and authenticated_iid != local_iid:
                if verifier:
                    return await _verifier_activate(c)
                return {
                    "error": "This computer needs a fresh account verification before it can reconnect. "
                             "Use the Link Subscription field below.",
                    "instance_id": local_iid,
                }

            authority["kind"] = "credential"
            target["iid"] = authenticated_iid or local_iid
            return await c.post(
                f"{relay_base}/auth/activate",
                json=activate_payload(target["iid"], include_handoff=True),
                headers={"Authorization": f"Bearer {jwt}"},
            )

        if verifier:
            return await _verifier_activate(c)

        return {
            "error": "This computer needs account verification before it can connect.",
            "instance_id": local_iid,
        }

    try:
        r = await with_relay_client(RELAY_CONTROL_TIMEOUT, _activate)
    except (httpx.ConnectError, TimeoutError):
        return {"error": f"Connection to {relay_base} timed out or could not be reached. "
                         "Check your internet connection or firewall and try again."}
    except httpx.TimeoutException:
        return {"error": f"Connection to {relay_base} timed out."}
    except Exception as exc:
        return {"error": f"Could not reach relay: {type(exc).__name__}: {exc}"}
    if isinstance(r, dict):
        return r

    iid = target["iid"]
    if r.status_code == 404:
        return {
            "error": f"No active subscription found for this instance ({iid}). "
                     "Complete checkout first, or if you need to move your subscription "
                     "to this instance, use the Link Subscription field below.",
            "instance_id": iid,
        }
    if r.status_code == 402:
        return {"error": r.json().get("detail", "Subscription not active.")}
    if r.status_code in (401, 403):
        if prefer_verifier and authority["kind"] == "verifier":
            return {
                "verification_pending": True,
                "instance_id": local_iid,
            }
        return {
            "error": "This computer needs a fresh account verification before it can reconnect. "
                     "Use the Link Subscription field below.",
            "instance_id": local_iid,
        }
    if r.status_code != 200:
        return {"error": f"Relay returned {r.status_code}: {r.text[:120]}"}

    data = r.json()
    token = data.get("gateway_token") or (
        api_key if authority["kind"] == "credential" else "")
    if not token:
        return {"error": "Relay did not return an activation credential."}

    expected_key = (
        api_key if authority["kind"] == "credential"
        and persisted_key and persisted_key == api_key else None)
    keep_disconnected = intent == "account" and was_disconnected
    accepted = await _apply_gateway_token_api(
        token, iid, public_url=data.get("public_url"),
        tos_version=data.get("tos_version"),
        backup_encryption_key=data.get("backup_encryption_key"),
        tier=data.get("tier"), status=data.get("status"),
        expected_api_key=expected_key,
        expected_verifier=verifier if authority["kind"] == "verifier" else None,
        keep_disconnected=keep_disconnected,
        restart_transport=(intent == "connect"),
        acknowledged_copy_id=data.get("acknowledged_copy_id"),
    )
    if not accepted:
        return {
            "error": "Connection state changed while the relay request was in flight. Try again.",
            "instance_id": local_iid,
        }

    if keep_disconnected:
        return {
            "connected": False, "account_bound": True, "disconnected": True,
            "relay_status": "inactive", "public_url": "", "instance_id": iid,
        }

    gw = __import__("celerp.gateway.client", fromlist=["get_client"]).get_client()
    return {
        "connected": True,
        "account_bound": True,
        "relay_status": gw.relay_status if gw else "connecting",
        "public_url": data.get("public_url") or "",
        "instance_id": iid,
    }

_CLAIM_TOKEN_MAX = 512


def _validate_claim_token(raw: object) -> tuple[str | None, dict | None]:
    """Function-boundary validation for a claim token, before any relay call.

    Returns (token, None) when valid, else (None, {"error": ...}) with a neutral
    message. Bounds the length so a repeated resolve cannot push an unbounded
    payload at the relay.
    """
    token = raw.strip() if isinstance(raw, str) else ""
    if not token:
        return None, {"error": "Enter a claim token to continue."}
    if len(token) > _CLAIM_TOKEN_MAX:
        return None, {"error": "That claim token is too long to be valid."}
    return token, None


def _partner_identity(data: object) -> dict | None:
    """Presence/type-check a relay resolve response into a display identity.

    A 200 with missing or wrong-typed fields is treated as could-not-verify, never
    partially rendered or fabricated. The support_url and support_email are each
    sanitised through the shared guard the partner offer uses before either can
    reach an href; a hostile or non-canonical value is dropped to empty rather
    than carried through.
    """
    from celerp.gateway.state import safe_support_email, safe_support_url

    if not isinstance(data, dict):
        return None
    name = data.get("display_name")
    partner_id = data.get("partner_id")
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(partner_id, str) or not partner_id.strip():
        return None
    return {
        "display_name": name,
        "partner_id": partner_id,
        "support_email": safe_support_email(data.get("support_email")),
        "support_url": safe_support_url(data.get("support_url")),
    }


RELAY_CONTROL_TIMEOUT = 10.0


async def _post_partner_claim(path: str, body: dict) -> tuple[dict | None, dict | None]:
    """Send a partner claim request."""
    import httpx
    from celerp.gateway.state import (
        fetch_relay_bearer, relay_http_url, with_relay_client)
    from celerp.services.cloud_entitlement import stored_api_key

    api_key = await stored_api_key()
    if not api_key:
        return None, {"error": "This installation has no cloud identity, so a partner claim cannot be used."}
    relay_base = relay_http_url()

    async def _claim(c):
        jwt = await fetch_relay_bearer(c, api_key=api_key)
        return await c.post(
            f"{relay_base}{path}", json=body,
            headers={"Authorization": f"Bearer {jwt}"})

    try:
        r = await with_relay_client(RELAY_CONTROL_TIMEOUT, _claim)
    except httpx.ConnectError:
        return None, {"error": "Could not reach the relay to verify this claim. Check your internet connection."}
    except httpx.TimeoutException:
        return None, {"error": "Verifying this claim timed out. Try again."}
    except Exception as exc:
        return None, {"error": f"Could not verify this claim: {type(exc).__name__}."}
    if r.status_code == 409:
        return None, {"error": "This claim is no longer available. It may already have been claimed or expired."}
    if r.status_code != 200:
        return None, {"error": t("settings_cloud.partner_claim_error")}
    return r.json(), None


@settings_router.post("/partner-claim/resolve", openapi_extra=agent_excluded("secret"))
async def partner_claim_resolve(payload: dict, role: str = Depends(get_current_role)) -> dict:
    """Preview the partner identity behind a claim token. Owner/admin only. Binds
    nothing: a resolve leaves the install celerp_direct."""
    if ROLE_LEVELS.get(role, 0) < ROLE_LEVELS["admin"]:
        raise HTTPException(status_code=403, detail=t("settings_cloud.partner_claim_owner_admin"))
    token, err = _validate_claim_token(payload.get("claim_token"))
    if err:
        return err
    data, err = await _post_partner_claim("/partners/claims/resolve", {"token": token})
    if err:
        return err
    identity = _partner_identity(data)
    if identity is None:
        return {"error": t("settings_cloud.partner_claim_error")}
    return identity


@settings_router.post("/partner-claim/accept", dependencies=[Depends(require_install_owner)], openapi_extra=agent_excluded("secret"))
async def partner_claim_accept(payload: dict) -> dict:
    """Accept a partner claim: the relay binds the relationship and pushes the new
    commercial context. Owner/admin only. Accepting a token that is no longer
    acceptable (already claimed or expired) is a relay 409, surfaced as a neutral
    not-available message, never a fabricated success. Never touches gateway_token."""
    token, err = _validate_claim_token(payload.get("claim_token"))
    if err:
        return err
    data, err = await _post_partner_claim("/partners/claims/accept", {"token": token})
    if err:
        return err
    partner_id = data.get("partner_id") if isinstance(data, dict) else None
    if not isinstance(partner_id, str) or not partner_id.strip():
        return {"error": "This claim could not be accepted. It may be invalid, expired, or already used."}

    # Converge local commercial state synchronously from the authoritative
    # post-accept context the relay returns, so the UI never redirects to a
    # stale celerp_direct view when the WS push is offline or reconnecting. The
    # WS may already have applied the same/newer valid version - that is
    # converged success, not a failure. A malformed returned context must NOT
    # overwrite last-known-good and is surfaced to the caller.
    from celerp.gateway.state import apply_commercial_context_async, get_commercial_context
    ctx = data.get("commercial_context")
    if ctx is not None:
        if await apply_commercial_context_async(ctx) == "rejected":
            return {"error": "This claim was accepted but its details could not be applied. "
                             "Reopen Cloud settings to refresh."}
    return {
        "partner_id": partner_id,
        "commercial_mode": get_commercial_context().get("commercial_mode", "celerp_direct"),
    }


@settings_router.post("/cloud-accept-tos", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/cloud"}, summary="Accept the Celerp Connect terms of service so cloud features can start.")
async def cloud_accept_tos_api() -> dict:
    """Persist TOS acceptance, then restart through the gateway lifecycle."""
    from celerp.config import settings as _s, persist_cloud_settings
    from celerp.gateway import client as _gw
    from celerp.services.cloud_entitlement import reconfigure_gateway_runtime

    gw = _gw.get_client()
    tos_version = gw.required_tos_version if gw is not None else ""
    try:
        await asyncio.to_thread(persist_cloud_settings, tos_version=tos_version)
    except Exception as exc:
        return {
            "error": f"Could not save Terms acceptance: {type(exc).__name__}",
            "relay_status": gw.relay_status if gw is not None else "tos_required",
            "public_url": _s.celerp_public_url,
        }

    deferred = await reconfigure_gateway_runtime(restart=True)
    if deferred:
        return {"relay_status": "connecting", "public_url": _s.celerp_public_url}

    new_gw = _gw.get_client()
    for _ in range(15):
        if new_gw is None or new_gw.relay_status in ("active", "tos_required"):
            break
        await asyncio.sleep(0.2)
    return {
        "relay_status": new_gw.relay_status if new_gw is not None else "inactive",
        "public_url": _s.celerp_public_url,
    }


RELAY_ACCOUNT_METHODS_TIMEOUT = 6.0
RELAY_METHODS_TTL = 600.0
AI_OFFER_TIMEOUT = 2.0

# The relay's /auth/methods answer, shared by account-methods and ai-offer:
# {"value": dict, "at": monotonic fetch time}. One lock so concurrent misses
# share one fetch; a failed refetch keeps serving the last good answer.
_relay_methods: dict = {}
_relay_methods_lock = asyncio.Lock()


async def relay_auth_methods(timeout: float) -> dict | None:
    """The relay's sign-in methods and included counts, or None with no good answer yet."""
    def _fresh() -> dict | None:
        if _relay_methods and time.monotonic() - _relay_methods["at"] < RELAY_METHODS_TTL:
            return _relay_methods["value"]
        return None

    if (value := _fresh()) is not None:
        return value
    async with _relay_methods_lock:
        if (value := _fresh()) is not None:
            return value
        from celerp.gateway.state import relay_http_url
        import httpx
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await asyncio.wait_for(
                    c.get(f"{relay_http_url()}/auth/methods"), timeout=timeout)
            data = r.json() if r.status_code == 200 else None
        except Exception:
            data = None
        if isinstance(data, dict):
            _relay_methods.update(value=data, at=time.monotonic())
            return data
        return _relay_methods.get("value")


def _count(value) -> int | None:
    """A relay count: a non-negative int, else unknown."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _ai_counts(methods: dict | None) -> dict:
    """free_ai_questions and plan_ai_questions ({tier: count}) from a methods answer."""
    methods = methods or {}
    plans = methods.get("plan_ai_questions")
    plan_counts = {}
    if isinstance(plans, dict):
        plan_counts = {str(tier): n for tier, raw in plans.items()
                       if (n := _count(raw)) is not None}
    return {"free_ai_questions": _count(methods.get("free_ai_questions")),
            "plan_ai_questions": plan_counts or None}


@settings_router.get("/ai-offer", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show whether this installation is on a paid AI plan and how many AI questions it includes.")
async def ai_offer_api() -> dict:
    """Whether this install is on a paid AI plan, and the included AI question counts."""
    from celerp.gateway.state import PAID_TIERS, get_subscription_state
    return {"paid_ai": get_subscription_state()[0] in PAID_TIERS,
            **_ai_counts(await relay_auth_methods(AI_OFFER_TIMEOUT))}


@settings_router.get("/account-methods", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the ways this installation can be linked to a Celerp account.")
async def account_methods_api(
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Return available account-link methods."""
    from celerp.config import (
        activation_challenge, ensure_activation_verifier, ensure_instance_id,
        settings as _settings)
    from celerp.gateway.state import (
        RelayCredentialError, fetch_relay_auth, is_foreign_relay_identity,
        relay_http_url as _rhu)
    from celerp.services.cloud_entitlement import stored_api_key
    import httpx

    relay_base = _rhu()
    iid = await asyncio.to_thread(ensure_instance_id)
    install_owner = await is_install_owner(session, user.id)
    google = False
    free_email_quota = 0
    methods = None
    needs_activation_challenge = False
    start_url = f"{relay_base}/auth/google/start?instance_id={iid}"

    async def _relay_phase():
        nonlocal google, free_email_quota, methods
        nonlocal needs_activation_challenge, start_url
        methods = await relay_auth_methods(RELAY_ACCOUNT_METHODS_TIMEOUT)
        if methods is not None:
            google = bool(methods.get("google"))
            free_email_quota = int(methods.get("free_email_quota") or 0)
        async with httpx.AsyncClient(timeout=RELAY_ACCOUNT_METHODS_TIMEOUT) as c:
            if not install_owner:
                return

            api_key = await stored_api_key()
            if google and not api_key:
                needs_activation_challenge = True
                return

            if google and api_key:
                try:
                    jwt, authenticated_iid = await fetch_relay_auth(c, api_key=api_key)
                except RelayCredentialError as exc:
                    if exc.refused:
                        needs_activation_challenge = True
                    else:
                        google = False
                        start_url = ""
                    return
                if is_foreign_relay_identity(authenticated_iid, iid):
                    needs_activation_challenge = True
                    return
                params = {"instance_id": iid}
                from celerp.gateway import client as gateway_client
                live_gateway = gateway_client.get_client()
                if (
                    _settings.activation_verifier
                    and live_gateway is not None
                    and getattr(
                        live_gateway, "ownership_conflict", False
                    ) is True
                ):
                    params["activation_challenge"] = activation_challenge(
                        _settings.activation_verifier)
                su = await c.get(
                    f"{relay_base}/auth/google/start-url",
                    params=params,
                    headers={"Authorization": f"Bearer {jwt}"})
                if su.status_code == 200:
                    su_data = su.json()
                    if isinstance(su_data, dict) and su_data.get("url"):
                        start_url = str(su_data["url"])

    try:
        await asyncio.wait_for(
            _relay_phase(), timeout=RELAY_ACCOUNT_METHODS_TIMEOUT)
    except Exception:
        google = False
        start_url = ""
        needs_activation_challenge = False

    if install_owner and google and needs_activation_challenge:
        try:
            verifier = await asyncio.to_thread(ensure_activation_verifier)
            start_url = (
                f"{relay_base}/auth/google/start?instance_id={iid}"
                f"&activation_challenge={activation_challenge(verifier)}")
        except Exception:
            google = False
            start_url = ""

    return {
        "google": google,
        "free_email_quota": free_email_quota,
        **_ai_counts(methods),
        "google_start_url": start_url if install_owner else "",
    }


RELAY_ACCOUNT_SIGNUP_TIMEOUT = 8.0
RELAY_ACCOUNT_STATUS_TIMEOUT = 8.0


@settings_router.post("/account-signup", dependencies=[Depends(require_install_owner)], openapi_extra=agent_excluded("secret"))
async def account_signup_api(payload: dict) -> dict:
    """Proxy the magic-link signup request using the API-process instance_id."""
    import httpx
    from celerp.config import (
        ensure_connect_identity, activation_challenge)
    from celerp.gateway.state import relay_http_url as _rhu, with_relay_client
    email = str(payload.get("email", "")).strip()
    if not email:
        return {"error": "Email required."}
    relay_base = _rhu()

    try:
        iid, verifier = await asyncio.to_thread(ensure_connect_identity)
    except Exception as exc:
        return {"error": f"Could not persist account identity: {type(exc).__name__}"}

    async def _signup(c):
        return await c.post(
            f"{relay_base}/auth/signup/request",
            json={
                "email": email, "instance_id": iid,
                "activation_challenge": activation_challenge(verifier),
            })

    try:
        r = await with_relay_client(RELAY_ACCOUNT_SIGNUP_TIMEOUT, _signup)
    except (httpx.HTTPError, TimeoutError):
        return {"error": f"Cannot reach {relay_base} - check your internet connection."}
    if r.status_code == 202:
        try:
            data = r.json()
        except Exception:
            data = {}
        return {
            "sent": True,
            "delivery_pending": bool(
                isinstance(data, dict) and data.get("delivery_pending")),
        }
    try:
        detail = r.json().get("detail", r.text[:120])
    except Exception:
        detail = r.text[:120]
    return {"error": str(detail), "status_code": r.status_code}


@settings_router.get("/account-status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show which Celerp account this installation is linked to, if any.")
async def account_status_api(
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Return the current linked-account status."""
    import httpx
    from celerp.config import settings as _s, ensure_instance_id
    from celerp.gateway.state import (
        RelayCredentialError, fetch_relay_auth, is_foreign_relay_identity,
        relay_http_url as _rhu, with_relay_client)
    relay_base = _rhu()
    full_identity = await is_install_owner(session, user.id)
    try:
        iid = await asyncio.to_thread(ensure_instance_id)
    except Exception:
        return {"error": "unreachable"}

    async def _status(c):
        headers = {}
        api_key = _s.gateway_token if full_identity else ""
        if api_key:
            try:
                jwt, authenticated_iid = await fetch_relay_auth(c, api_key=api_key)
            except RelayCredentialError as exc:
                if not exc.refused:
                    raise
            else:
                if not is_foreign_relay_identity(authenticated_iid, iid):
                    headers = {"Authorization": f"Bearer {jwt}"}
        return await c.get(
            f"{relay_base}/auth/account",
            params={"instance_id": iid},
            headers=headers,
        )

    try:
        r = await with_relay_client(RELAY_ACCOUNT_STATUS_TIMEOUT, _status)
    except (httpx.HTTPError, TimeoutError, RelayCredentialError):
        return {"error": "unreachable"}
    if r.status_code != 200:
        return {"error": f"status {r.status_code}"}
    data = r.json()
    return data if isinstance(data, dict) else {"error": "unexpected response"}


# True wall-clock bounds for relay claim legs and the post-claim activation.
RELAY_CLAIM_TIMEOUT = 8.0
CLAIM_ACTIVATE_TIMEOUT = 4.0


@contextlib.contextmanager
def _relay_leg(leg: str):
    started = time.monotonic()
    outcome: dict = {"status": None}
    try:
        yield outcome
    finally:
        status = outcome["status"]
        logger.info(
            "relay %s leg: %.2fs %s", leg, time.monotonic() - started,
            f"status {status}" if status is not None else "no response")


async def _activate_after_claim(
    iid: str, relay_base: str, verifier: str, *,
    keep_disconnected: bool = False,
) -> dict | None:
    """Redeem the exact verifier approved by the successful claim."""
    import httpx
    from celerp.gateway.state import activate_payload, with_relay_client

    async def _activate(c):
        with _relay_leg("activate") as leg:
            resp = await c.post(
                f"{relay_base}/auth/activate",
                json=activate_payload(iid, activation_verifier=verifier, include_handoff=True),
            )
            leg["status"] = resp.status_code
        return resp

    try:
        resp = await with_relay_client(CLAIM_ACTIVATE_TIMEOUT, _activate)
    except (httpx.HTTPError, TimeoutError):
        return None
    if resp.status_code != 200:
        return None
    data = resp.json()
    token = data.get("gateway_token")
    if not token:
        return None
    accepted = await _apply_gateway_token_api(
        token, iid, public_url=data.get("public_url"),
        tos_version=data.get("tos_version"),
        backup_encryption_key=data.get("backup_encryption_key"),
        tier=data.get("tier"), status=data.get("status"),
        expected_verifier=verifier,
        keep_disconnected=keep_disconnected,
        acknowledged_copy_id=data.get("acknowledged_copy_id"),
    )
    if not accepted:
        return None
    if keep_disconnected:
        return {
            "connected": False, "account_bound": True, "disconnected": True,
            "relay_status": "inactive", "public_url": "", "instance_id": iid,
        }
    import celerp.gateway.client as _gw_mod
    gw = _gw_mod.get_client()
    return {
        "connected": True, "account_bound": True,
        "relay_status": gw.relay_status if gw else "connecting",
        "public_url": data.get("public_url") or "", "instance_id": iid,
    }


_CLAIM_FAILED = "Celerp could not complete this request. Try again in a few minutes."


@settings_router.post("/cloud-send-otp", dependencies=[Depends(require_install_owner)], openapi_extra=agent_excluded("claim_step"))
async def cloud_send_otp_api(payload: dict) -> dict:
    import httpx
    from celerp.config import activation_challenge, ensure_connect_identity
    from celerp.gateway.state import (
        RelayCredentialError, fetch_relay_auth, relay_error_detail,
        relay_http_url as _rhu, with_relay_client)
    from celerp.services.cloud_entitlement import stored_api_key

    email = str(payload.get("email", "")).strip()
    if not email:
        return {"error": "Email required."}
    relay_base = _rhu()
    api_key = await stored_api_key()
    iid, verifier = await asyncio.to_thread(ensure_connect_identity)

    async def _send_otp(c):
        headers = {}
        if api_key:
            try:
                jwt, authenticated_iid = await fetch_relay_auth(
                    c, api_key=api_key)
            except RelayCredentialError as exc:
                if not exc.refused:
                    raise
            else:
                if not authenticated_iid or authenticated_iid == iid:
                    headers["Authorization"] = f"Bearer {jwt}"
        with _relay_leg("send-otp") as leg:
            r = await c.post(
                f"{relay_base}/billing/claim/send-otp",
                json={
                    "email": email, "instance_id": iid,
                    "activation_challenge": activation_challenge(verifier),
                },
                headers=headers,
            )
            leg["status"] = r.status_code
        return r

    try:
        r = await with_relay_client(RELAY_CLAIM_TIMEOUT, _send_otp)
    except (httpx.ConnectError, TimeoutError):
        return {"error": f"Connection to {relay_base} timed out or could not be reached. "
                         "Check your internet connection or firewall and try again."}
    except httpx.TimeoutException:
        return {"error": f"Connection to {relay_base} timed out."}
    except Exception as exc:
        return {"error": f"Connection error: {type(exc).__name__}: {exc}"}

    if r.status_code == 200:
        out = {"ok": True, "instance_id": iid}
        try:
            out["delivery_pending"] = bool(r.json().get("delivery_pending"))
        except Exception:
            pass
        return out
    return {"error": relay_error_detail(r, _CLAIM_FAILED), "status_code": r.status_code,
            "instance_id": iid}

@settings_router.post("/cloud-claim", dependencies=[Depends(require_install_owner)], openapi_extra=agent_excluded("secret"))
async def cloud_claim_api(payload: dict) -> dict:
    import httpx
    from celerp.config import (
        activation_challenge, ensure_connect_identity,
        set_cloud_disconnected, settings as _s)
    from celerp.gateway.state import (
        RelayCredentialError, fetch_relay_auth, relay_error_detail,
        relay_http_url as _rhu, with_relay_client)
    from celerp.services.cloud_entitlement import stored_api_key

    email = str(payload.get("email", "")).strip()
    subscription_id = payload.get("subscription_id") or None
    otp_code = payload.get("otp_code") or None
    intent = str(payload.get("intent") or "connect")
    if intent not in {"connect", "account"}:
        intent = "connect"
    if not email:
        return {"error": "Email required."}

    was_disconnected = bool(_s.cloud_disconnected)
    relay_base = _rhu()
    api_key = await stored_api_key()
    iid, verifier = await asyncio.to_thread(ensure_connect_identity)

    async def _claim(c):
        headers = {"X-Instance-ID": iid}
        if api_key:
            try:
                jwt, authenticated_iid = await fetch_relay_auth(
                    c, api_key=api_key)
            except RelayCredentialError as exc:
                if not exc.refused:
                    raise
            else:
                if not authenticated_iid or authenticated_iid == iid:
                    headers["Authorization"] = f"Bearer {jwt}"

        claim_payload: dict = {
            "email": email,
            "activation_challenge": activation_challenge(verifier),
        }
        if subscription_id:
            claim_payload["subscription_id"] = subscription_id
        if otp_code:
            claim_payload["otp_code"] = otp_code
        with _relay_leg("claim") as leg:
            r = await c.post(
                f"{relay_base}/billing/claim",
                json=claim_payload, headers=headers)
            leg["status"] = r.status_code
        return r

    try:
        r = await with_relay_client(RELAY_CLAIM_TIMEOUT, _claim)
    except (httpx.ConnectError, TimeoutError):
        return {"error": (
            f"Connection to {relay_base} timed out before the relay confirmed the link. "
            "Try again, or restart Celerp: if the link already went through, "
            "the saved activation proof recovers it safely on startup.")}
    except httpx.TimeoutException:
        return {"error": (
            f"Connection to {relay_base} timed out before the relay confirmed the link. "
            "Try again, or restart Celerp: if the link already went through, "
            "the saved activation proof recovers it safely on startup.")}
    except Exception as exc:
        return {"error": f"Connection error: {type(exc).__name__}: {exc}"}

    if r.status_code == 401:
        try:
            detail = r.json().get("detail", {})
        except Exception:
            detail = {}
        if isinstance(detail, dict):
            return {
                "otp_error": True, "code": detail.get("code", "otp_invalid"),
                "attempts_left": detail.get("attempts_left", 0),
                "instance_id": iid}
        return {
            "otp_error": True, "code": str(detail),
            "attempts_left": 0, "instance_id": iid}
    if r.status_code == 400:
        try:
            detail = r.json().get("detail", "")
        except Exception:
            detail = ""
        if detail == "otp_required":
            return {"otp_required": True, "instance_id": iid}
        return {"error": relay_error_detail(r, _CLAIM_FAILED), "instance_id": iid}
    if r.status_code == 404:
        return {
            "error": "No subscription or free account found for that email. "
                     "Check the address and try again.", "instance_id": iid}
    if r.status_code == 429:
        return {"error": "Too many attempts. Try again in an hour.", "instance_id": iid}
    if r.status_code == 403:
        return {"error": "Email does not match the selected subscription.", "instance_id": iid}
    if r.status_code != 200:
        return {"error": relay_error_detail(r, _CLAIM_FAILED), "instance_id": iid}

    data = r.json()
    if data.get("requires_selection"):
        return {
            "requires_selection": True, "matches": data["matches"],
            "instance_id": iid}

    if intent == "connect" and was_disconnected:
        try:
            await asyncio.to_thread(set_cloud_disconnected, False)
        except Exception as exc:
            return {"error": f"Could not save reconnect state: {type(exc).__name__}",
                    "instance_id": iid}

    connected = await _activate_after_claim(
        iid, relay_base, verifier,
        keep_disconnected=(intent == "account" and was_disconnected),
    )
    result = connected or {"linked": True, "instance_id": iid}
    if data.get("notice"):
        result["notice"] = data["notice"]
    return result

@settings_router.get("/connectors-catalog", dependencies=[require_permission("manage_integrations")], openapi_extra={"x-celerp-agent": True}, summary="List the online stores and apps Celerp can connect to, such as Shopify, WooCommerce and Xero.")
async def connectors_catalog_api(
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Proxy relay /api/connectors using a fresh relay JWT (API process only)."""
    from celerp.config import settings as _s

    api_key = _s.gateway_token  # this is the permanent API key, not a JWT
    if not api_key:
        return {"error": "Not connected to relay.", "connectors": []}

    r = await _relay_connectors(api_key)
    if isinstance(r, dict):
        return r

    if r.status_code == 200:
        from celerp.connectors.ownership import (
            OWNERSHIP_OWNED,
            OWNERSHIP_UNASSIGNED,
            company_has_connector_claim,
            connector_ownership_state,
        )

        connectors = r.json().get("connectors", [])
        install_owner = await is_install_owner(session, user.id)
        for connector in connectors:
            name = str(connector.get("id") or "")
            ownership = await connector_ownership_state(session, company_id, name)
            connector["ownership"] = ownership
            connector["local_claim"] = await company_has_connector_claim(
                session, company_id, name
            )
            connector["can_reset"] = install_owner and ownership == OWNERSHIP_UNASSIGNED
            if name in _linked_connectors():
                # This Celerp connects these by a link code, whatever the catalog lists.
                connector["auth_type"] = "store_link"
            if connector.get("connected") and ownership != OWNERSHIP_OWNED:
                connector["connected"] = False
        return {"connectors": connectors}
    if r.status_code == 402:
        # Free accounts reach this page but connectors need a paid plan - show
        # the relay's plain upgrade message, not a bare status code.
        try:
            detail = r.json().get("detail", "")
        except Exception:
            detail = ""
        return {"error": detail or "Connectors need an active Celerp Connect plan.",
                "needs_plan": True, "connectors": []}
    return {"error": f"Relay returned {r.status_code}.", "connectors": []}


def _linked_connectors() -> frozenset[str]:
    from celerp.connectors.registry import all_connectors
    return frozenset(c.name for c in all_connectors() if c.connects_by_link)


async def _relay_connectors(api_key: str):
    """GET the connector catalog. Returns the httpx response, or an error dict
    shaped like the catalog proxy's reply when it cannot be reached."""
    import httpx
    from celerp.config import ensure_instance_id
    from celerp.gateway.state import (
        fetch_relay_auth, relay_http_url as _rhu, with_relay_client)

    relay_base = _rhu()
    iid = ensure_instance_id()

    async def _catalog(c):
        jwt, authenticated_iid = await fetch_relay_auth(c, api_key=api_key)
        return await c.get(
            f"{relay_base}/api/connectors",
            params={"instance_id": authenticated_iid or iid},
            headers={"Authorization": f"Bearer {jwt}"},
        )

    try:
        return await with_relay_client(8.0, _catalog)
    except httpx.ConnectError:
        return {"error": f"Cannot reach {relay_base}.", "connectors": []}
    except httpx.TimeoutException:
        return {"error": "Relay timed out.", "connectors": []}
    except Exception as exc:
        return {"error": str(exc), "connectors": []}


async def _relay_reports_connected(api_key: str, platform: str) -> bool | None:
    """Whether ``platform`` is currently connected; None when that could not
    be checked."""
    r = await _relay_connectors(api_key)
    if isinstance(r, dict) or r.status_code != 200:
        return None
    for connector in r.json().get("connectors", []):
        if connector.get("id") == platform:
            return bool(connector.get("connected"))
    return False


@settings_router.post("/connectors/{platform}/authorize-url", dependencies=[require_permission("manage_integrations")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Get the sign-in link that connects an online store or app to this company.")
@needs_modules_for("platform", PRODUCT_CHANNEL_MODULES)
async def connector_authorize_url(
    platform: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Get an OAuth authorization URL for a connector."""
    import httpx
    from celerp.config import settings as _s, ensure_instance_id

    api_key = _s.gateway_token
    if not api_key:
        return {"error": "Not connected to relay."}

    from celerp.connectors.base import ConnectorCategory, SyncFrequency
    from celerp.connectors.ownership import (
        PRODUCT_CHANNEL_PLATFORMS,
        ConnectorOwnershipError,
        claim_connector_ownership,
        lock_connector_operation,
        release_connector_ownership,
    )
    from celerp.connectors.registry import get as get_connector

    try:
        connector = get_connector(platform)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=platform)) from exc
    if connector.connects_by_link:
        from celerp.accounting_roles import refused
        raise refused(409, "connectors.connects_by_link")

    category = getattr(connector.category, "value", connector.category)
    default_frequency = (
        SyncFrequency.REALTIME.value
        if category == ConnectorCategory.WEBSITE.value
        else SyncFrequency.MANUAL.value
    )
    async def _claim() -> bool:
        try:
            _config, created = await claim_connector_ownership(
                session,
                company_id,
                platform,
                default_sync_frequency=default_frequency,
                report_created=True,
            )
        except ConnectorOwnershipError as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
        return created

    ownership_created = await _claim()
    if not ownership_created:
        # This company started an authorization before. A finished connection
        # must be disconnected first; an unfinished one is replaced by this
        # attempt. The check runs without the connector lock held, so a sync
        # in progress is never held up by it.
        await session.rollback()
        connected = await _relay_reports_connected(api_key, platform)
        if connected is None:
            return {"error": "Could not check the existing connection with the relay."}
        if connected:
            return {
                "error": "Disconnect the existing connector before reconnecting it."
            }
        ownership_created = await _claim()

    try:
        # Old product links become history in the same commit that makes the
        # company the connector's owner.
        if platform in PRODUCT_CHANNEL_PLATFORMS:
            from celerp.connectors.product_links import detach_product_links
            await detach_product_links(session, company_id, platform)
        await session.commit()
        await lock_connector_operation(
            session, company_id, platform, require_owner=True, exclusive=True
        )
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    except Exception:
        await session.rollback()
        return {"error": "Could not save the connector connection state."}

    from celerp.gateway.state import (
        fetch_relay_auth, relay_http_url as _rhu, with_relay_client)
    relay_base = _rhu()
    iid = ensure_instance_id()

    async def _authorize(c):
        jwt, authenticated_iid = await fetch_relay_auth(c, api_key=api_key)
        params = {"instance_id": authenticated_iid or iid}
        return await c.get(
            f"{relay_base}/oauth/{platform}/authorize",
            params=params,
            headers={"Authorization": f"Bearer {jwt}"},
        )

    async def _cancel(c):
        jwt, _ = await fetch_relay_auth(c, api_key=api_key)
        return await c.delete(
            f"{relay_base}/tokens/{platform}",
            headers={"Authorization": f"Bearer {jwt}"},
        )

    async def _cleanup_new_claim() -> bool:
        try:
            cancelled = await with_relay_client(8.0, _cancel)
        except Exception:
            await session.rollback()
            return False
        if (
            isinstance(cancelled, dict)
            or cancelled.status_code not in (200, 404)
        ):
            await session.rollback()
            return False

        await session.rollback()
        try:
            await release_connector_ownership(session, company_id, platform)
            await session.commit()
            return True
        except Exception:
            await session.rollback()
            return False

    async def _failure(message: str) -> dict:
        cleaned = await _cleanup_new_claim()
        if ownership_created and not cleaned:
            return {
                "error": (
                    f"{message} The connection could not be cleaned up automatically; "
                    "disconnect it before retrying."
                )
            }
        return {"error": message}

    try:
        stale = await with_relay_client(8.0, _cancel)
        if isinstance(stale, dict) or stale.status_code not in (200, 404):
            return await _failure("Could not reset the previous connection.")
        response = await with_relay_client(8.0, _authorize)
    except httpx.ConnectError:
        return await _failure("Cannot reach relay.")
    except httpx.TimeoutException:
        return await _failure("Relay timed out.")
    except Exception:
        return await _failure("Connector authorization failed.")

    if isinstance(response, dict):
        message = str(
            response.get("error")
            or response.get("detail")
            or "Connector authorization failed."
        )
        return await _failure(message)

    if response.status_code == 200:
        authorize_url = response.json().get("authorize_url", "")
        if authorize_url:
            await session.commit()
            return {"authorize_url": authorize_url}
        return await _failure("Authorization URL was not returned.")

    try:
        detail = response.json().get("detail", response.text[:120])
    except Exception:
        detail = response.text[:120]
    return await _failure(detail or "Connector authorization failed.")
