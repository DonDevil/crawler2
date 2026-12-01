"""In-container smoke test of the browser image (run by scripts/smoke-browser-image.sh; loopback only).

Checks, with the production hardening flags on the container: Chromium launches (and its revision), an exempt
loopback page is fetched through the in-process egress proxy, and a name the app-side check approves but that
really resolves to loopback (a stand-in for a rebinding name) never reaches a non-exempt listener across
redirect / sub-resource / popup paths. Prints one JSON object; exit code 0 only if every check passed.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import socket
import sys
import threading

from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest


def _public(_h: str, port: int):  # type: ignore[no-untyped-def]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class Handler(http.server.BaseHTTPRequestHandler):
    evil_port = 0
    hits: list[str] = []

    def do_GET(self) -> None:
        e = f"http://localhost:{Handler.evil_port}"
        pages = {
            "/ok": "<html>GOOD-OK</html>",
            "/redirect": None,
            "/sub": f'<html><script src="{e}/a.js"></script><img src="{e}/a.png">sub</html>',
            "/popup": f"<html><script>window.open('{e}/pop');</script>popup</html>",
        }
        Handler.hits.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"{e}/secret")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = pages.get(self.path, "<html>?</html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: object) -> None:
        pass


def main() -> int:
    evil = socket.socket()
    evil.bind(("127.0.0.1", 0))
    evil.listen(16)
    evil.settimeout(0.2)
    Handler.evil_port = evil.getsockname()[1]
    connections = {"n": 0}

    def accept() -> None:
        while True:
            try:
                c, _ = evil.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            connections["n"] += 1
            c.close()

    threading.Thread(target=accept, daemon=True).start()
    good = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
    threading.Thread(target=good.serve_forever, daemon=True).start()
    base = f"http://127.0.0.2:{good.server_address[1]}"

    async def run() -> dict:
        f = BrowserFetcher(
            BrowserSettings(
                navigation_timeout_s=15, settle_s=0.4, contexts=1, blocked_resource_types=[]
            ),
            HttpFetchSettings(ssrf_allowed_networks=["127.0.0.2/32"]),
            resolver=_public,
        )
        await f.start()
        out: dict = {}
        try:
            browser = f.pool._browser
            out["chromium_version"] = browser.version if browser else None
            out["egress_guard"] = f.egress is not None
            r = await f.fetch(FetchRequest(base + "/ok", UrlRef.of(base + "/ok").url_id))
            out["ok_page"] = {
                "outcome": r.outcome.value,
                "has_body": bool(r.body and b"GOOD-OK" in r.body),
            }
            before = connections["n"]
            for path in ("/redirect", "/sub", "/popup"):
                await f.fetch(FetchRequest(base + path, UrlRef.of(base + path).url_id))
            out["rejected_paths_connections_to_evil_listener"] = connections["n"] - before
            out["proxy_rejections"] = (
                {k: v for k, v in f.egress.stats.items() if k.startswith("rejected")}
                if f.egress
                else {}
            )
        finally:
            await f.close()
        return out

    result = asyncio.run(run())
    passed = (
        result["egress_guard"]
        and result["ok_page"] == {"outcome": "ok", "has_body": True}
        and result["rejected_paths_connections_to_evil_listener"] == 0
        and sum(result["proxy_rejections"].values()) >= 1
    )
    result["passed"] = bool(passed)
    print(json.dumps(result))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
