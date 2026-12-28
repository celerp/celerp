# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Persistent WebSocket client to relay.celerp.com.

Opt-in: started only when GATEWAY_TOKEN is configured.
A Celerp instance with no GATEWAY_TOKEN never contacts celerp.com.

HTTP proxy: the relay forwards external requests (from <slug>.celerp.com)
over the WS connection. This client handles them locally and returns
the response. No cloudflared or per-customer tunnels needed.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
import uuid
from typing import Any
from urllib.parse import unquote

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

from celerp.config import settings
from celerp.config_store import merge_packaged_config

log = logging.getLogger(__name__)

_BACKOFF_MAX = 60     # seconds
# Consecutive auth rejections before the client stops retrying: a rejected
# credential never heals on its own, so beyond a small allowance for a
# mid-deploy blip every further attempt is noise.
_AUTH_FAILED_MAX = 3
_CONNECT_FAILURES_ERROR = 3
_OWNERSHIP_RETRY_SECONDS = 10
_RETRYABLE_ERROR_SECONDS = 5
# Lazy free-tier teardown: check this often, and drop the tunnel only after this
# many seconds without needing it (needs_connection) AND no proxied request (the grace
# window debounces a revoke-then-reshare so it does not flap connect/disconnect).
_REAP_INTERVAL = 15 * 60   # seconds
_REAP_GRACE = 5 * 60       # seconds
# A single websocket send that cannot be handed to the transport within this long means the
# socket is wedged (a stalled or backpressured peer). Bound every send so it surfaces as an
# error instead of pinning the proxy task holding a relay slot forever.
_SEND_DEADLINE = 30        # seconds
# Anonymous API-app pages reached from outside: shared documents and pay links a visitor
# opens, and the key check a client company's installation makes before it syncs (granting
# that key needs sign-in, so /company-peers/grants stays on the UI server). Matched on a
# segment boundary, so /payments or /shared-thing stay on the UI server.
_PUBLIC_API_PREFIXES = (
    "/share",
    "/pay",
    "/company-peers/verify",
    "/connector-media",
)


class _SharedProxyTransport(httpx.AsyncHTTPTransport):
    """A shared bounded transport reused by a fresh AsyncClient per proxied request.

    Each proxied browser request gets its own cheap AsyncClient so no cookie state
    carries between visitors, but they all drive requests through this one
    transport, whose Limits cap how many connections the gateway opens into the
    local app. httpx.AsyncClient.__aexit__ (and aclose) unconditionally closes its
    transport, so a per-request client leaving its `async with` block would tear
    the shared pool out from under a sibling request. The per-client close is
    therefore a no-op here: the pool outlives every client and is torn down only
    by shutdown_pool(), called once from GatewayClient.close(). This mirrors the
    UI's own shared-transport pattern; a local copy avoids the gateway layer
    depending on the UI layer.
    """

    async def aclose(self) -> None:
        return None

    async def __aexit__(self, *exc_info) -> None:
        return None

    async def shutdown_pool(self) -> None:
        await super().aclose()


# Hop-by-hop and framing headers a proxied response never carries back: the relay
# sets its own Content-Length from the body or the stream's declared length.
_RESPONSE_SKIP = {"transfer-encoding", "connection", "keep-alive", "content-length"}


class _Window:
    """The response chunks one connection has sent and the relay has not yet
    acknowledged, shared by every stream on that connection (the relay's
    advertised window). A stream holds its credit until the relay acknowledges
    its last chunk or cancels the request, so a store that leaves before reading
    never pins the window."""

    def __init__(self, size: int, chunk_bytes: int) -> None:
        self.size = size
        self.chunk_bytes = chunk_bytes
        self._sent: dict[str, int] = {}
        self._acked: dict[str, int] = {}
        self._last: dict[str, int] = {}
        self._changed = asyncio.Condition()

    def _unacked(self) -> int:
        return sum(seq - self._acked.get(rid, -1) for rid, seq in self._sent.items())

    def _drop(self, rid: str) -> None:
        for held in (self._sent, self._acked, self._last):
            held.pop(rid, None)

    def _settle(self, rid: str) -> None:
        if rid in self._last and self._acked.get(rid, -1) >= self._last[rid]:
            self._drop(rid)

    async def reserve(self, rid: str, seq: int) -> None:
        """Wait until the connection may hold one more chunk, then count it sent."""
        async with self._changed:
            await self._changed.wait_for(lambda: self._unacked() < self.size)
            self._sent[rid] = seq

    async def ack(self, rid: str, seq: Any) -> None:
        """The relay consumed chunks up to seq (cumulative)."""
        if type(seq) is not int:
            return
        async with self._changed:
            if rid in self._sent:
                self._acked[rid] = max(self._acked.get(rid, -1), min(seq, self._sent[rid]))
                self._settle(rid)
                self._changed.notify_all()

    async def finish(self, rid: str) -> None:
        """The stream sent its last chunk: its credit goes once that one is acknowledged."""
        async with self._changed:
            if rid in self._sent:
                self._last[rid] = self._sent[rid]
                self._settle(rid)
                self._changed.notify_all()

    async def release(self, rid: str) -> None:
        """The stream ended without its acknowledgments (aborted or cancelled)."""
        async with self._changed:
            self._drop(rid)
            self._changed.notify_all()


async def _pieces(body: bytes, size: int):
    for i in range(0, len(body), size):
        yield body[i:i + size]


def _declared_length(resp: httpx.Response) -> int | None:
    raw = resp.headers.get("content-length", "")
    return int(raw) if raw.isdigit() else None


class GatewayClient:
    """Persistent outbound WS connection to the Celerp gateway.

    Lifecycle:
        client = GatewayClient(token, instance_id)
        asyncio.create_task(client.run())   # starts connection loop

    The connection loop runs forever with exponential-backoff reconnect.
    Call client.stop() to shut down cleanly.
    """

    def __init__(self, gateway_token: str, instance_id: str, gateway_url: str) -> None:
        self._token = gateway_token
        self._instance_id = instance_id
        self._url = gateway_url
        self._ws: Any = None
        self._running = False
        self._stop_event = asyncio.Event()
        # Reaper wakeup, separate from _stop_event so the teardown timer is
        # independent of the connect/backoff loop's own stop signalling.
        self._reaper_stop = asyncio.Event()
        # Monotonic time of the last proxied request; drives the reaper grace window.
        # 0.0 = none served yet this process.
        self._last_request_monotonic: float = 0.0
        self._relay_status: str = "inactive"  # inactive | connecting | active | tos_required | error
        # One visible line per outage, not one per retry: set on the first
        # failed attempt, cleared by hello_ack so the next outage warns again.
        self._loss_announced = False
        # Consecutive auth rejections; at _AUTH_FAILED_MAX the client goes
        # terminal (_auth_rejected) and run() idles instead of reconnecting.
        self._auth_failures = 0
        self._auth_rejected = False
        self._connect_failures = 0
        self._ownership_conflict = False
        self._retryable_error = False
        self._required_tos_version: str = ""
        # Hold strong refs to fire-and-forget tasks so the loop can't GC them mid-run
        # (a dropped task = a lost proxy response or webhook sync).
        self._bg_tasks: set = set()
        # In-flight proxy tasks keyed by relay request id so an http.cancel frame can
        # abort exactly the one request it names, and no other.
        self._inflight: dict[str, asyncio.Task] = {}
        # The chunked tunnel of the current connection: its shared chunk window when
        # the hello_ack granted one (None otherwise), and the request bodies the relay
        # is sending in chunks, by request id, until their end frame.
        self._window: _Window | None = None
        self._partial_requests: dict[str, dict] = {}
        # A transport reconfiguration may be requested by an activation while the
        # current Web Access request is itself being proxied over this socket. Drain
        # already-started requests before reconnecting; new requests fail fast until
        # the handoff completes so no fresh work is cancelled mid-response.
        self._proxy_drain_generation = 0
        self._proxy_draining: int | None = None
        self._proxy_idle = asyncio.Event()
        self._proxy_idle.set()
        # Connection generation: bumped on every teardown so a response produced by a
        # request that outlived its socket can be recognised as stale and dropped
        # rather than sent on the freshly rebuilt connection.
        self._generation: int = 0
        # One shared bounded transport for all proxied requests, built lazily. Each
        # proxied request opens its own cheap AsyncClient over this transport, so no
        # cookie state carries between visitors, while the transport's Limits cap how
        # many connections the gateway opens into the local app (a fresh full client
        # per request opened an unbounded number of pools under load).
        self._http_transport: _SharedProxyTransport | None = None
        # Observability counters for the proxy path, surfaced when the connection ends.
        self._proxied_count = 0
        self._cancelled_count = 0
        self._timeout_count = 0
        self._stale_dropped_count = 0
        # Resolve local server ports for proxy routing.
        # In Electron builds the ports are dynamic; Electron passes them via
        # CELERP_API_PORT / CELERP_UI_PORT env vars so we don't rely on the
        # config file (which still holds the stale defaults 8000/8080).
        env_api = os.environ.get("CELERP_API_PORT", "")
        env_ui = os.environ.get("CELERP_UI_PORT", "")
        if env_api and env_ui:
            self._api_port: int = int(env_api)
            self._ui_port: int = int(env_ui)
        else:
            from celerp.config import read_config
            cfg = read_config() or {}
            self._ui_port = cfg.get("server", {}).get("ui_port", 8080)
            self._api_port = cfg.get("server", {}).get("api_port", 8000)

    def _local_port_for(self, path: str, method: str = "GET", authorization: str = "") -> int:
        """Route a relayed request to the local server that owns the path.

        Browser-facing traffic lives on the UI server — including routes under
        /api/, which are UI-server endpoints (HTMX fragments, image/barcode
        previews, item & bulk actions), NOT the internal data API. The API
        server is an internal backend the UI calls server-side via api_client.
        The exceptions are the anonymous API-app pages reached from outside
        (_PUBLIC_API_PREFIXES): routed to the UI server they 404, so every shared
        document, every pay link and every accountant sync call would be dead. So are
        the import and file routes a client company's installation signs with its key
        (peer_access.PEER_ROUTES); the same routes signed in through a browser stay UI.
        """
        from celerp.services.peer_access import route_entity

        if any(path == p or path.startswith(p + "/") for p in _PUBLIC_API_PREFIXES):
            return self._api_port
        if authorization.startswith("Peer ") and route_entity(method, path) is not None:
            return self._api_port
        return self._ui_port

    def _spawn(self, coro) -> None:
        """Run a coroutine fire-and-forget while holding a strong reference to the
        task (discarded on completion) so it can't be garbage-collected mid-run."""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _spawn_proxy(self, payload: dict) -> None:
        """Run a proxied request fire-and-forget, keyed by its relay request id so an
        http.cancel frame can abort exactly that task. The key is cleared when the task
        finishes (a cancel arriving after completion is then a harmless no-op)."""
        request_id = payload.get("id", "")
        self._proxy_idle.clear()
        task = asyncio.create_task(self._handle_proxy_request(payload))
        self._bg_tasks.add(task)
        self._inflight[request_id] = task

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if self._inflight.get(request_id) is t:
                del self._inflight[request_id]
            if not self._inflight:
                self._proxy_idle.set()

        task.add_done_callback(_done)

    def has_inflight_proxy_requests(self) -> bool:
        return bool(self._inflight)

    def begin_proxy_drain(self) -> int:
        """Stop admitting new proxied requests and return this drain generation."""
        self._proxy_drain_generation += 1
        self._proxy_draining = self._proxy_drain_generation
        return self._proxy_drain_generation

    async def wait_for_proxy_idle(self) -> None:
        """Wait until all requests admitted before the drain have replied."""
        while self._inflight:
            await self._proxy_idle.wait()

    def owns_proxy_drain(self, generation: int) -> bool:
        return self._proxy_draining == generation

    def end_proxy_drain(self, generation: int) -> None:
        if self._proxy_draining == generation:
            self._proxy_draining = None

    def is_draining_for_reconfigure(self) -> bool:
        return self._proxy_draining is not None

    # ── Public API ─────────────────────────────────────────────────────

    async def run(self) -> None:
        """Connection loop with exponential backoff. Runs until stop() is called.

        A free instance's tunnel is lazy: a reaper task, owned by this loop so it
        observes the same connection it manages, drops the tunnel once no share is
        live and nothing has been served within the grace window."""
        self._running = True
        self._proxy_draining = None
        self._stop_event.clear()
        self._reaper_stop.clear()
        reaper = asyncio.create_task(self._reaper_loop())
        try:
            backoff = 1
            while self._running:
                if self._proxy_draining is not None:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=1)
                        break
                    except asyncio.TimeoutError:
                        continue
                if self._retryable_error:
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=_RETRYABLE_ERROR_SECONDS,
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                if self._ownership_conflict:
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=_OWNERSHIP_RETRY_SECONDS,
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                if self._relay_status == "tos_required" or self._auth_rejected:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=1)
                        break  # stop() was called
                    except asyncio.TimeoutError:
                        pass
                    continue
                try:
                    await self._connect_and_serve()
                    backoff = 1  # reset on clean disconnect
                except Exception as exc:
                    if self._running and not self._auth_rejected:
                        self._connect_failures += 1
                        if self._connect_failures >= _CONNECT_FAILURES_ERROR:
                            self._set_status("error")
                    if self._loss_announced or not self._running or self._auth_rejected:
                        # A failure while stopping is shutdown, not a loss to announce.
                        log.debug("Gateway retry failed: %s. Next attempt in %ds.", exc, backoff)
                    else:
                        self._loss_announced = True
                        log.warning("Relay connection lost. Reconnecting in the background.")
                        log.debug("Gateway connection lost: %s. First retry in %ds.", exc, backoff)
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                        break  # stop() was called during backoff
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(backoff * 2, _BACKOFF_MAX)
        finally:
            self._reaper_stop.set()
            reaper.cancel()
            try:
                await reaper
            except (asyncio.CancelledError, Exception):
                pass

    def stop(self) -> None:
        """Signal the run loop to stop. Call close() from async context for clean WS shutdown."""
        self._running = False
        self._loss_announced = False
        self._auth_failures = 0
        self._auth_rejected = False
        self._connect_failures = 0
        self._ownership_conflict = False
        self._retryable_error = False
        self._proxy_drain_generation += 1
        self._proxy_draining = None
        self._stop_event.set()
        self._reaper_stop.set()

    async def close(self) -> None:
        """Async-safe shutdown: signal stop and close the active websocket immediately.

        Call this from async context (e.g. lifespan teardown) instead of stop().
        Awaiting ws.close() unblocks the `async for` receive loop so _connect_and_serve
        exits cleanly, which lets the gateway_task finish without Uvicorn hanging.
        """
        self._running = False
        self._loss_announced = False
        self._auth_failures = 0
        self._auth_rejected = False
        self._connect_failures = 0
        self._ownership_conflict = False
        self._retryable_error = False
        self._proxy_drain_generation += 1
        self._proxy_draining = None
        self._stop_event.set()
        self._reaper_stop.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        await self._close_http_transport()

    async def _should_reap(self) -> bool:
        """A free instance that does not need its tunnel (needs_connection) and has
        no recent proxied request should drop it. A paid instance (public_url set) is never reaped. Best
        effort: any error reading state defers teardown (returns False)."""
        try:
            if self._proxy_draining is not None or self._inflight:
                return False
            from celerp.config import settings
            if settings.celerp_public_url:
                return False
            from celerp.gateway import needs_connection
            if await needs_connection():
                return False
            last = self._last_request_monotonic
            if last and (time.monotonic() - last) < _REAP_GRACE:
                return False
            return True
        except Exception:
            log.debug("Gateway reaper: state check failed; deferring teardown", exc_info=True)
            return False

    async def _reaper_loop(self) -> None:
        """Every _REAP_INTERVAL, drop the tunnel once _should_reap() holds. Runs
        alongside the connect loop and exits when stop()/close() is signalled."""
        while self._running:
            try:
                await asyncio.wait_for(self._reaper_stop.wait(), timeout=_REAP_INTERVAL)
                return  # stop requested
            except asyncio.TimeoutError:
                pass
            if not self._running:
                return
            if await self._should_reap():
                log.info("Gateway: tunnel not needed and idle past grace; dropping tunnel.")
                # The slot empties first: close() ends run(), which cancels this task.
                if get_client() is self:
                    set_client(None)
                await self.close()
                return

    @property
    def relay_status(self) -> str:
        return self._relay_status

    def is_serving(self, token: str) -> bool:
        """True when this client is the live tunnel for `token` and has not gone
        dead. A client whose credential the relay rejected (_auth_rejected) or that
        latched the error state idles in run() with no open socket, so a caller that
        just persisted a token must tear it down and rebuild rather than trust the
        set-client no-op. A token mismatch means the persisted credential rotated out
        from under this client."""
        return (
            self._token == token
            and not self._auth_rejected
            and self._relay_status != "error"
        )

    def uses_token(self, token: str) -> bool:
        return self._token == token

    @property
    def ownership_conflict(self) -> bool:
        return self._ownership_conflict

    @property
    def required_tos_version(self) -> str:
        return self._required_tos_version

    def _set_status(self, status: str) -> None:
        """Set the relay status and, on a *change*, emit a one-line sentinel on stdout.

        The Electron host reads the spawned API process's stdout and holds a power-save
        assertion while the relay is serving (keeps the Mac awake so an idle sleep can't drop
        the connection - C4). Routing every status transition through here is the single
        producer of that signal; outside Electron the line is just harmless log noise.
        """
        if status == self._relay_status:
            return
        self._relay_status = status
        try:
            print(f"CELERP_RELAY_STATE={status}", flush=True)
        except Exception:
            pass

    # ── Internal ───────────────────────────────────────────────────────

    async def _connect_and_serve(self) -> None:
        log.debug("Connecting to gateway at %s", self._url)
        self._set_status("connecting")
        # Keepalive on: a silently-dead connection (e.g. the host sleeping) raises
        # ConnectionClosed within ~ping_interval+ping_timeout, so _connect_and_serve
        # exits and run()'s backoff loop reconnects — instead of blocking forever on
        # a half-open socket while the relay returns 502.
        # max_size: a relay that does not grant the chunked tunnel forwards each
        # proxied HTTP request as ONE base64'd WS message, so the default 1 MiB frame
        # cap silently broke bulk uploads (a ZIP body > ~750 KB overflowed the frame →
        # connection drop → relay 504). 160 MiB covers a ~100 MB body (≈134 MB base64)
        # with margin; on a chunked tunnel every frame stays under the relay's limit.
        # Pin the gateway WS to HTTP/1.1 (never offer h2 in the TLS ALPN) so the relay
        # host can be re-fronted by an edge/CDN without a new build ever negotiating h2.
        # Only for wss:// - a plaintext ws:// (local/dev) takes no TLS context.
        _ssl_ctx = None
        if self._url.startswith("wss://"):
            import ssl as _ssl
            _ssl_ctx = _ssl.create_default_context()
            _ssl_ctx.set_alpn_protocols(["http/1.1"])
        handshake_accepted = False
        try:
            async with websockets.connect(
                self._url, ssl=_ssl_ctx, ping_interval=20, ping_timeout=20, max_size=160 * 1024 * 1024
            ) as ws:
                if self._stop_event.is_set():
                    return  # stopped while connecting: close() had no socket to close
                self._ws = ws
                # Read current TOS version from config
                from celerp.config import read_config
                cfg = read_config() or {}
                tos_version = cfg.get("cloud", {}).get("tos_version", "")
                # App version: the Electron wrapper passes the release version via
                # CELERP_APP_VERSION; fall back to the package version. Sent on every
                # connect so the handshake reflects the build that is actually running.
                from celerp import __version__ as _pkg_version
                app_version = os.environ.get("CELERP_APP_VERSION") or _pkg_version
                # Send hello handshake
                await self._send(ws, {
                    "type": "hello",
                    "id": str(uuid.uuid4()),
                    "payload": self._build_hello_payload(tos_version, app_version),
                })
                # Message dispatch loop
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        log.warning("Gateway sent non-JSON frame: %r", raw)
                        continue
                    await self._dispatch(msg)
                    if msg.get("type") == "hello_ack":
                        handshake_accepted = True
        finally:
            # Teardown runs on every exit - clean end of the message stream OR an
            # abnormal disconnect raised mid-serve. Kept in a finally so an exception
            # from the async-for can't leave a dangling socket, an unfenced generation,
            # and a stuck status behind.
            self._ws = None
            # A new generation for the next connection: any proxy response still in
            # flight from this socket is now stale and must not be sent on the rebuilt
            # one. Cancel the in-flight proxy tasks that belong to the dead connection -
            # their responses can never be delivered on a socket that no longer exists.
            self._generation += 1
            for task in list(self._inflight.values()):
                if not task.done():
                    task.cancel()
            self._inflight.clear()
            self._proxy_idle.set()
            self._window = None
            self._partial_requests.clear()
            log.debug(
                "Gateway proxy activity this connection: proxied=%d cancelled=%d "
                "timed_out=%d stale_dropped=%d",
                self._proxied_count, self._cancelled_count,
                self._timeout_count, self._stale_dropped_count,
            )
            from celerp.gateway.state import set_session_token, set_tunnel_limits
            set_session_token("")
            set_tunnel_limits(None)
            if self._relay_status not in ("error", "tos_required", "active_elsewhere"):
                self._set_status("inactive")
        if (not handshake_accepted and self._running
                and not self._auth_rejected
                and self._relay_status not in ("tos_required", "active_elsewhere")):
            raise ConnectionError("Gateway connection ended before activation.")

    # Each Celerp Connect delivery type this install records, and its handler. The
    # hello declares exactly these keys, so Cloud holds back any type not listed.
    _DELIVERIES = {
        "invoice.payment": "_handle_invoice_payment",
        "invoice.payment_release": "_handle_invoice_payment_release",
        "invoice.refund": "_handle_invoice_refund",
        "invoice.fees": "_handle_invoice_fees",
        "invoice.dispute": "_handle_invoice_dispute",
        "collection.attempt": "_handle_collection_attempt",
        "collection.binding": "_handle_collection_binding",
        "shopify.compliance": "_handle_shopify_compliance",
    }
    # Payload forms this install reads, declared beside the delivery types: Cloud holds
    # a delivery of a payment Stripe split over invoices (its "shares") from a version
    # that does not declare it, since that version would read the whole payment as one
    # invoice's.
    _READS = ("payment.shares",)

    def _build_hello_payload(self, tos_version: str, app_version: str) -> dict:
        """Build the hello frame payload.

        The base keys match a direct install byte for byte. Partner deployment
        association happens separately, before the gateway starts
        (celerp.gateway.bootstrap) - the handshake never carries the credential.
        "tunnel" asks for the chunked tunnel: the relay grants it in hello_ack with
        its limits, and large bodies then cross in chunks under its frame limit.
        """
        return {
            "gateway_token": self._token,
            "instance_id": self._instance_id,
            "tos_version": tos_version,
            "version": app_version,
            "delivery_types": sorted([*self._DELIVERIES, *self._READS]),
            "tunnel": {"chunked": 1},
        }

    async def _dispatch(self, msg: dict) -> None:
        msg_type = msg.get("type", "")
        payload = msg.get("payload", {})

        if msg_type == "hello_ack":
            from celerp.config import settings as _settings
            if _settings.cloud_disconnected:
                from celerp.gateway.state import set_session_token
                set_session_token("")
                return
            self._ownership_conflict = False
            self._retryable_error = False
            self._connect_failures = 0
            self._set_status("active")
            self._auth_failures = 0  # an accepted handshake clears the strike count
            # Relay returns the canonical instance_id - store it for quota calls
            from celerp.gateway.state import set_session_token, set_instance_id
            canonical_id = payload.get("instance_id", "")
            if canonical_id and canonical_id != self._instance_id:
                log.debug("Gateway: canonical instance_id updated %s -> %s", self._instance_id, canonical_id)
                self._instance_id = canonical_id
            set_instance_id(self._instance_id)
            # The chunked tunnel and its limits hold for this connection only: a
            # hello_ack that grants none clears what an earlier one advertised.
            from celerp.gateway.state import get_tunnel_limits, set_tunnel_limits
            tunnel = payload.get("tunnel")
            set_tunnel_limits(tunnel.get("limits") if isinstance(tunnel, dict) else None)
            limits = get_tunnel_limits()
            self._window = (_Window(limits["window"], limits["chunk_bytes"])
                            if {"window", "chunk_bytes"} <= limits.keys() else None)
            # Store the session token exactly as the relay issues it. An empty
            # value is the relay's verdict, not an omission: whatever arrived
            # replaces any stored value, including "".
            session_token = payload.get("session_token", "")
            set_session_token(session_token)
            if not session_token:
                log.debug("Gateway hello_ack: no session token issued (instance=%s)", self._instance_id)
            if self._loss_announced:
                self._loss_announced = False
                log.info("Relay connection restored.")
            else:
                log.info("Relay connected.")
            log.debug("Gateway handshake complete (instance_id=%s)", self._instance_id)
            feature_flags = payload.get("feature_flags", {})
            if feature_flags:
                from celerp.gateway.state import set_feature_flags
                set_feature_flags(feature_flags)
                await self._persist_feature_flags(feature_flags)
            # commercial_context rides hello_ack when present; its absence must
            # leave any cached partner_managed identity intact, so the read is
            # presence-guarded rather than defaulted.
            if "commercial_context" in payload:
                from celerp.gateway.state import apply_commercial_context_async
                await apply_commercial_context_async(payload["commercial_context"])
            # tier/status ride hello_ack too (not just subscription_updated): a
            # plain free connection never triggers a Stripe billing event, so
            # that push alone would never tell a free instance its own tier.
            tier = payload.get("tier", "")
            if tier:
                from celerp.gateway.state import set_subscription_state
                set_subscription_state(tier, payload.get("status", ""))

        elif msg_type == "session.refresh":
            from celerp.config import settings as _settings
            if _settings.cloud_disconnected:
                return
            from celerp.gateway.state import set_session_token
            session_token = payload.get("session_token")
            if session_token:
                set_session_token(session_token)
                log.debug("Gateway session token refreshed.")
            else:
                log.debug("Gateway session refresh ignored: no token supplied.")

        elif msg_type == "error":
            code = payload.get("code", "")
            if code == "tos_required":
                self._set_status("tos_required")
                self._required_tos_version = payload.get("required_version", "")
                log.warning("Gateway: TOS acceptance required (version=%s)", self._required_tos_version)
            elif code == "service_unavailable":
                self._retryable_error = True
                self._set_status("error")
                log.warning("Web Access is temporarily unavailable.")
            elif code == "installation_active":
                self._ownership_conflict = True
                self._set_status("active_elsewhere")
                log.warning("This installation is active on another computer.")
            elif code == "auth_failed":
                self._auth_failures += 1
                if self._auth_failures >= _AUTH_FAILED_MAX:
                    self._auth_rejected = True
                    self._set_status("error")
                    log.error(
                        "Relay rejected this installation's saved credentials %d times; "
                        "not retrying. Disconnect and reconnect from Settings, Celerp Connect.",
                        self._auth_failures,
                    )
                else:
                    log.debug("Gateway auth rejected (attempt %d of %d).",
                              self._auth_failures, _AUTH_FAILED_MAX)
            else:
                log.error("Gateway error %s: %s", code, payload.get("message"))

        elif msg_type == "ping":
            if self._ws:
                await self._send(self._ws, {"type": "pong", "id": msg.get("id", "")})

        elif msg_type == "subscription_updated":
            tier = payload.get("tier", "")
            status = payload.get("status", "")
            feature_flags = payload.get("feature_flags", {})
            log.info("Subscription updated: tier=%s status=%s", tier, status)
            if feature_flags:
                from celerp.gateway.state import set_feature_flags
                set_feature_flags(feature_flags)
                await self._persist_feature_flags(feature_flags)
            from celerp.gateway.state import set_subscription_state
            set_subscription_state(tier, status)

        elif msg_type == "http.request":
            await self._admit_proxy(payload)

        elif msg_type in ("http.request_start", "http.request_chunk", "http.request_end"):
            await self._request_part(msg_type, payload)

        elif msg_type == "http.stream_ack":
            if self._window is not None:
                await self._window.ack(payload.get("id", ""), payload.get("seq"))

        elif msg_type == "http.cancel":
            request_id = payload.get("id", "")
            task = self._inflight.get(request_id)
            if task is not None and not task.done():
                task.cancel()
            # A stream that already sent its end keeps credit until its last ack; the
            # relay's cancel is the other way that credit comes back.
            if self._window is not None:
                await self._window.release(request_id)

        elif msg_type == "shopify.webhook":
            self._spawn(self._handle_shopify_webhook(payload))

        elif msg_type == "woocommerce.webhook":
            self._spawn(self._handle_woocommerce_webhook(payload))

        elif msg_type in self._DELIVERIES:
            self._spawn(getattr(self, self._DELIVERIES[msg_type])(payload))

        elif msg_type == "commercial_updated":
            # The payload is the context itself (flat, like subscription_updated);
            # the same shared apply/persist seam as the hello_ack branch, so
            # validation and persistence live in one place (state.apply_commercial_context).
            from celerp.gateway.state import apply_commercial_context_async
            await apply_commercial_context_async(payload)

        else:
            log.debug("Unhandled gateway message type: %s", msg_type)

    async def _persist_feature_flags(self, feature_flags: dict) -> None:
        """Write feature_flags into Electron's celerp-config.json.

        Best-effort: only works inside Electron where CELERP_DATA_DIR is set; a
        no-op in dev/server mode. Delegates to the shared atomic, 0600-forcing
        writer so the co-resident secrets are never broadened.
        """
        merge_packaged_config({"feature_flags": feature_flags})

    async def _handle_shopify_webhook(self, payload: dict) -> None:
        """A Shopify webhook the relay forwarded. Trigger a targeted incremental
        sync for the affected entity on every Shopify-connected company whose store
        matches the webhook's shop (idempotency keys dedupe against the reconcile pass)."""
        topic = payload.get("topic", "")
        shop = payload.get("shop", "")
        data = payload.get("data") or {}
        try:
            import sqlalchemy as sa

            from celerp.connectors.shopify import shop_key
            from celerp.connectors.webhooks import WebhookEvent, handle_webhook
            from celerp.db import get_session_ctx
            from celerp.models.connector_config import ConnectorConfig

            async with get_session_ctx() as session:
                rows = await session.execute(
                    sa.select(ConnectorConfig.company_id).where(
                        ConnectorConfig.connector == "shopify"
                    )
                )
                configs = rows.all()

            event = WebhookEvent(platform="shopify", topic=topic, payload=data)
            want = shop_key(shop)
            for (company_id,) in configs:
                # Guard against a misrouted/stale delivery: only sync when the webhook's
                # shop matches this instance's connected store. (Companies on an instance
                # share one instance-level Shopify token, so this matches on the store,
                # not a specific company: per-company store routing isn't modelled.)
                await handle_webhook(
                    event,
                    company_id,
                    store_matches=lambda handle: not want or shop_key(handle) == want,
                )
        except Exception as exc:
            log.warning("shopify webhook handling failed (topic=%s): %s", topic, exc)

    async def _handle_woocommerce_webhook(self, payload: dict) -> None:
        """A WooCommerce webhook the relay forwarded. The per-install signing
        secret lives here, so the signature is verified locally before a targeted
        sync runs (a forged delivery verifies against no secret and is ignored)."""
        topic = payload.get("topic", "")
        try:
            from celerp.connectors.webhooks import dispatch_woocommerce_webhook

            raw = base64.b64decode(payload.get("body_b64") or "")
            signature = payload.get("signature", "")
            await dispatch_woocommerce_webhook(raw, signature, topic)
        except Exception as exc:
            log.warning("woocommerce webhook handling failed (topic=%s): %s", topic, exc)

    async def _handle_invoice_payment(self, payload: dict) -> None:
        """Record a delivered invoice payment and acknowledge it once recorded."""
        from celerp.services.payments import receive_payment
        await self._receive_delivery("invoice.payment", receive_payment, payload)

    async def _handle_invoice_fees(self, payload: dict) -> None:
        """Record actual payment fee adjustments using the invoice's existing books."""
        from celerp.services.payments import receive_fees
        await self._receive_delivery("invoice.fees", receive_fees, payload)

    async def _handle_invoice_dispute(self, payload: dict) -> None:
        """Record a delivered step of a card dispute on the payment it disputes and
        acknowledge it once recorded."""
        from celerp.services.payments import receive_dispute
        await self._receive_delivery("invoice.dispute", receive_dispute, payload)

    async def _handle_invoice_refund(self, payload: dict) -> None:
        """Record a delivered change to a refund of an invoice payment and acknowledge
        it once recorded."""
        from celerp.services.payments import receive_refund
        await self._receive_delivery("invoice.refund", receive_refund, payload)

    async def _handle_invoice_payment_release(self, payload: dict) -> None:
        """Record that a delivered invoice payment is no longer linked to Stripe and
        acknowledge it once recorded."""
        from celerp.services.payments import receive_release
        await self._receive_delivery("invoice.payment_release", receive_release, payload)

    async def _handle_collection_attempt(self, payload: dict) -> None:
        """Record what became of an automatic collection attempt and acknowledge it once recorded."""
        from celerp.services.collection import receive_attempt
        await self._receive_delivery("collection.attempt", receive_attempt, payload)

    async def _handle_collection_binding(self, payload: dict) -> None:
        """Record a payer's card on file for automatic collection and acknowledge it once recorded."""
        from celerp.services.collection import receive_binding
        await self._receive_delivery("collection.binding", receive_binding, payload)

    async def _handle_shopify_compliance(self, payload: dict) -> None:
        """Handle a Shopify privacy request and acknowledge it once handled."""
        from celerp.connectors.shopify_compliance import receive_compliance
        await self._receive_delivery("shopify.compliance", receive_compliance, payload)

    async def _receive_delivery(self, kind: str, receive, payload: dict) -> None:
        """Hand a Celerp Connect delivery to *receive*; acknowledge it once *receive*
        reports it recorded, so an unrecorded delivery is delivered again. The
        acknowledgement names the revision recorded, 0 for a delivery that carries none (as
        first queued), so a delivery rewritten after this one was sent (a payment's newer
        allocation) is still sent."""
        delivery_id = payload.get("delivery_id")
        entity_id = payload.get("entity_id")
        ack = {"delivery_id": delivery_id, "delivery_revision": payload.get("delivery_revision", 0)}
        try:
            if await receive(payload) and delivery_id and self._ws is not None:
                await self._send(self._ws, {
                    "type": "event.ack",
                    "id": str(uuid.uuid4()),
                    "payload": ack,
                })
        except Exception as exc:
            log.warning("%s handling failed (entity=%s): %s", kind, entity_id, exc)

    def _get_http_transport(self) -> _SharedProxyTransport:
        """Return the one shared bounded transport that every per-request proxy client
        drives, building it lazily on first use. The bounded connection pool caps how
        many concurrent requests the gateway can drive into the local app, so a burst
        of relayed requests can no longer open an unbounded number of pools. The
        per-request AsyncClient wrapper carries the timeout (the fixed cap, tightened
        further by a per-request timeout_ms)."""
        if self._http_transport is None:
            self._http_transport = _SharedProxyTransport(
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=8),
            )
        return self._http_transport

    async def _close_http_transport(self) -> None:
        """Shut the shared transport's pool down if one was built. Safe to call when
        none was; nulling first makes a second close() a no-op, so the pool is torn
        down exactly once."""
        transport = self._http_transport
        self._http_transport = None
        if transport is not None:
            try:
                await transport.shutdown_pool()
            except Exception:
                pass

    @staticmethod
    def _policy_path(raw_path: Any) -> str | None:
        """Return the canonical local route a relay-supplied path resolves to.

        httpx removes dot segments ('/x/../settings' -> '/settings') before it puts
        the request on the wire, the local ASGI server then splits the target on the
        first '?', percent-decodes the path once, and routes on the result; a browser
        never sends a fragment. Classification and the local-only guard must run on
        that same canonical value, not the raw wire string, or an encoded
        ('/settings/company/%72eset'), dot-segment ('/x/../settings/company/reset'),
        or fragmented ('/settings/company/reset#x') variant would slip past a raw
        match yet still route to the blocked handler locally. The canonical path is
        derived from httpx itself so it can never diverge from what httpx transmits.
        Returns None for any path that cannot address a local route (non-string,
        non-absolute, carrying a fragment or control character, or not decodable);
        the caller refuses those with a neutral 400.
        """
        if not isinstance(raw_path, str) or not raw_path.startswith("/"):
            return None
        if "#" in raw_path or any(ord(c) < 0x20 or ord(c) == 0x7f for c in raw_path):
            return None
        path_part = raw_path.split("?", 1)[0]
        try:
            transmitted = httpx.URL("http://127.0.0.1" + path_part).raw_path.split(b"?", 1)[0]
            decoded = unquote(transmitted.decode("ascii"), errors="strict")
        except (UnicodeDecodeError, ValueError, httpx.InvalidURL):
            return None
        if not decoded.startswith("/"):
            return None
        if "#" in decoded or any(ord(c) < 0x20 or ord(c) == 0x7f for c in decoded):
            return None
        return decoded

    async def _admit_proxy(self, payload: dict) -> None:
        """Start a proxied request, or refuse it while a transport handoff drains."""
        if self._proxy_draining is not None:
            await self._send_status(payload.get("id", ""), 503, headers=[["retry-after", "1"]])
        else:
            self._spawn_proxy(payload)

    async def _request_part(self, kind: str, payload: dict) -> None:
        """Put back together a request body the relay sends in chunks: a start (the
        request without its body, plus the body's length), chunks in order, and an
        end naming how many. Only a whole body that matches its length reaches the
        local app; anything else is answered 400 and never forwarded."""
        request_id = payload.get("id", "")
        if kind == "http.request_start":
            length = payload.get("length")
            if type(length) is not int or length < 0:
                await self._send_status(request_id, 400, b"Invalid request body")
                return
            self._partial_requests[request_id] = {"request": payload, "parts": [], "size": 0}
            return
        part = self._partial_requests.get(request_id)
        if part is None:
            return
        whole = kind == "http.request_end"
        try:
            data = b"" if whole else base64.b64decode(payload.get("b64") or "", validate=True)
        except (ValueError, TypeError):
            data = None
        length = part["request"]["length"]
        if whole:
            intact = payload.get("chunks") == len(part["parts"]) and part["size"] == length
        else:
            intact = (data is not None and payload.get("seq") == len(part["parts"])
                      and part["size"] + len(data) <= length)
        if not intact:
            del self._partial_requests[request_id]
            await self._send_status(request_id, 400, b"Invalid request body")
            return
        if not whole:
            part["parts"].append(data)
            part["size"] += len(data)
            return
        del self._partial_requests[request_id]
        request = {k: v for k, v in part["request"].items() if k != "length"}
        request["body_b64"] = base64.b64encode(b"".join(part["parts"])).decode()
        await self._admit_proxy(request)

    async def _send_status(self, request_id: str, status: int, text: bytes = b"",
                           headers: list | None = None) -> None:
        """Answer a proxied request with a fixed status and a short plain body."""
        await self._send(self._ws, {
            "type": "http.response",
            "payload": {
                "id": request_id,
                "status": status,
                "headers": headers if headers is not None else [["content-type", "text/plain"]],
                "body_b64": base64.b64encode(text).decode(),
            },
        })

    async def _handle_proxy_request(self, payload: dict) -> None:
        """Handle a proxied HTTP request from the relay.

        Forwards the request to the local UI server and sends the response
        back over the WS connection.

        SSE/streaming paths are not proxiable (the WS protocol is
        request/response, not streaming). They receive an empty 200 response
        so the browser doesn't error; real-time updates only work on direct
        local access.

        On a chunked tunnel (stream=1 and a granted window) a body above the
        relay's chunk size streams back in chunks, read from the local app only as
        the window allows, and a HEAD answers with its start and an empty end.
        """
        # Activity stamp for the reaper's grace window: any proxied request counts.
        self._last_request_monotonic = time.monotonic()
        self._proxied_count += 1
        # The generation this request belongs to: if the socket is rebuilt before the
        # response is ready, self._generation advances past this and the response is
        # dropped rather than sent on a connection that never issued the request.
        generation = self._generation

        request_id = payload.get("id", "")
        method = payload.get("method", "GET")
        raw_path = payload.get("path")
        query = payload.get("query", "")
        headers = payload.get("headers", {})
        body_b64 = payload.get("body_b64", "")
        # Additive per-request deadline: a numeric timeout_ms bounds this request below
        # the fixed cap so a single slow local handler can't pin a relay slot for 180s.
        # Absent or non-numeric leaves the default cap in force.
        timeout_ms = payload.get("timeout_ms")
        deadline_s: float | None = None
        if isinstance(timeout_ms, (int, float)) and not isinstance(timeout_ms, bool) and timeout_ms > 0:
            deadline_s = timeout_ms / 1000.0

        # Validate the relay-supplied path before decoding the body or any
        # classification, port selection, or local forwarding. Classification and
        # the local-only guard run on the CANONICAL path the local server would
        # route to (percent-decoded once, fragment stripped), so an encoded or
        # fragmented variant of a blocked route cannot slip past a raw string
        # match. A path that cannot address a local route is refused with a neutral
        # 400 that echoes nothing back to the caller.
        policy_path = self._policy_path(raw_path)
        if policy_path is None:
            await self._send_status(request_id, 400, b"Invalid request path")
            return

        # Decode the body only after the path is known good. A malformed base64
        # payload is contained with a neutral 400 rather than raising. validate=True
        # rejects non-alphabet characters outright: the permissive default silently
        # drops them, turning a malformed relay payload into a different request body
        # instead of the intended containment.
        try:
            body = base64.b64decode(body_b64, validate=True) if body_b64 else None
        except (ValueError, TypeError):
            await self._send_status(request_id, 400, b"Invalid request body")
            return

        # SSE / long-poll paths cannot be proxied over the WS request/response
        # protocol. Answer with an immediate stub carrying a long retry: directive
        # so the browser's EventSource backs off instead of reconnecting in a tight
        # loop; real-time updates only work on direct local access. Mirrors the
        # relay's own SSE suppression stub.
        _streaming_paths = ("/events/stream",)
        if any(policy_path == p or policy_path.startswith(p + "/") for p in _streaming_paths):
            await self._send(self._ws, {
                "type": "http.response",
                "payload": {
                    "id": request_id,
                    "status": 200,
                    "headers": [["content-type", "text/event-stream"], ["cache-control", "no-cache"]],
                    "body_b64": base64.b64encode(
                        b"retry: 3600000\n: sse not supported over relay\n\n"
                    ).decode(),
                },
            })
            return

        # Never proxy a remote request to destructive local-only operations. Remote access
        # serves the normal authenticated UI, but a company reset must require genuine local origin so
        # a compromised broker (even replaying a captured session) cannot trigger it. Account
        # setup is intentionally NOT blocked here - a headless cloud instance is provisioned
        # through this same proxy, so blocking it would break cloud onboarding.
        _local_only_paths = ("/settings/company/reset",)
        if any(policy_path == p or policy_path.startswith(p + "/") for p in _local_only_paths):
            await self._send(self._ws, {
                "type": "http.response",
                "payload": {
                    "id": request_id,
                    "status": 403,
                    "headers": [["content-type", "application/json"]],
                    "body_b64": base64.b64encode(
                        b'{"detail":"This action must be performed on the local machine."}'
                    ).decode(),
                },
            })
            return

        # Port is chosen from the canonical path (an encoded variant must map to
        # the same local app), but the original path is forwarded verbatim so the
        # local server performs its own decoding.
        authorization = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        port = self._local_port_for(policy_path, method, str(authorization))
        # Every proxied visitor reaches the local server from loopback, so the gateway names
        # them in the caller header by the address the relay saw, which the relay sets in the
        # visitor header after dropping any copy the visitor sent. It passes that on only when
        # it is one valid address; a visitor without one is still marked as a Connect visitor,
        # never the person at this computer. Any forwarding, caller, visitor or Connect header
        # the visitor sent is dropped: the forwarding address the relay copies names an edge
        # server or whatever the visitor typed.
        from celerp.services.auth import CALLER_HEADER, CONNECT_HEADER, VISITOR_HEADER, visitor_address

        visitor = [v for k, v in headers.items() if k.lower() == VISITOR_HEADER.lower()]
        dropped = {"x-forwarded-for", CALLER_HEADER.lower(), CONNECT_HEADER.lower(), VISITOR_HEADER.lower()}
        headers = {k: v for k, v in headers.items() if k.lower() not in dropped}
        headers[CONNECT_HEADER] = "1"
        if len(visitor) == 1 and (address := visitor_address(visitor[0])):
            headers[CALLER_HEADER] = address

        url = f"http://127.0.0.1:{port}{raw_path}"
        if query:
            url = f"{url}?{query}"

        window = self._window if payload.get("stream") == 1 else None
        async with contextlib.AsyncExitStack() as stack:
            try:
                # A fresh client per request over the shared bounded transport: the
                # wrapper's cookie jar exists only for this one request and is discarded
                # on block exit, so no auth state carries between visitors, while the
                # transport's pool stays shared and bounded. follow_redirects=False is
                # explicit so the local app's redirect and cookies go back to the real
                # browser rather than being followed internally. Opened inside the try so
                # any construction error routes to the except Exception -> 502 below.
                client = await stack.enter_async_context(httpx.AsyncClient(
                    transport=self._get_http_transport(),
                    timeout=180.0,
                    follow_redirects=False,
                ))
                fetch = self._fetch_local(client, client.build_request(
                    method=method, url=url, headers=headers, content=body), window)
                # asyncio.wait_for, not asyncio.timeout: the latter is 3.11+, and this package
                # supports Python >=3.10 where it does not exist. wait_for cancels the request and
                # raises TimeoutError on the deadline, which the handler below turns into an error
                # response.
                resp, length = await (asyncio.wait_for(fetch, deadline_s) if deadline_s is not None
                                      else fetch)
                stack.push_async_callback(resp.aclose)
            except asyncio.CancelledError:
                # http.cancel aborted this request: emit nothing and let the cancellation
                # propagate so the task is recorded cancelled.
                self._cancelled_count += 1
                raise
            except TimeoutError:
                # The per-request deadline elapsed before the local handler answered. Surface
                # it as an error response instead of hanging to the fixed cap.
                self._timeout_count += 1
                log.warning("Proxy request timed out after %sms for %s %s", timeout_ms, method, raw_path)
                if generation == self._generation:
                    await self._send_status(request_id, 504, b"Local app timed out")
                else:
                    self._stale_dropped_count += 1
                return
            except Exception as exc:
                log.warning("Proxy request failed for %s %s: %s", method, raw_path, exc)
                if generation == self._generation:
                    await self._send_status(
                        request_id, 502, f"Local app error: {type(exc).__name__}: {exc}".encode())
                else:
                    self._stale_dropped_count += 1
                return

            # The socket that carried this request may have been rebuilt while it was in
            # flight. A response from a superseded generation belongs to a connection the
            # relay no longer has; sending it on the new socket would answer the wrong
            # request, so it is dropped.
            if generation != self._generation:
                self._stale_dropped_count += 1
                return
            await self._reply(request_id, method, resp, length, window, generation)

    @staticmethod
    async def _fetch_local(client: httpx.AsyncClient, request: httpx.Request,
                           window: _Window | None) -> tuple[httpx.Response, int | None]:
        """Send the request to the local app. A response that will stream (a chunked
        tunnel, a declared length, and a HEAD or a body above one chunk) comes back
        open with that length; any other is read whole here, length None."""
        resp = await client.send(request, stream=True)
        try:
            length = _declared_length(resp)
            if window is not None and length is not None and (
                    request.method == "HEAD" or length > window.chunk_bytes):
                return resp, length
            await resp.aread()
            return resp, None
        except BaseException:
            await resp.aclose()
            raise

    async def _reply(self, request_id: str, method: str, resp: httpx.Response,
                     length: int | None, window: _Window | None, generation: int) -> None:
        """Send the local app's response back: one http.response when it fits one
        chunk or the tunnel is not chunked, else response_start, the chunks in order
        under the connection's window, and response_end (response_abort when the
        local body fails or differs from its length)."""
        # Serialize as an ORDERED LIST of pairs (not a dict): a response can carry several
        # Set-Cookie headers (login/refresh emit access_token + refresh_token), and a dict would
        # collapse them into one comma-joined value the browser can't parse, so the refresh
        # cookie never reaches the browser and the session dies at the access token's hard cap.
        # multi_items() keeps each header separate.
        resp_headers = [[k, v] for k, v in resp.headers.multi_items()
                        if k.lower() not in _RESPONSE_SKIP]
        if length is None:
            content = resp.content
            if window is None or len(content) <= window.chunk_bytes:
                await self._send(self._ws, {
                    "type": "http.response",
                    "payload": {
                        "id": request_id,
                        "status": resp.status_code,
                        "headers": resp_headers,
                        "body_b64": base64.b64encode(content).decode() if content else "",
                    },
                })
                return
            length = len(content)
            pieces = _pieces(content, window.chunk_bytes)
        else:
            pieces = None if method == "HEAD" else resp.aiter_raw(window.chunk_bytes)
        await self._send(self._ws, {"type": "http.response_start", "payload": {
            "id": request_id, "status": resp.status_code, "headers": resp_headers, "length": length}})
        if pieces is None:
            # A HEAD has no chunks; its end still closes the request at the relay.
            await self._send(self._ws, {"type": "http.response_end", "payload": {
                "id": request_id, "chunks": 0}})
            return
        seq = sent = 0
        try:
            async for piece in pieces:
                sent += len(piece)
                if sent > length:
                    raise ValueError("body longer than its declared length")
                await window.reserve(request_id, seq)
                if generation != self._generation:
                    return
                await self._send(self._ws, {"type": "http.response_chunk", "payload": {
                    "id": request_id, "seq": seq, "b64": base64.b64encode(piece).decode()}})
                seq += 1
            if sent != length:
                raise ValueError("body shorter than its declared length")
        except Exception as exc:
            log.warning("Proxy stream aborted for %s: %s", request_id, exc)
            await window.release(request_id)
            await self._send(self._ws, {"type": "http.response_abort", "payload": {
                "id": request_id, "reason": "read"}})
            return
        except BaseException:
            await window.release(request_id)
            raise
        await window.finish(request_id)
        await self._send(self._ws, {"type": "http.response_end", "payload": {
            "id": request_id, "chunks": seq}})

    async def send_message(self, msg_type: str, **payload) -> None:
        """Send a JSON message over the active WS connection.

        Raises RuntimeError if not connected.
        """
        if self._ws is None:
            raise RuntimeError("Not connected to gateway")
        await self._send(self._ws, {"type": msg_type, "id": str(uuid.uuid4()), **payload})

    @staticmethod
    async def _send(ws, message: dict) -> None:
        # Bound the send: a websocket send awaits until the frame is handed to the transport, and a
        # stalled or backpressured peer would otherwise block it forever, pinning the proxy task and
        # its relay slot. On the deadline the send is cancelled and TimeoutError surfaces to the
        # caller, which lets the wedged socket be torn down and rebuilt. asyncio.wait_for, not
        # asyncio.timeout: the latter is 3.11+ and this package supports Python >=3.10.
        await asyncio.wait_for(ws.send(json.dumps(message)), _SEND_DEADLINE)


# Module-level singleton — set by main.py lifespan
_client: GatewayClient | None = None


def get_client() -> GatewayClient | None:
    return _client


def set_client(client: GatewayClient | None) -> None:
    global _client
    _client = client
