# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Rate-limited HTTP client for connector API calls."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from celerp.connectors.execution import before_remote_call

log = logging.getLogger(__name__)

_DEFAULT_MAX_RETRIES = 3
_DEFAULT_BACKOFF_BASE = 2.0
_ERROR_TEXT_LIMIT = 300


def raise_for_store_status(resp: httpx.Response, store_reason: Callable[[object], str | None]) -> None:
    """Raise for a failed store reply, keeping the store's own reason (``store_reason``
    of the parsed body, trimmed) so the person sees why it refused. Credentials travel
    only in headers and never appear here."""
    if resp.is_success:
        return
    try:
        body = resp.json()
    except ValueError:
        body = None
    text = f"HTTP {resp.status_code} {store_reason(body) or resp.reason_phrase or 'error'}"
    if len(text) > _ERROR_TEXT_LIMIT:
        text = text[:_ERROR_TEXT_LIMIT - 1] + "…"
    raise httpx.HTTPStatusError(text, request=resp.request, response=resp)


class RequestRefused(ValueError):
    """A store's answer that it does not accept what was asked of it, sent as a success."""


def is_request_refused(exc: Exception) -> bool:
    """Whether the service did not accept this one request, as against a sign-in, a pace, a
    server or a network that would fail any request."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.is_client_error and exc.response.status_code not in (401, 403, 408, 429)
    return isinstance(exc, RequestRefused)


class RateLimitedClient:
    """httpx.AsyncClient wrapper with automatic backoff and retry."""

    def __init__(
        self,
        timeout: float = 30.0,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        backoff_base: float = _DEFAULT_BACKOFF_BASE,
        before_request: Callable[[str], Awaitable[None]] | None = None,
        public_only: bool = False,
        require_execution: bool = False,
    ) -> None:
        transport = None
        if public_only:
            from celerp.services.outbound_url import public_async_transport
            transport = public_async_transport()
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._before_request = before_request
        self._require_execution = require_execution

    async def __aenter__(self) -> "RateLimitedClient":
        return self

    async def __aexit__(self, *args) -> None:
        await self._client.aclose()

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("GET", url, **kwargs)

    async def post(self, url: str, *, reads: bool = False, **kwargs) -> httpx.Response:
        """A POST; ``reads`` marks one that only reads (a GraphQL query), which is retried
        and allowed outside an execution as a GET is."""
        return await self._request("POST", url, reads=reads, **kwargs)

    async def put(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("PUT", url, **kwargs)

    async def delete(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("DELETE", url, **kwargs)

    # Transient transport failures (flaky network, mid-pagination drops) — retried
    # with the same backoff as 429/503 rather than aborting the whole sync page.
    _RETRY_EXC = (
        httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout,
        httpx.PoolTimeout, httpx.RemoteProtocolError,
    )

    # Statuses worth retrying. A GET also retries a gateway failure (502/504),
    # which a relay in front of the platform returns for a transport error.
    _RETRY_STATUS = (429, 503)
    _GET_RETRY_STATUS = (429, 502, 503, 504)

    async def _request(self, method: str, url: str, *, reads: bool = False, **kwargs) -> httpx.Response:
        reads = reads or method.upper() == "GET"
        retryable = reads or method.upper() != "POST"
        retry_status = self._GET_RETRY_STATUS if reads else self._RETRY_STATUS
        for attempt in range(self._max_retries + 1):
            before_remote_call(method, require_execution=self._require_execution, reads=reads)
            if self._before_request is not None:
                await self._before_request(url)
            try:
                resp = await self._client.request(method, url, **kwargs)
            except self._RETRY_EXC as exc:
                if not retryable or attempt == self._max_retries:
                    raise
                delay = self._backoff_base ** attempt
                log.info("Transport error (%s), retry %d/%d in %.1fs",
                         type(exc).__name__, attempt + 1, self._max_retries, delay)
                await asyncio.sleep(delay)
                continue
            if resp.status_code not in retry_status or not retryable:
                return resp
            if attempt == self._max_retries:
                return resp  # Return the last retryable status, let caller handle
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = float(retry_after)
                except ValueError:
                    delay = self._backoff_base ** attempt
            else:
                delay = self._backoff_base ** attempt
            log.info("Retryable status (%d), retry %d/%d in %.1fs", resp.status_code, attempt + 1, self._max_retries, delay)
            await asyncio.sleep(delay)
        return resp  # unreachable but satisfies type checker
