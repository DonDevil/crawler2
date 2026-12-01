"""Process-level correlation check (Phase 5): one task, one forced retry, one correlation id.

Starts a local flaky HTTP server (first GET -> 503, then 200), admits ONE task with an explicit
correlation id into a throwaway Redis, runs the real ``crawler2-worker`` (HTTP pool) recording to
the Scylla node named by CRAWLER2_SCYLLA__* (verified TLS, least-privilege app role), then
reads ``attempts_by_correlation`` back. Prints JSON; secrets are never printed.

    benchmarks/p5-correlation/retry_trace.sh SCYLLA_IP   # sets the environment, then runs this
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.ids import CorrelationId  # noqa: E402
from antipiracy_contracts.models.web import UrlRef  # noqa: E402

from crawler2.core.configuration import Settings  # noqa: E402
from crawler2.frontier import Admission  # noqa: E402
from crawler2.frontier.redis import RedisFrontier, connect_redis  # noqa: E402
from crawler2.storage.scylla import ScyllaStorage  # noqa: E402

HITS: list[tuple[str, float]] = []


class Flaky(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        HITS.append((self.path, time.time()))
        first = len(HITS) == 1
        body = b"<html><body>retry ok</body></html>"
        self.send_response(503 if first else 200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Flaky)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = UrlRef.of(f"http://127.0.0.1:{srv.server_address[1]}/flaky-{int(time.time())}")
    env = {
        **os.environ,
        "CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS": "127.0.0.0/8",
        "CRAWLER2_FRONTIER__BASE_BACKOFF_S": "1",
        "CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S": "0",
    }
    os.environ.update(env)
    settings = Settings()
    frontier = RedisFrontier(
        connect_redis(settings.redis), settings.frontier, namespace=settings.redis.namespace
    )
    corr = CorrelationId.new()
    frontier.admit(Admission(url, correlation_id=corr))
    b = ROOT / ".venv/bin" if (ROOT / ".venv/bin/crawler2-worker").exists() else ROOT / "env/bin"
    proc = subprocess.run(  # noqa: S603
        [str(b / "crawler2-worker"), "--pool", "http", "--max-claims", "2"],
        env=env,
        timeout=90,
        capture_output=True,
        text=True,
        check=False,
    )
    storage = ScyllaStorage.open(settings.scylla, instance="p5-corr-readback")
    rows = storage.fetch_attempts.for_correlation(corr)
    storage.session.close()
    print(
        json.dumps(
            {
                "correlation_id": str(corr),
                "server_hits": len(HITS),
                "worker_exit": proc.returncode,
                "worker_stderr_tail": proc.stderr[-400:] if proc.returncode else "",
                "attempt_rows": [
                    {
                        "attempt_number": r.attempt_number,
                        "outcome": r.outcome.value,
                        "fetch_attempt_id": str(r.fetch_attempt_id),
                    }
                    for r in sorted(rows, key=lambda r: r.attempt_number or 0)
                ],
            },
            indent=1,
        )
    )
    return 0 if len(rows) == 2 and len({r.fetch_attempt_id for r in rows}) == 2 else 1


if __name__ == "__main__":
    raise SystemExit(main())
