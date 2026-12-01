"""Phase 5 DNS-rebinding feasibility spike (throwaway prototype, not production code).

Case A reproduces the browser TOCTOU: the app-side check approves a name as a public address while the
real connection (made by Playwright via route.fetch) resolves it to loopback. Cases B/C run the browser
through a prototype validating proxy. Usage: python -I benchmarks/p5-security/rebind_spike.py
"""

import asyncio
import http.server
import itertools
import socket
import sys
import threading

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))
from antipiracy_contracts.models.web import UrlRef

from crawler2.core import netguard
from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest

HITS = []


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        HITS.append((s.client_address[0], s.headers.get("Host"), s.path))
        b = b"<html>EVIL-SECRET</html>"
        s.send_response(200)
        s.send_header("Content-Type", "text/html")
        s.send_header("Content-Length", str(len(b)))
        s.end_headers()
        s.wfile.write(b)

    def log_message(*a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
HTTP = HttpFetchSettings(ssrf_allowed_networks=[])  # nothing internal is approved


def resolver_factory():
    """1st answer (the app's check): approved 127.0.0.1. Later answers: 127.0.0.2 (not approved)."""
    n = itertools.count()

    def r(host, port):
        next(n)
        ip = "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return r


# --- validating proxy prototype: resolves, validates, connects to the validated address ---
async def proxy_handle(r, w, resolver):
    try:
        head = await r.readuntil(b"\r\n\r\n")
        line = head.split(b"\r\n")[0].decode()
        method, target, _ = line.split(" ")
        if method == "CONNECT":
            host, port = target.rsplit(":", 1)
            port = int(port)
        else:
            from urllib.parse import urlsplit

            u = urlsplit(target)
            host, port = u.hostname, u.port or 80
        addrs = await asyncio.to_thread(
            netguard.validate_destination,
            host,
            port,
            resolver,
            allowed=netguard.parse_networks(HTTP.ssrf_allowed_networks),
        )
        PROXY_LOG.append((method, host, port, "ALLOW", str(addrs[0])))
        ur, uw = await asyncio.open_connection(str(addrs[0]), port)
        if method == "CONNECT":
            w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            uw.write(head)

        async def pipe(a, b):
            try:
                while d := await a.read(65536):
                    b.write(d)
                    await b.drain()
            except Exception:
                pass
            finally:
                b.close()

        await asyncio.gather(pipe(r, uw), pipe(ur, w))
    except netguard.UnsafeDestinationError as e:
        PROXY_LOG.append((method, host, port, "REJECT", str(e)[:60]))
        w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await w.drain()
        w.close()
    except Exception as e:
        PROXY_LOG.append(("ERR", repr(e)[:60]))
        w.close()


PROXY_LOG = []


async def run_case(label, *, rules=None, proxy=None, url=None):
    HITS.clear()
    PROXY_LOG.clear()
    f = BrowserFetcher(
        BrowserSettings(
            navigation_timeout_s=8,
            settle_s=0.3,
            contexts=1,
            blocked_resource_types=[],
            proxy=proxy,
            egress_guard=False,
        ),
        HTTP,
        resolver=resolver_factory(),
    )
    await f.start()
    try:
        res = await f.fetch(FetchRequest(url, UrlRef.of(url).url_id))
    finally:
        await f.close()
    print(
        f"{label}: outcome={res.outcome.value} body_has_secret={b'EVIL-SECRET' in (res.body or b'')} evil_hits={len(HITS)} proxy={PROXY_LOG}"
    )


async def main():
    url = f"http://localhost:{PORT}/"
    # Negative control: Chromium resolves rebind.test -> 127.0.0.2 itself (rule), app check saw approved 127.0.0.1
    import crawler2.crawlers.browser as B

    real = B.BrowserPool._launch

    async def patched_launch(self):
        orig = self._playwright.chromium.launch

        async def launch(**kw):
            pass
            return await orig(**kw)

        self._playwright.chromium.launch = launch
        await real(self)

    B.BrowserPool._launch = patched_launch
    await run_case("A unguarded (pre-Phase-5 behaviour)", url=url)
    # Proxy case: all Chromium traffic via the validating proxy (which uses its OWN resolution)
    server = await asyncio.start_server(
        lambda r, w: proxy_handle(r, w, resolver_factory_after_check()), "127.0.0.1", 0
    )
    pport = server.sockets[0].getsockname()[1]
    await run_case("B validating proxy", proxy=f"http://127.0.0.1:{pport}", url=url)
    for tgt in (f"http://127.0.0.1:{PORT}/",):
        await run_case(f"C proxy, direct {tgt}", proxy=f"http://127.0.0.1:{pport}", url=tgt)


def resolver_factory_after_check():
    return netguard.default_resolver  # the proxy resolves with the real system resolver


asyncio.run(main())
