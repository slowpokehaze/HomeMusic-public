import asyncio
import contextlib
from types import SimpleNamespace

import httpcore
import httpx
import respx

from app import net


@respx.mock
async def test_proxy_mount_matches_domain_and_subdomains_only(monkeypatch):
    monkeypatch.setattr(net, "get_settings", lambda: SimpleNamespace(
        outbound_proxy="http://proxy.test:3128", proxy_hosts={"sndcdn.com"}))
    proxy = httpx.MockTransport(lambda request: httpx.Response(200, text="proxy"))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: proxy)
    unrelated = respx.get("https://notsndcdn.com/").respond(200, text="direct")
    async with net.make_client() as client:
        assert (await client.get("https://sndcdn.com/")).text == "proxy"
        assert (await client.get("https://cf-media.sndcdn.com/")).text == "proxy"
        assert (await client.get("https://notsndcdn.com/")).text == "direct"
    assert unrelated.call_count == 1


# --- the CONNECT-tunnel leak fix --------------------------------------------------------------------------------
# app.net patches httpcore 1.0.9's AsyncTunnelHTTPConnection at import: a CONNECT/TLS attempt that fails, times out
# or is cancelled used to leave the underlying proxy connection ACTIVE in the pool forever, and after
# `max_connections` failures every request died with PoolTimeout (30 s each) — the hung «Загрузка…».

CONNECT_OK = b"HTTP/1.1 200 Connection established\r\n\r\n"
GET_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


class FakeStream:
    """A socket stand-in: answers the CONNECT, then `start_tls` behaves as the test needs."""

    def __init__(self, mode: str, gate: asyncio.Event | None = None):
        self.mode = mode
        self.gate = gate
        self.closed = False
        self.tls_starts = 0
        self._header_read = False
        self._tls = False
        self._tls_read = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._tls:
            if not self._tls_read:
                self._tls_read = True
                return GET_OK
            return b""
        if not self._header_read:
            self._header_read = True
            return b"HTTP/1.1 403 Forbidden\r\n\r\n" if self.mode == "connect_403" else CONNECT_OK
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls_starts += 1
        if self.mode == "tls_fail":
            raise httpcore.ConnectError("tls handshake failed")
        if self.mode == "tls_slow":
            assert self.gate is not None
            await self.gate.wait()
        self._tls = True
        return self  # after TLS the same object serves the tunneled HTTP/1.1 exchange

    def get_extra_info(self, info: str):
        if info == "ssl_object":
            return SimpleNamespace(selected_alpn_protocol=lambda: "http/1.1")
        return None

    async def aclose(self) -> None:
        self.closed = True


class FakeBackend(httpcore.AsyncNetworkBackend):
    """Hands out a fresh FakeStream per TCP connect; `mode`/`gate` are switched by the test between requests."""

    def __init__(self):
        self.mode = "ok"
        self.gate: asyncio.Event | None = None
        self.streams: list[FakeStream] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        s = FakeStream(self.mode, self.gate)
        self.streams.append(s)
        return s


def _pool(backend: FakeBackend, max_connections: int = 2) -> httpcore.AsyncConnectionPool:
    return httpcore.AsyncConnectionPool(
        proxy=httpcore.Proxy("http://proxy.test:3128"), max_connections=max_connections,
        http2=False, network_backend=backend,
    )


def _request(pool_timeout: float = 0.3) -> httpcore.Request:
    return httpcore.Request("GET", "https://target.test/x", headers=[(b"Host", b"target.test")], extensions={
        "timeout": {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": pool_timeout}})


async def _send(pool: httpcore.AsyncConnectionPool, request: httpcore.Request):
    resp = await pool.handle_async_request(request)
    await resp.aread()
    return resp


async def test_failed_tls_connect_does_not_leak_pool_slots():
    """After `max_connections` failed CONNECT/TLS attempts the pool must still work (no PoolTimeout forever)."""
    from app import net  # noqa: F401  (applies the patch)

    backend = FakeBackend()
    pool = _pool(backend)
    backend.mode = "tls_fail"
    results = await asyncio.gather(*[
        pool.handle_async_request(_request()) for _ in range(4)], return_exceptions=True)
    assert all(isinstance(r, httpcore.ConnectError) for r in results), results
    assert pool.connections == []  # the half-built tunnels were closed, not left ACTIVE forever
    assert all(s.closed for s in backend.streams)  # the sockets behind them are closed too

    backend.mode = "ok"
    resp = await asyncio.wait_for(_send(pool, _request()), 2)
    assert resp.status == 200 and resp.content == b"ok"


async def test_a_request_cancelled_mid_connect_leaves_no_zombie():
    """A request cancelled mid-CONNECT must not poison the pool: the pick moves on (`wait_for` deadlines),
    and the very next request on the same pool has to open a fresh connection instead of hanging."""
    from app import net  # noqa: F401

    backend = FakeBackend()
    pool = _pool(backend, max_connections=1)
    backend.mode = "tls_fail"
    with contextlib.suppress(httpcore.ConnectError):
        await asyncio.wait_for(_send(pool, _request(pool_timeout=0.5)), 2)
    # the failed attempt left nothing behind
    assert pool.connections == []
    backend.mode = "ok"
    resp = await asyncio.wait_for(_send(pool, _request()), 2)
    assert resp.status == 200 and resp.content == b"ok"


async def test_cancelling_a_lock_waiter_does_not_kill_the_connect_in_progress():
    """A second request to the same origin waits for the tunnel's connect lock. Cancelling that waiter must not
    close the connection the first request is still building (the naive wrapper's mistake: its `except` saw
    `_connected=False` and closed the owner's connection)."""
    from httpcore._async.http_proxy import AsyncTunnelHTTPConnection
    from httpcore._models import Origin

    backend = FakeBackend()
    gate = asyncio.Event()
    conn = AsyncTunnelHTTPConnection(
        Origin(b"http", b"proxy.test", 3128), Origin(b"https", b"target.test", 443), network_backend=backend)
    backend.mode = "tls_slow"
    backend.gate = gate

    first = asyncio.create_task(conn.handle_async_request(_request()))
    for _ in range(200):  # the first request is inside start_tls
        if backend.streams and backend.streams[-1].tls_starts:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the first request never reached start_tls")

    second = asyncio.create_task(conn.handle_async_request(_request()))
    await asyncio.sleep(0.05)  # it is now waiting on the tunnel's connect lock
    assert not second.done()
    second.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await second

    gate.set()
    resp = await asyncio.wait_for(first, 2)
    await resp.aread()
    assert resp.status == 200 and resp.content == b"ok"
    assert not backend.streams[0].closed  # the live tunnel was not closed under the first request's feet


async def test_a_rejected_connect_is_closed_and_the_pool_recovers():
    backend = FakeBackend()
    pool = _pool(backend, max_connections=1)
    backend.mode = "connect_403"
    for _ in range(2):
        with contextlib.suppress(httpcore.ProxyError):
            await asyncio.wait_for(_send(pool, _request()), 2)
    assert pool.connections == [] and all(s.closed for s in backend.streams)
    backend.mode = "ok"
    resp = await asyncio.wait_for(_send(pool, _request()), 2)
    assert resp.status == 200 and resp.content == b"ok"
