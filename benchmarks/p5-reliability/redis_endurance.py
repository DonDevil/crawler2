"""Multi-worker Redis endurance (Phase 5 overnight, 8.2/8.5). Throwaway Redis (AOF always), N real
``crawler2-worker --pool http --no-record`` processes and a local loopback server (no public network).

Timeline (seconds from start): SIGKILL one worker, Redis stop/start outage, SIGTERM (graceful) another worker
with tasks in flight; killed/stopped workers are replaced. Runs until the frontier drains or the cap is hit.
Reports admitted/completed/dead, server hits per URL (duplicate executions), lost tasks, recovery and drain times.
Usage: python -I benchmarks/p5-reliability/redis_endurance.py OUT.json [--tasks 1500] [--workers 4] [--cap 720]
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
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

PORT = 16397
NAME = "c2-p5-endurance-redis"


def sh(*a: str) -> str:
    return subprocess.run(a, capture_output=True, text=True, check=False).stdout.strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tasks", type=int, default=1500)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--cap", type=float, default=720)
    ap.add_argument("--delay", type=float, default=0.3)
    ap.add_argument("--lease-ttl", type=float, default=20)
    ap.add_argument("--grace", type=float, default=None, help="workers.http.shutdown_grace_s override")
    ap.add_argument("--domains", type=int, default=1, help="loopback addresses 127.0.0.1..N, one server each (distinct frontier domains)")
    ap.add_argument("--plan", default="60,120,200", help="seconds: SIGKILL worker, Redis outage, SIGTERM worker")
    a = ap.parse_args()
    hits: Counter[str] = Counter()
    active = [0]
    lock = threading.Lock()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with lock:
                hits[self.path] += 1
                active[0] += 1
            time.sleep(a.delay)
            with lock:
                active[0] -= 1
            body = b"<html><body>ok</body></html>"
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *x: object) -> None:
            pass

    srvs = []
    sport = 0
    for k in range(a.domains):
        sv = http.server.ThreadingHTTPServer((f"127.0.0.{k + 1}", sport), H)
        sport = sv.server_address[1]
        threading.Thread(target=sv.serve_forever, daemon=True).start()
        srvs.append(sv)
    srv = srvs[0]
    sh("docker", "rm", "-f", NAME)
    sh("docker", "run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:6379",
       "docker.io/library/redis:7.4.2-alpine", "redis-server", "--appendonly", "yes", "--appendfsync", "always")
    time.sleep(1.5)
    env = {**os.environ,
           "CRAWLER2_REDIS__HOST": "127.0.0.1", "CRAWLER2_REDIS__PORT": str(PORT),
           "CRAWLER2_FRONTIER__LEASE_TTL_S": str(a.lease_ttl), "CRAWLER2_WORKERS__RECOVER_EVERY_S": "3",
           "CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS": "127.0.0.0/24"}
    if a.grace is not None:
        env["CRAWLER2_WORKERS__HTTP__SHUTDOWN_GRACE_S"] = str(a.grace)
    os.environ.update(env)
    s = Settings()

    def frontier() -> RedisFrontier:
        return RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)

    f = frontier()
    urls = [f"http://127.0.0.{i % a.domains + 1}:{sport}/t{i}" for i in range(a.tasks)]
    for i in range(0, len(urls), 200):
        f.admit_many([Admission(UrlRef.of(u), queue=ExecutionQueue.HTTP, priority=50) for u in urls[i : i + 200]])
    logdir = ROOT / "var" / "p5-endurance"
    logdir.mkdir(parents=True, exist_ok=True)
    wbin = str(Path(sys.executable).parent / "crawler2-worker")
    procs: dict[str, subprocess.Popen] = {}
    events: list[dict] = []
    t0 = time.time()

    def wait_busy(n: int = 8, limit: float = 20.0) -> int:
        """Fire the fault while >= n requests are in flight at the server (so the fault hits real in-flight work)."""
        end = time.time() + limit
        while time.time() < end and active[0] < n:
            time.sleep(0.05)
        return active[0]

    def busiest(exclude: str = "") -> str:
        """Live worker with the most completed attempts so far (the one most likely to hold in-flight leases)."""
        best, n = "", -1
        for name, p in procs.items():
            if p.poll() is not None or name == exclude:
                continue
            c = (logdir / f"{name}.log").read_text(errors="ignore").count("op=complete")
            if c > n:
                best, n = name, c
        return best

    def ev(kind: str, **kw: object) -> None:
        events.append({"t": round(time.time() - t0, 1), "event": kind, **kw})

    def spawn(name: str) -> None:
        out = (logdir / f"{name}.log").open("w")
        procs[name] = subprocess.Popen([wbin, "--pool", "http", "--no-record"], env=env, stdout=out, stderr=subprocess.STDOUT)
        ev("worker_start", name=name, pid=procs[name].pid)

    for i in range(a.workers):
        spawn(f"w{i}")
    done_at: float | None = None
    pk, pr, pt = (float(x) for x in a.plan.split(","))
    plan = {"kill": pk, "redis": pr, "term": pt}
    fired: set[str] = set()
    samples: list[dict] = []
    stats = None
    while time.time() - t0 < a.cap:
        el = time.time() - t0
        try:
            stats = frontier().stats()
            c = stats.counters.get("completed", 0)
            samples.append({"t": round(el), "completed": c, "leased": stats.leased, "dead": stats.dead_letters})
            if c + stats.dead_letters >= a.tasks and stats.leased == 0:
                done_at = el
                break
        except Exception:
            samples.append({"t": round(el), "redis": "unavailable"})
        if "kill" not in fired and el >= plan["kill"]:
            fired.add("kill")
            victim = busiest()
            pid = procs[victim].pid
            ev("sigkill", name=victim, pid=pid, leased_before=getattr(stats, "leased", None), server_inflight=wait_busy())
            os.kill(pid, signal.SIGKILL)
            procs[victim].wait()
            spawn(victim + "r")
        if "redis" not in fired and el >= plan["redis"]:
            fired.add("redis")
            ev("redis_stop", server_inflight=wait_busy())
            sh("docker", "stop", NAME)
            time.sleep(10)
            sh("docker", "start", NAME)
            ev("redis_start")
        if "term" not in fired and el >= plan["term"]:
            fired.add("term")
            tv = busiest()
            pid = procs[tv].pid
            ev("sigterm", name=tv, pid=pid, leased_before=getattr(stats, "leased", None), server_inflight=wait_busy())
            ts = time.time()
            os.kill(pid, signal.SIGTERM)
            try:
                rc = procs[tv].wait(60)
            except subprocess.TimeoutExpired:
                rc = None
            ev("term_exited", name=tv, rc=rc, shutdown_s=round(time.time() - ts, 1))
            spawn(tv + "r")
        time.sleep(1)
    for n, p in procs.items():
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
    for n, p in procs.items():
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            p.kill()
    f2 = frontier()
    st = f2.stats()
    completed = st.counters.get("completed", 0)
    result = {
        "tasks_admitted": a.tasks, "workers": a.workers, "server_delay_s": a.delay, "lease_ttl_s": a.lease_ttl,
        "drained": done_at is not None, "drain_time_s": round(done_at, 1) if done_at else None,
        "elapsed_s": round(time.time() - t0, 1),
        "counters": dict(st.counters), "completed": completed, "dead_letters": st.dead_letters, "leased_after": st.leased,
        "lost_tasks": a.tasks - completed - st.dead_letters - st.leased - sum(st.depth.values()) - st.scheduled,
        "urls_never_fetched": sum(1 for u in urls if hits[u.split(str(sport))[1]] == 0),
        "server_total_hits": sum(hits.values()),
        "duplicate_executions": sum(max(0, n - 1) for n in hits.values()),
        "urls_fetched_more_than_once": sum(1 for n in hits.values() if n > 1),
        "audit_problems": f2.audit(), "events": events, "samples_every_30s": samples[::30],
    }
    Path(a.out).write_text(json.dumps(result, indent=1))
    print(json.dumps({k: v for k, v in result.items() if k != "samples_every_30s"}, indent=1))
    for sv in srvs:
        sv.shutdown()
    sh("docker", "rm", "-f", NAME)


if __name__ == "__main__":
    main()
