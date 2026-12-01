"""Validating egress proxy for the browser (Phase 5, closes R-1).

Design and acceptance criteria: docs/phases/p14-production-hardening/security.md §1.1.

Chromium (and Playwright's own ``route.fetch``) resolve names themselves, so a check made in this
process can be followed by a different resolution at connect time (DNS rebinding / TOCTOU). Pointing
the browser at this proxy moves the decision to the component that opens the socket:

* the target host is resolved **once per connection**, **every** answer is validated with
  ``netguard.validate_destination`` (one unsafe record rejects the host), and the connection is
  made to a
  validated **IP literal** only - never to the hostname, so there is no second resolution and no
  fallback to an unvalidated address;
* no DNS cache is kept across requests; every connection is pinned on its own;
* ports are limited to 80/443 (plus configured extras) unless the validated address is inside an
  explicitly exempt network (e.g. the FilmHub ``/32``), where any port is allowed;
* only ``CONNECT`` (https, wss) and absolute-form ``http://`` requests (http, ws upgrade) are
  accepted;
* plain HTTP exchanges are forced to ``Connection: close`` (one exchange per connection, so a
  connection is
  never reused for a different host); ``Upgrade`` requests keep the connection and are spliced;
* the listener is bound to loopback on an ephemeral port and requires a per-instance credential.

It is a SSRF guard, not an anonymiser: it adds no routing, caching or header rewriting beyond
the above.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import secrets
import socket
from collections import Counter
from collections.abc import Sequence
from urllib.parse import urlsplit

from crawler2.core.netguard import (
    IPAddress,
    Network,
    Resolver,
    UnsafeDestinationError,
    default_resolver,
    validate_destination,
)
from crawler2.core.observability import get_logger

_log = get_logger(__name__)

_USER = "egress"
_HEAD_LIMIT = 64 * 1024
_HEAD_TIMEOUT_S = 15.0
_DEFAULT_PORTS = frozenset({80, 443})


class PortRefusedError(OSError):
    """The destination port is outside the allowed set for a non-exempt address."""


class EgressProxy:
    def __init__(
        self,
        *,
        allowed: Sequence[Network] = (),
        resolver: Resolver = default_resolver,
        extra_ports: Sequence[int] = (),
        connect_timeout_s: float = 10.0,
        idle_timeout_s: float = 120.0,
        max_connections: int = 512,
    ) -> None:
        self._allowed = tuple(allowed)
        self._resolver = resolver
        self._ports = _DEFAULT_PORTS | frozenset(extra_ports)
        self._connect_timeout_s = connect_timeout_s
        self._idle_timeout_s = idle_timeout_s
        self._max_connections = max_connections
        self._password = secrets.token_urlsafe(24)
        self._expected = "Basic " + base64.b64encode(f"{_USER}:{self._password}".encode()).decode()
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.port = 0
        self.stats: Counter[str] = Counter()

    # --- lifecycle ----------------------------------------------------------

    @property
    def credentials(self) -> tuple[str, str]:
        return _USER, self._password

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if server is not None:
            with contextlib.suppress(Exception):
                await server.wait_closed()

    # --- connection handling -------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if len(self._tasks) >= self._max_connections:
            self.stats["rejected_too_many_connections"] += 1
            await self._reply(writer, 503, "too_many_connections")
            with contextlib.suppress(Exception):
                writer.close()
            return
        if task is not None:
            self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (asyncio.CancelledError, ConnectionError, TimeoutError):
            pass
        except Exception:  # noqa: BLE001 -- never let one connection take the proxy down
            _log.exception("egress_proxy_connection_failed")
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            if task is not None:
                self._tasks.discard(task)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            return
        if len(raw) > _HEAD_LIMIT:
            await self._reply(writer, 431, "request_head_too_large")
            return
        lines = raw[:-4].decode("latin-1").split("\r\n")
        try:
            method, target, _version = lines[0].split(" ", 2)
        except ValueError:
            await self._reply(writer, 400, "bad_request")
            return
        headers = [(k.strip(), v.strip()) for k, _, v in (ln.partition(":") for ln in lines[1:])]
        auth = next((v for k, v in headers if k.lower() == "proxy-authorization"), "")
        if not hmac.compare_digest(auth.encode(), self._expected.encode()):
            await self._reply(
                writer, 407, "proxy_auth_required", {"Proxy-Authenticate": 'Basic realm="egress"'}
            )
            return
        if method.upper() == "CONNECT":
            await self._connect_tunnel(target, reader, writer)
        else:
            await self._forward_http(method, target, headers, reader, writer)

    async def _open(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Resolve once, validate every answer, connect to a validated IP literal only."""
        addresses = await asyncio.to_thread(
            validate_destination, host, port, self._resolver, allowed=self._allowed
        )
        if port not in self._ports and not all(self._exempt(a) for a in addresses):
            raise PortRefusedError(f"port {port} is not allowed for {host!r}")
        last: OSError | None = None
        for address in addresses:  # all already validated; never the hostname
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(str(address), port), self._connect_timeout_s
                )
            except (OSError, TimeoutError) as exc:
                last = exc if isinstance(exc, OSError) else OSError("connect timed out")
        assert last is not None  # noqa: S101 -- validate_destination never returns []
        raise last

    def _exempt(self, address: IPAddress) -> bool:
        return any(address in net for net in self._allowed if address.version == net.version)

    async def _upstream(
        self, host: str, port: int, writer: asyncio.StreamWriter
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        try:
            pair = await self._open(host, port)
        except UnsafeDestinationError:
            await self._reject(writer, 403, "unsafe_destination", host)
        except PortRefusedError:
            await self._reject(writer, 403, "port_not_allowed", host)
        except socket.gaierror:
            await self._reject(writer, 502, "dns_error", host)
        except OSError:
            await self._reject(writer, 502, "connect_failed", host)
        else:
            self.stats["allowed"] += 1
            return pair
        return None

    async def _connect_tunnel(
        self, target: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        host, port = _split_authority(target, default_port=None)
        if host is None or port is None:
            await self._reply(writer, 400, "bad_connect_target")
            return
        upstream = await self._upstream(host, port, writer)
        if upstream is None:
            return
        up_r, up_w = upstream
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await self._splice(reader, writer, up_r, up_w)

    async def _forward_http(
        self,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        parts = urlsplit(target)
        if parts.scheme != "http" or not parts.hostname:
            await self._reject(writer, 403, "scheme_not_allowed", parts.hostname or "")
            return
        port = parts.port or 80
        upstream = await self._upstream(parts.hostname, port, writer)
        if upstream is None:
            return
        up_r, up_w = upstream
        is_upgrade = any(k.lower() == "upgrade" for k, _ in headers)
        out = [f"{method} {parts.path or '/'}{'?' + parts.query if parts.query else ''} HTTP/1.1"]
        has_host = False
        for k, v in headers:
            kl = k.lower()
            if kl in ("proxy-authorization", "proxy-connection"):
                continue
            if kl == "connection" and not is_upgrade:
                continue
            has_host = has_host or kl == "host"
            out.append(f"{k}: {v}")
        if not has_host:
            out.append(f"Host: {parts.netloc}")
        if not is_upgrade:
            out.append(
                "Connection: close"
            )  # one exchange per connection: never reused across hosts
        up_w.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        await up_w.drain()
        await self._splice(reader, writer, up_r, up_w)

    async def _splice(
        self,
        client_r: asyncio.StreamReader,
        client_w: asyncio.StreamWriter,
        up_r: asyncio.StreamReader,
        up_w: asyncio.StreamWriter,
    ) -> None:
        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await asyncio.wait_for(src.read(65536), self._idle_timeout_s)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, TimeoutError, OSError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    dst.close()

        try:
            await asyncio.gather(pump(client_r, up_w), pump(up_r, client_w))
        finally:
            for w in (up_w, client_w):
                with contextlib.suppress(Exception):
                    w.close()

    # --- replies ---------------------------------------------------------------

    async def _reject(
        self, writer: asyncio.StreamWriter, status: int, reason: str, host: str
    ) -> None:
        self.stats[f"rejected_{reason}"] += 1
        _log.warning("egress_proxy_rejected", reason=reason, host=host)
        await self._reply(writer, status, reason)

    async def _reply(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        head = [
            f"HTTP/1.1 {status} {reason.replace('_', ' ')}",
            "Content-Length: 0",
            "Connection: close",
        ]
        head.append(f"X-Egress-Guard: {reason}")
        head.extend(f"{k}: {v}" for k, v in (extra or {}).items())
        with contextlib.suppress(Exception):
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()


def _split_authority(authority: str, *, default_port: int | None) -> tuple[str | None, int | None]:
    """``host:port`` / ``[v6]:port`` -> (host, port); (None, None) when malformed."""
    authority = authority.strip()
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port_text = rest[1:] if rest.startswith(":") else ""
    else:
        host, _, port_text = authority.rpartition(":")
        if not host:
            host, port_text = authority, ""
    if not host:
        return None, None
    if not port_text:
        return (host, default_port) if default_port is not None else (None, None)
    if not port_text.isdigit() or not 0 < int(port_text) < 65536:
        return None, None
    return host, int(port_text)
