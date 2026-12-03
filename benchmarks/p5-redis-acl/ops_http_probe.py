# ruff: noqa
"""Ops API over HTTP with the real `ops` Redis ACL identity, on a THROWAWAY Redis (never dev/live).

Renders deploy/secure/redis.acl.template with random passwords (0700 temp dir, never printed), loads it into a
container running as the current uid (so the 0600 ACL file stays private: no group/world read), starts the real
HTTP server in-process with RedisOpsBackend(`ops` client), and exercises the five Redis routes with bearer tokens.
    python -I benchmarks/p5-redis-acl/ops_http_probe.py
"""

import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import redis

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictMode, StrictSettings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier
from crawler2.ops_api.auth import TokenStore, issue_token
from crawler2.ops_api.redis_backend import RedisOpsBackend
from crawler2.ops_api.server import build_server

ROOT = Path(__file__).resolve().parents[2]
PORT, HTTP_PORT, NAME = 16382, 18765, "c2-ops-http-probe"
NS = "crawler2"
pw = {k: secrets.token_hex(16) for k in ("APP", "MONITOR", "OPERATOR", "FINGERPRINTER", "OPS")}
tmp = Path(tempfile.mkdtemp())
tmp.chmod(0o700)
tpl = (ROOT / "deploy/secure/redis.acl.template").read_text()
for k, v in pw.items():
    tpl = tpl.replace(f"@REDIS_{k}_PASSWORD@", v)
tpl = (
    tpl.replace("@NAMESPACE@", NS)
    .replace("@EVENTS_PREFIX@", "events:")
    .replace("@FP_PREFIX@", "fp:")
)
acl = tmp / "users.acl"
acl.write_text(
    "".join(ln + "\n" for ln in tpl.splitlines() if ln.startswith("user "))
)  # no comments in ACL files
acl.chmod(0o600)  # private; the container runs as this uid, so no group/world read is needed
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def _noauth_denied(port: int) -> bool:
    try:
        redis.Redis(host="127.0.0.1", port=port).ping()
    except redis.exceptions.RedisError:
        return True
    return False


subprocess.run(["docker", "rm", "-f", NAME], capture_output=True, check=False)
subprocess.run(
    ["docker", "run", "-d", "--name", NAME, "--user", f"{os.getuid()}:{os.getgid()}",
     "-p", f"127.0.0.1:{PORT}:6379", "--tmpfs", "/data", "-v", f"{tmp}:/acl:ro",
     "docker.io/library/redis:7.4.2-alpine", "redis-server", "--aclfile", "/acl/users.acl",
     "--appendonly", "no", "--dir", "/data"],
    check=True, capture_output=True,
)  # fmt: skip
try:
    time.sleep(2.5)
    print(
        subprocess.run(
            ["docker", "logs", "--tail", "3", NAME], capture_output=True, text=True, check=False
        ).stdout[-300:]
    )

    def client(user: str, key: str) -> redis.Redis:
        return redis.Redis(
            host="127.0.0.1", port=PORT, username=user, password=pw[key], decode_responses=True
        )

    admin, app_c, ops_c = (
        client("operator", "OPERATOR"),
        client("crawler2", "APP"),
        client("ops", "OPS"),
    )
    admin.acl_log_reset()
    cfg = Settings().frontier
    app = RedisFrontier(app_c, cfg, namespace=NS)
    from tests.integration.frontier.conftest import url  # noqa: E402

    app.admit(Admission(url("ops-http", 1)))
    backend = RedisOpsBackend(
        RedisFrontier(ops_c, cfg, namespace=NS),
        strict=StrictSettings(mode=StrictMode.EXTERNAL_STRICT, allowed_domains=["filmhub.test"]),
    )
    tokens_path = tmp / "tokens.json"
    tokens_path.write_text('{"consumers": {}}')
    tokens_path.chmod(0o600)
    read_tok = issue_token(tokens_path, "reader", {"ops:read"})
    ctl_tok = issue_token(tokens_path, "controller", {"ops:read", "ops:control"})
    server = build_server(backend, TokenStore.load(tokens_path), host="127.0.0.1", port=HTTP_PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{HTTP_PORT}"

    def call(
        method: str, path: str, token: str | None, body: dict | None = None
    ) -> tuple[int, dict]:
        req = urllib.request.Request(
            base + path, method=method, data=json.dumps(body).encode() if body is not None else None
        )
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    s, d = call("GET", "/v1/frontier", read_tok)
    check(
        "GET /v1/frontier (read token) -> 200 with queue depth",
        s == 200 and (d.get("data") or d).get("queues", {}).get("http", {}).get("depth", 0) >= 1,
        f"status={s} keys={sorted(d)}",
    )
    s, d = call("GET", "/v1/frontier/dead-letters?limit=5", read_tok)
    check("GET /v1/frontier/dead-letters -> 200", s == 200, f"status={s}")
    s, d = call("GET", "/v1/config/strict", read_tok)
    check(
        "GET /v1/config/strict -> 200, mode shown",
        s == 200 and "external_strict" in json.dumps(d),
        f"status={s}",
    )
    s, _ = call("POST", "/v1/pause", read_tok, {"queue": "http", "reason": "probe"})
    check("POST /v1/pause with a read-only token -> 403", s == 403, f"status={s}")
    s, _ = call("GET", "/v1/frontier", None)
    check("no token -> 401", s == 401, f"status={s}")
    s, d = call("POST", "/v1/pause", ctl_tok, {"queue": "http", "reason": "probe"})
    check(
        "POST /v1/pause (control token) -> 200",
        s == 200 and "http" in (d.get("data") or d).get("paused", []),
        f"status={s}",
    )
    check("pause is effective: claim blocked while paused", app.claim(Q.HTTP) is None)
    s, d = call("POST", "/v1/resume", ctl_tok, {"queue": "http"})
    check(
        "POST /v1/resume (control token) -> 200",
        s == 200 and "http" not in (d.get("data") or d).get("paused", []),
        f"status={s}",
    )
    check("claim works after resume", app.claim(Q.HTTP) is not None)
    s, _ = call("GET", "/v1/workers", read_tok)
    check("/v1/workers stays unsupported (404): no genuine data source", s == 404, f"status={s}")
    s, _ = call("GET", "/v1/failures/stats", read_tok)
    check("/v1/failures/stats stays unsupported (404)", s == 404, f"status={s}")

    # ACL: the identity the HTTP layer used was denied nothing it needed ...
    legit = [e for e in admin.acl_log() if e["username"] == "ops"]
    check(
        "ACL log: zero denials for `ops` during all authorized HTTP operations",
        not legit,
        f"denials={len(legit)}",
    )
    # ... and cannot do more than intended, with the SAME credentials
    negatives = {
        "SET arbitrary key": lambda: ops_c.set("x", "1"),
        "DEL a frontier key": lambda: ops_c.delete(f"{NS}:fr:q:http"),
        "HSET outside paused": lambda: ops_c.hset(f"{NS}:fr:other", "a", "1"),
        "write an event stream": lambda: ops_c.xadd("events:x", {"a": "1"}),
        "read fingerprinter keys": lambda: ops_c.get("fp:target"),
        "EVAL": lambda: ops_c.eval("return 1", 0),
        "FLUSHALL": lambda: ops_c.flushall(),
        "KEYS": lambda: ops_c.keys("*"),
        "CONFIG GET": lambda: ops_c.config_get("*"),
        "ACL LIST": lambda: ops_c.execute_command("ACL", "LIST"),
    }
    for label, fn in negatives.items():
        try:
            fn()
            check(f"negative control denied: {label}", False, "was allowed")
        except redis.exceptions.NoPermissionError:
            check(f"negative control denied: {label}", True)
    check("anonymous/default user disabled", _noauth_denied(PORT))
finally:
    subprocess.run(["docker", "rm", "-f", NAME], capture_output=True, check=False)
    for p in tmp.glob("*"):
        p.unlink()
    tmp.rmdir()
failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
raise SystemExit(1 if failed else 0)
