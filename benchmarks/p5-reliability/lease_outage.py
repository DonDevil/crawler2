"""Process-level Redis outage while tasks are LEASED (Phase 5, C.3). Throwaway Redis (AOF always), a real
``crawler2-worker --pool http --no-record`` process and a slow local server (loopback only, no public network).

A: outage shorter than the lease TTL.  B: outage longer than the lease TTL (leases expire while Redis is down).
Reports tasks admitted/claimed/completed, server hits per URL (duplicate fetches), frontier audit, worker stats.
Usage: python -I benchmarks/p5-reliability/lease_outage.py OUT.json   (needs docker and a built venv)
"""

from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier, connect_redis

PORT = 16396
NAME = "c2-lease-outage-redis"
TASKS = 3


def sh(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=False).stdout.strip()


def run_scenario(
    label: str, lease_ttl: float, delay: float, outage_at: float, outage_s: float
) -> dict:
    """Run one scenario; the throwaway Redis is always removed, even if the worker fails to start."""
    try:
        return _run_scenario(label, lease_ttl, delay, outage_at, outage_s)
    finally:
        sh("docker", "rm", "-f", NAME)


def _run_scenario(
    label: str, lease_ttl: float, delay: float, outage_at: float, outage_s: float
) -> dict:
    hits: Counter[str] = Counter()
    lock = threading.Lock()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with lock:
                hits[self.path] += 1
            time.sleep(delay)
            body = b"<html>slow ok</html>"
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    sport = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sh("docker", "rm", "-f", NAME)
    sh(
        "docker",
        "run",
        "-d",
        "--name",
        NAME,
        "-p",
        f"127.0.0.1:{PORT}:6379",
        "docker.io/library/redis:7.4.2-alpine",
        "redis-server",
        "--appendonly",
        "yes",
        "--appendfsync",
        "always",
    )
    time.sleep(1.5)
    env = {
        **os.environ,
        "CRAWLER2_REDIS__HOST": "127.0.0.1",
        "CRAWLER2_REDIS__PORT": str(PORT),
        "CRAWLER2_FRONTIER__LEASE_TTL_S": str(lease_ttl),
        "CRAWLER2_WORKERS__RECOVER_EVERY_S": "3",
        "CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS": "127.0.0.1/32",
    }
    for k, v in env.items():
        os.environ[k] = v
    s = Settings()
    f = RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)
    urls = [f"http://127.0.0.1:{sport}/t{i}" for i in range(TASKS)]
    f.admit_many([Admission(UrlRef.of(u), queue=ExecutionQueue.HTTP, priority=50) for u in urls])
    log = ROOT / f"var/p5-lease-{label}.log"
    log.parent.mkdir(exist_ok=True)
    with log.open("w") as out:
        worker = subprocess.Popen(
            [
                str(Path(sys.executable).parent / "crawler2-worker"),
                "--pool",
                "http",
                "--no-record",
                "--max-claims",
                "12",
            ],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        t0 = time.time()
        time.sleep(outage_at)
        sh("docker", "stop", NAME)
        down = time.time()
        time.sleep(outage_s)
        sh("docker", "start", NAME)
        up = time.time()
        while time.time() - t0 < 90 and worker.poll() is None:
            try:
                st = (
                    connect_redis(s.redis)
                    and RedisFrontier(
                        connect_redis(s.redis), s.frontier, namespace=s.redis.namespace
                    ).stats()
                )
                if st.counters.get("completed", 0) + st.dead_letters >= TASKS and st.leased == 0:
                    break
            except Exception:
                pass
            time.sleep(1)
        worker.terminate()
        try:
            worker.wait(15)
        except subprocess.TimeoutExpired:
            worker.kill()
    f2 = RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)
    st = f2.stats()
    text = log.read_text()
    stats_line = next((m.group(0) for m in re.finditer(r"worker_stop.*", text)), "")
    result = {
        "scenario": label,
        "lease_ttl_s": lease_ttl,
        "server_delay_s": delay,
        "outage_started_after_s": round(down - t0, 1),
        "outage_s": round(up - down, 1),
        "tasks": TASKS,
        "counters": dict(st.counters),
        "leased_after": st.leased,
        "dead_letters": st.dead_letters,
        "audit_problems": f2.audit(),
        "server_hits_per_url": dict(sorted(hits.items())),
        "duplicate_fetches": sum(max(0, n - 1) for n in hits.values()),
        "lease_lost_log_lines": len(re.findall(r"lease_lost|ClaimLost|claim_lost", text)),
        "heartbeat_unavailable_log_lines": len(re.findall(r"heartbeat_unavailable", text)),
        "worker_stop": stats_line[-400:],
    }
    srv.shutdown()
    sh("docker", "rm", "-f", NAME)
    return result


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "lease_outage.json")
    results = [
        run_scenario(
            "A-outage-shorter-than-lease", lease_ttl=30, delay=14, outage_at=4, outage_s=6
        ),
        run_scenario("B-outage-longer-than-lease", lease_ttl=8, delay=14, outage_at=3, outage_s=20),
    ]
    out.write_text(json.dumps(results, indent=1))
    for r in results:
        print(json.dumps(r, indent=1))
