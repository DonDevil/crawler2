# ruff: noqa: E501, BLE001
"""Egress proxy (Phase 5, R-1): resolve once, validate every answer, connect to the validated IP only."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import socket
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from crawler2.core.egress_proxy import EgressProxy
from crawler2.core.netguard import parse_networks

LOOP = "127.0.0.1"
OTHER = (
    "127.0.0.2"  # loopback too, but NOT exempt: stands for "internal address behind a public name"
)


def _answer(*ips: str) -> Callable[[str, int], Sequence[tuple[Any, ...]]]:
    def resolver(_host: str, port: int) -> Sequence[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    return resolver


class _Alternating:
    """First lookup: the exempt address. Every later lookup: the internal one (a rebinding server)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, _host: str, port: int) -> Sequence[tuple[Any, ...]]:
        self.calls += 1
        ip = LOOP if self.calls == 1 else OTHER
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


class _Target:
    """A tiny HTTP-ish server on a fixed host:port that records connections and request heads."""

    def __init__(self, host: str, port: int = 0) -> None:
        self.host = host
        self.port = port
        self.connections = 0
        self.heads: list[bytes] = []
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _on(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
        except Exception:
            w.close()
            return
        self.heads.append(head)
        body = f"hello-from-{self.host}".encode()
        w.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
            % (len(body), body)
        )
        await w.drain()
        w.close()


@contextlib.asynccontextmanager
async def _proxy(**kw: Any) -> AsyncIterator[EgressProxy]:
    p = EgressProxy(**kw)
    await p.start()
    try:
        yield p
    finally:
        await p.stop()


def _auth(p: EgressProxy, *, wrong: bool = False) -> str:
    user, pw = p.credentials
    return "Basic " + base64.b64encode(f"{user}:{'x' if wrong else pw}".encode()).decode()


async def _raw(p: EgressProxy, request: str, *, read: int = 4096) -> bytes:
    r, w = await asyncio.open_connection(LOOP, p.port)
    w.write(request.encode("latin-1"))
    await w.drain()
    data = b""
    with contextlib.suppress(Exception):
        data = await asyncio.wait_for(r.read(read), 3)
    w.close()
    return data


async def _connect(p: EgressProxy, host: str, port: int, *, wrong: bool = False) -> bytes:
    return await _raw(
        p,
        f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\nProxy-Authorization: {_auth(p, wrong=wrong)}\r\n\r\n",
    )


def _status(raw: bytes) -> int:
    return int(raw.split(b" ", 2)[1]) if raw.startswith(b"HTTP/") else 0


def test_connects_to_the_validated_address_and_never_re_resolves() -> None:
    async def run() -> None:
        good, evil = _Target(LOOP), _Target(OTHER)
        await good.start()
        evil.port = good.port
        await evil.start()  # same port on 127.0.0.2: where a second, unvalidated lookup would go
        resolver = _Alternating()
        async with _proxy(allowed=parse_networks([f"{LOOP}/32"]), resolver=resolver) as p:
            raw = await _raw(
                p,
                f"GET http://rebind.test:{good.port}/x HTTP/1.1\r\nHost: rebind.test:{good.port}\r\n"
                f"Proxy-Authorization: {_auth(p)}\r\n\r\n",
            )
            assert _status(raw) == 200
            assert b"hello-from-127.0.0.1" in raw
            assert (
                resolver.calls == 1
            )  # resolved once for the connection, not again at connect time
            assert good.connections == 1
            assert evil.connections == 0
            # the "rebound" answer on the next request is internal and not exempt: refused, zero connects
            raw2 = await _raw(
                p,
                f"GET http://rebind.test:{good.port}/x HTTP/1.1\r\nHost: rebind.test\r\n"
                f"Proxy-Authorization: {_auth(p)}\r\n\r\n",
            )
            assert _status(raw2) == 403
            assert b"unsafe_destination" in raw2
            assert good.connections == 1
            assert evil.connections == 0
        await good.stop()
        await evil.stop()

    asyncio.run(run())


def test_one_unsafe_answer_rejects_the_whole_host_with_no_connection() -> None:
    async def run() -> None:
        good, evil = _Target(LOOP), _Target(OTHER)
        await good.start()
        evil.port = good.port
        await evil.start()
        async with _proxy(
            allowed=parse_networks([f"{LOOP}/32"]), resolver=_answer(LOOP, OTHER)
        ) as p:
            raw = await _connect(p, "mixed.test", good.port)
            assert _status(raw) == 403
            assert good.connections == 0
            assert evil.connections == 0
        await good.stop()
        await evil.stop()

    asyncio.run(run())


def test_internal_destinations_are_refused_without_an_exemption() -> None:
    async def run() -> None:
        target = _Target(LOOP)
        await target.start()
        async with _proxy() as p:  # nothing exempt
            for host in ("localhost", "127.0.0.1", "2130706433", "0x7f.1"):
                raw = await _connect(p, host, target.port)
                assert _status(raw) == 403, host
            assert target.connections == 0
            assert p.stats["rejected_unsafe_destination"] == 4
        await target.stop()

    asyncio.run(run())


def test_port_policy_applies_to_non_exempt_addresses_only() -> None:
    async def run() -> None:
        public = "93.184.216.34"  # never contacted: refused before any connect
        async with _proxy(resolver=_answer(public)) as p:
            assert _status(await _connect(p, "pub.test", 6379)) == 403
            assert p.stats["rejected_port_not_allowed"] == 1
        target = _Target(LOOP)
        await target.start()  # random port: allowed only because the address is exempt
        async with _proxy(allowed=parse_networks([f"{LOOP}/32"]), resolver=_answer(LOOP)) as p:
            raw = await _connect(p, "ok.test", target.port)
            assert _status(raw) == 200
        await target.stop()

    asyncio.run(run())


def test_requires_the_per_instance_credential() -> None:
    async def run() -> None:
        target = _Target(LOOP)
        await target.start()
        async with _proxy(allowed=parse_networks([f"{LOOP}/32"]), resolver=_answer(LOOP)) as p:
            assert _status(await _connect(p, "ok.test", target.port, wrong=True)) == 407
            raw = await _raw(p, f"CONNECT ok.test:{target.port} HTTP/1.1\r\nHost: ok.test\r\n\r\n")
            assert _status(raw) == 407
            assert target.connections == 0
        await target.stop()

    asyncio.run(run())


def test_plain_http_is_rewritten_to_origin_form_and_closed_after_one_exchange() -> None:
    async def run() -> None:
        target = _Target(LOOP)
        await target.start()
        async with _proxy(allowed=parse_networks([f"{LOOP}/32"]), resolver=_answer(LOOP)) as p:
            await _raw(
                p,
                f"GET http://ok.test:{target.port}/a/b?q=1 HTTP/1.1\r\nHost: ok.test:{target.port}\r\n"
                f"Proxy-Authorization: {_auth(p)}\r\nProxy-Connection: keep-alive\r\nConnection: keep-alive\r\n\r\n",
            )
            head = target.heads[0].decode()
            assert head.startswith("GET /a/b?q=1 HTTP/1.1\r\n")
            assert "Proxy-Authorization" not in head
            assert "Proxy-Connection" not in head
            assert "Connection: close" in head
        await target.stop()

    asyncio.run(run())


def test_only_connect_and_http_absolute_form_are_accepted() -> None:
    async def run() -> None:
        async with _proxy(resolver=_answer(LOOP)) as p:
            for target in ("https://x.test/", "ftp://x.test/", "file:///etc/passwd", "/relative"):
                raw = await _raw(
                    p,
                    f"GET {target} HTTP/1.1\r\nHost: x.test\r\nProxy-Authorization: {_auth(p)}\r\n\r\n",
                )
                assert _status(raw) == 403, target
            assert _status(await _connect(p, "no-port", 0)) == 400
            assert _status(await _raw(p, "garbage\r\n\r\n")) == 400

    asyncio.run(run())


def test_upgrade_requests_keep_the_connection_and_are_spliced() -> None:
    async def run() -> None:
        seen: list[bytes] = []

        async def ws(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            seen.append(await r.readuntil(b"\r\n\r\n"))
            w.write(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            )
            await w.drain()
            w.write(b"pong" if (await r.read(4)) == b"ping" else b"??")
            await w.drain()
            w.close()

        srv = await asyncio.start_server(ws, LOOP, 0)
        port = srv.sockets[0].getsockname()[1]
        async with _proxy(allowed=parse_networks([f"{LOOP}/32"]), resolver=_answer(LOOP)) as p:
            r, w = await asyncio.open_connection(LOOP, p.port)
            w.write(
                f"GET http://ok.test:{port}/sock HTTP/1.1\r\nHost: ok.test:{port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nProxy-Authorization: {_auth(p)}\r\n\r\n".encode()
            )
            await w.drain()
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
            assert head.startswith(b"HTTP/1.1 101")
            w.write(b"ping")
            await w.drain()
            assert await asyncio.wait_for(r.read(4), 3) == b"pong"
            w.close()
            assert b"Connection: Upgrade" in seen[0]
            assert b"Connection: close" not in seen[0]
        srv.close()
        await srv.wait_closed()

    asyncio.run(run())


def test_stopped_proxy_refuses_connections() -> None:
    async def run() -> None:
        p = EgressProxy()
        await p.start()
        port = p.port
        await p.stop()
        assert not p.running
        try:
            await asyncio.open_connection(LOOP, port)
        except OSError:
            return
        raise AssertionError("a stopped proxy must not accept connections")

    asyncio.run(run())


def test_browser_settings_egress_guard_defaults_and_conflicts() -> None:
    import pytest
    from pydantic import ValidationError

    from crawler2.core.configuration.settings import BrowserSettings

    assert BrowserSettings().egress_guard_enabled  # on by default
    assert not BrowserSettings(
        proxy="socks5h://127.0.0.1:9050"
    ).egress_guard_enabled  # Tor: external
    assert not BrowserSettings(egress_guard=False).egress_guard_enabled
    with pytest.raises(ValidationError):
        BrowserSettings(egress_guard=True, proxy="socks5h://127.0.0.1:9050")


def test_concurrent_connections_are_capped() -> None:
    async def run() -> None:
        async with _proxy(max_connections=2) as p:
            held = []
            for _ in range(2):  # two idle connections occupy the cap (no request head sent yet)
                held.append(await asyncio.open_connection(LOOP, p.port))
            await asyncio.sleep(0.1)
            raw = await _raw(p, "GET http://x.test/ HTTP/1.1\r\nHost: x.test\r\n\r\n")
            assert _status(raw) == 503
            assert p.stats["rejected_too_many_connections"] == 1
            for _r, w in held:
                w.close()

    asyncio.run(run())
