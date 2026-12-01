# ruff: noqa: E402, E501, BLE001, S101, S105, S106
"""Runs the Control Center's REAL Redis-reading view functions against a THROWAWAY Redis as a given user.

Control Center cannot authenticate by itself (``redis.Redis(host, port, db)`` has no username/password), so the
connection factories ``PR.v1_redis`` / ``PR.s2_redis`` are replaced by authenticated clients; the code under test is
otherwise unchanged. Never connects to anything but 127.0.0.1:<port>.
Usage: control_center_probe.py PORT [seed]   env: PROBE_USER, PROBE_PASSWORD (omit for an unauthenticated Redis)
       'seed' fills demo data using env SEED_USER/SEED_PASSWORD (operator) and exits.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import redis

CC = Path(__file__).resolve().parents[3] / "control_center"
sys.path.insert(0, str(CC))
port = int(sys.argv[1])


def client(user: str | None, password: str | None) -> redis.Redis:
    return redis.Redis(
        host="127.0.0.1",
        port=port,
        db=0,
        decode_responses=True,
        username=user,
        password=password,
        socket_connect_timeout=2,
        socket_timeout=5,
    )


if len(sys.argv) > 2 and sys.argv[2] == "seed":
    r = client(os.environ.get("SEED_USER"), os.environ.get("SEED_PASSWORD"))
    r.sadd("test_crawl:urls:known", "https://a.test/1")
    r.sadd("test_crawl:urls:visited", "https://a.test/1")
    r.zadd("test_crawl:inflight", {"x": 1})
    r.zadd("test_evidence:assets:all", {"aid1": 1})
    r.hset("test_evidence:asset:aid1", mapping={"state": "ok"})
    r.hset("test_evidence:job:aid1", mapping={"state": "ok"})
    r.hset("test_evidence:result:aid1", mapping={"verdict": "match"})
    r.rpush("test_evidence:asset:aid1:observations", "o1")
    r.set("test_evidence:jobs:completed_total", 3)
    r.xadd("fingerprint:results:stream:default", {"job_id": "j1"})
    r.xadd("fingerprint:jobs:stream:default", {"job_id": "j1"})
    try:
        r.xgroup_create("fingerprint:jobs:stream:default", "fingerprinter-workers", id="0")
    except redis.ResponseError:
        pass
    r.zadd("fingerprint:retry:delayed:default", {"j2": 1})
    r.hset("fingerprint:job:j1:result", mapping={"verdict": "match", "target_id": "t1"})
    r.sadd("fingerprint:target:index", "t1:v1")
    r.hset("fingerprint:target:t1:v1", mapping={"name": "t"})
    r.xadd("events:web.v1", {"k": "v"})
    try:
        r.xgroup_create("events:web.v1", "g", id="0")
    except redis.ResponseError:
        pass
    r.hset("crawler2:fr:depth", mapping={"a": 1})
    r.hset("crawler2:fr:stats", mapping={"b": 1})
    print("seeded")
    sys.exit(0)

from cc import profiles as PR  # noqa: E402

user, pw = os.environ.get("PROBE_USER"), os.environ.get("PROBE_PASSWORD")
PR.v1_redis = lambda profile, conn=None: client(user, pw)  # type: ignore[assignment]
PR.s2_redis = lambda profile: client(user, pw)  # type: ignore[assignment]
from cc import scylla as SC  # noqa: E402
from cc import views as V  # noqa: E402

calls = {
    "crawler_stats": lambda: V.crawler_stats("live"),
    "fp_stats": lambda: V.fp_stats("live"),
    "targets": lambda: V.targets("live"),
    "evidence_rows": lambda: V.evidence_rows("live"),
    "recent_results": lambda: V.recent_results("live"),
    "c2_stats": lambda: V.c2_stats("live"),
    "f2_stats": lambda: V.f2_stats("live"),
    "scylla.streams": lambda: SC.streams("live"),
    "health_redis (ping + INFO server, as app.py/scylla.health do)": lambda: (
        client(user, pw).ping(),
        client(user, pw).info("server")["redis_version"],
    ),
}
out = {}
for name, fn in calls.items():
    try:
        res = fn()
        out[name] = "ok:" + json.dumps(res, default=str)[:80]
    except Exception as exc:
        out[name] = f"ERR {type(exc).__name__}: {str(exc)[:120]}"
print(json.dumps(out, indent=1))
