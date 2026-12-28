"""Shared HTTP plumbing: httpx clients, polite rate limiting, exponential backoff, optional proxy per host."""

from __future__ import annotations

import asyncio
import contextvars
import importlib.metadata
import logging
import random
import time
from collections import deque

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)


def _patch_httpcore_tunnel_leak() -> None:
    """Keep an aborted CONNECT tunnel from occupying a pool slot forever (httpcore 1.0.9).

    `AsyncTunnelHTTPConnection` replaces `self._connection` only after the proxy answers CONNECT and the TLS
    handshake succeeds. When CONNECT or `start_tls` fails, times out or is cancelled (a tap moving on, a
    `wait_for` deadline), the old `AsyncHTTPConnection` stays in the pool in the ACTIVE state: `is_closed()`,
    `is_idle()` and `is_available()` are all false, so the pool never frees its slot. After `max_connections`
    such failures every request on that pool fails with `PoolTimeout` (30 s each) - the hung «Загрузка…».
    Close the half-built connection before re-raising, so `is_closed()` lets the pool drop it and free the slot.
    """
    if importlib.metadata.version("httpcore") != "1.0.9":
        return  # the workaround is written against the locked 1.0.9 internals
    from httpcore._async.http_proxy import AsyncTunnelHTTPConnection, merge_headers

    if getattr(AsyncTunnelHTTPConnection, "_hm_tunnel_cleanup", False):
        return
    if not all(hasattr(AsyncTunnelHTTPConnection, name) for name in ("handle_async_request", "aclose", "info")):
        return  # unknown internals: better no patch than a wrong one

    from httpcore._async.http11 import AsyncHTTP11Connection
    from httpcore._exceptions import ProxyError
    from httpcore._models import URL, Request, Response
    from httpcore._ssl import default_ssl_context
    from httpcore._synchronization import AsyncShieldCancellation
    from httpcore._trace import Trace

    async def handle_async_request(self, request: Request) -> Response:
        timeouts = request.extensions.get("timeout", {})
        timeout = timeouts.get("connect", None)

        async with self._connect_lock:
            if not self._connected:
                try:
                    target = b"%b:%d" % (self._remote_origin.host, self._remote_origin.port)
                    connect_url = URL(
                        scheme=self._proxy_origin.scheme,
                        host=self._proxy_origin.host,
                        port=self._proxy_origin.port,
                        target=target,
                    )
                    connect_headers = merge_headers(
                        [(b"Host", target), (b"Accept", b"*/*")], self._proxy_headers
                    )
                    connect_request = Request(
                        method=b"CONNECT",
                        url=connect_url,
                        headers=connect_headers,
                        extensions=request.extensions,
                    )
                    connect_response = await self._connection.handle_async_request(connect_request)
                    if connect_response.status < 200 or connect_response.status > 299:
                        reason_bytes = connect_response.extensions.get("reason_phrase", b"")
                        reason_str = reason_bytes.decode("ascii", errors="ignore")
                        raise ProxyError("%d %s" % (connect_response.status, reason_str))
                    stream = connect_response.extensions["network_stream"]

                    ssl_context = default_ssl_context() if self._ssl_context is None else self._ssl_context
                    alpn_protocols = ["http/1.1", "h2"] if self._http2 else ["http/1.1"]
                    ssl_context.set_alpn_protocols(alpn_protocols)
                    kwargs = {
                        "ssl_context": ssl_context,
                        "server_hostname": self._remote_origin.host.decode("ascii"),
                        "timeout": timeout,
                    }
                    async with Trace("start_tls", log, request, kwargs) as trace:
                        stream = await stream.start_tls(**kwargs)
                        trace.return_value = stream

                    ssl_object = stream.get_extra_info("ssl_object")
                    http2_negotiated = (
                        ssl_object is not None and ssl_object.selected_alpn_protocol() == "h2"
                    )
                    if http2_negotiated or (self._http2 and not self._http1):
                        from httpcore._async.http2 import AsyncHTTP2Connection

                        self._connection = AsyncHTTP2Connection(
                            origin=self._remote_origin,
                            stream=stream,
                            keepalive_expiry=self._keepalive_expiry,
                        )
                    else:
                        self._connection = AsyncHTTP11Connection(
                            origin=self._remote_origin,
                            stream=stream,
                            keepalive_expiry=self._keepalive_expiry,
                        )
                    self._connected = True
                except BaseException:
                    # The old connection holds the CONNECT response and is ACTIVE in the pool: close it so
                    # `AsyncConnectionPool` sees `is_closed()` and removes it, instead of keeping the slot forever.
                    with AsyncShieldCancellation():
                        try:
                            await self._connection.aclose()
                        except BaseException:
                            pass
                    raise
        return await self._connection.handle_async_request(request)

    AsyncTunnelHTTPConnection.handle_async_request = handle_async_request
    AsyncTunnelHTTPConnection._hm_tunnel_cleanup = True


_patch_httpcore_tunnel_leak()

DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Mobile Safari/537.36"
)
RETRY_STATUSES = {403, 408, 425, 429, 500, 502, 503, 504}


class Priority:
    """Whether the current job runs in the background (prefetching what the user may tap). Mutable: a background
    job that a user request joins (`foreground()`) goes first from then on."""

    __slots__ = ("background",)

    def __init__(self, background: bool = False):
        self.background = background

    def foreground(self) -> None:
        self.background = False


_priority: contextvars.ContextVar[Priority | None] = contextvars.ContextVar("hm_priority", default=None)


def in_background() -> bool:
    p = _priority.get()
    return p is not None and p.background


def priority_context(p: Priority) -> contextvars.Context:
    """A copy of the current context running with priority `p` (for `asyncio.create_task(..., context=...)`)."""
    ctx = contextvars.copy_context()
    ctx.run(_priority.set, p)
    return ctx


class RateLimiter:
    """At most `rate` requests per second (minimum interval between request starts). Background callers
    (`in_background()`) take a slot only while no foreground caller waits: taps and downloads go first."""

    def __init__(self, rate_per_sec: float):
        self.interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0
        self._lock = asyncio.Lock()
        self._next = 0.0
        self._urgent = 0  # foreground callers waiting
        self._calm = asyncio.Event()  # set while no foreground caller waits
        self._calm.set()

    async def wait(self) -> None:
        if not self.interval:
            return
        while in_background():
            if not self._calm.is_set():
                try:  # re-checked now and then: the job may have become foreground meanwhile
                    await asyncio.wait_for(self._calm.wait(), self.interval)
                except TimeoutError:
                    pass
                continue
            async with self._lock:
                now = time.monotonic()
                if self._urgent:
                    continue
                if self._next <= now:
                    self._next = now + self.interval
                    return
                delay = self._next - now
            await asyncio.sleep(delay)  # outside the lock: a foreground caller may take this slot
        self._urgent += 1
        self._calm.clear()
        try:
            async with self._lock:
                now = time.monotonic()
                if self._next > now:
                    await asyncio.sleep(self._next - now)
                    now = time.monotonic()
                self._next = now + self.interval
        finally:
            self._urgent -= 1
            if not self._urgent:
                self._calm.set()


class PrioritySemaphore:
    """asyncio.Semaphore whose background holders (`in_background()`) leave `reserve` slots free and wait while
    a foreground caller waits."""

    def __init__(self, value: int, reserve: int = 1):
        self.value = value
        self.reserve = min(reserve, value - 1)
        self._held = 0
        self._urgent = 0
        self._cond = asyncio.Condition()

    async def __aenter__(self) -> None:
        async with self._cond:
            if in_background():
                await self._cond.wait_for(
                    lambda: not in_background() and self._held < self.value
                    or not self._urgent and self._held < self.value - self.reserve
                )
            else:
                self._urgent += 1
                try:
                    await self._cond.wait_for(lambda: self._held < self.value)
                finally:
                    self._urgent -= 1
            self._held += 1

    async def __aexit__(self, *exc: object) -> None:
        async with self._cond:
            self._held -= 1
            self._cond.notify_all()

    async def kick(self) -> None:
        """Waiters look again: a job waiting for a slot was lifted to the foreground (`Priority.foreground()`)."""
        async with self._cond:
            self._cond.notify_all()


class WindowLimiter:
    """At most `requests` per sliding window of `per_seconds` (Deezer: ~50 per 5 s)."""

    def __init__(self, requests: int, per_seconds: float):
        self.requests = requests
        self.per = per_seconds
        self._times: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._times and now - self._times[0] >= self.per:
                    self._times.popleft()
                if len(self._times) < self.requests:
                    self._times.append(now)
                    return
                await asyncio.sleep(self.per - (now - self._times[0]) + 0.01)


def proxy_for_domains(*domains: str) -> str | None:
    """Select a proxy for an extractor that uses one route for an entire service."""
    s = get_settings()
    if "*" in s.proxy_hosts:
        return s.outbound_proxy or None
    for host in s.proxy_hosts:
        host = host.removeprefix("*").lstrip(".")
        if any(host == domain or host.endswith(f".{domain}") for domain in domains):
            return s.outbound_proxy or None
    return None


def make_client(
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
    proxy_hosts: set[str] | None = None,
    http2: bool = True,
) -> httpx.AsyncClient:
    """Proxy configured host trees; a wildcard alone selects the proxy for every request."""
    s = get_settings()
    mounts: dict[str, httpx.AsyncHTTPTransport] = {}
    hosts = proxy_hosts if proxy_hosts is not None else s.proxy_hosts
    if s.outbound_proxy and hosts:
        transport = httpx.AsyncHTTPTransport(proxy=s.outbound_proxy, http2=http2)
        for h in hosts:
            pattern = h if h.startswith("*") else f"*{h}"
            mounts[f"all://{pattern}"] = transport
    h = {"User-Agent": DEFAULT_UA}
    h.update(headers or {})
    return httpx.AsyncClient(
        headers=h,
        timeout=httpx.Timeout(timeout, connect=15),
        follow_redirects=True,
        http2=http2,
        # Env mounts for specific schemes or NO_PROXY can outrank a catch-all mount.
        trust_env=not (s.outbound_proxy and "*" in hosts),
        mounts=mounts or None,
    )


async def request_with_backoff(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    limiter: RateLimiter | WindowLimiter | None = None,
    retries: int = 4,
    base_delay: float = 1.5,
    retry_statuses: set[int] = RETRY_STATUSES,
    **kwargs,
) -> httpx.Response:
    """Send a request; on 403/429/5xx or network errors retry with exponential backoff + jitter.

    Returns the last response (caller checks status) or raises the last network error.
    """
    last_exc: Exception | None = None
    resp: httpx.Response | None = None
    for attempt in range(retries + 1):
        if limiter:
            await limiter.wait()
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code not in retry_statuses:
                return resp
            retry_after = resp.headers.get("retry-after")
            delay = float(retry_after) if retry_after and retry_after.isdigit() else base_delay * 2**attempt
            log.warning("http %s %s -> %s, retry in %.1fs", method, url, resp.status_code, delay)
        except (httpx.TransportError, httpx.TimeoutException) as e:
            last_exc = e
            delay = base_delay * 2**attempt
            log.warning("http %s %s failed: %r, retry in %.1fs", method, url, e, delay)
        if attempt < retries:
            await asyncio.sleep(delay + random.uniform(0, 0.5))
    if resp is not None:
        return resp
    assert last_exc is not None
    raise last_exc
