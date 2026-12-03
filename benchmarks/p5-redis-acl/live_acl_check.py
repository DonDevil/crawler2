# ruff: noqa
"""LIVE Redis ACL check (127.0.0.1:16379, passwords read from ./secrets, never printed). Mutates only the `paused` hash (pause then resume).
    PYTHONPATH=. .venv/bin/python -I benchmarks/p5-redis-acl/live_acl_check.py
"""
import json, threading, tempfile, urllib.request, urllib.error
from pathlib import Path
import redis
from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictMode, StrictSettings
from crawler2.frontier.redis import RedisFrontier
from crawler2.ops_api.auth import TokenStore, issue_token
from crawler2.ops_api.redis_backend import RedisOpsBackend
from crawler2.ops_api.server import build_server
S = Path("secrets"); pw = lambda n: (S / n).read_text().strip()
def cl(u, p): return redis.Redis(host="127.0.0.1", port=16379, username=u, password=pw(p), decode_responses=True)
res = []
def chk(n, ok): res.append(ok); print(("PASS " if ok else "FAIL ") + n)
try: redis.Redis(host="127.0.0.1", port=16379).ping(); chk("anonymous denied", False)
except redis.exceptions.RedisError: chk("anonymous denied", True)
for u, p in (("crawler2","redis_app_password"),("monitor","redis_monitor_password"),("ops","redis_ops_password"),("fingerprinter","redis_fingerprinter_password")):
    try: cl(u,p).execute_command("CLIENT","ID"); chk(f"{u}: authenticates", True)
    except redis.exceptions.NoPermissionError: chk(f"{u}: authenticates (CLIENT ID not in its ACL = logged in, command denied)", True)
    except Exception as e: chk(f"{u}: authenticates ({type(e).__name__})", False)
try: redis.Redis(host="127.0.0.1", port=16379, username="crawler2", password="wrong").ping(); chk("wrong password rejected", False)
except redis.exceptions.AuthenticationError: chk("wrong password rejected", True)
adm = cl("operator","redis_operator_password"); adm.acl_log_reset()
ops = cl("ops","redis_ops_password"); app = cl("crawler2","redis_app_password"); fp = cl("fingerprinter","redis_fingerprinter_password")
neg = {"ops SET": lambda: ops.set("x","1"), "ops FLUSHALL": lambda: ops.flushall(), "ops KEYS": lambda: ops.keys("*"),
       "ops read fp:": lambda: ops.get("fp:t"), "app FLUSHALL": lambda: app.flushall(), "app CONFIG": lambda: app.config_get("*"),
       "app ACL LIST": lambda: app.execute_command("ACL","LIST"), "app read fp:": lambda: app.get("fp:t"),
       "fp FLUSHALL": lambda: fp.flushall(), "fp write crawler2 frontier key": lambda: fp.set("crawler2:fr:x","1"),
       "fp write crawler2 intake stream": lambda: fp.xadd("events:encode.requested.v1",{"a":"1"})}
for n, f in neg.items():
    try: f(); chk(f"denied: {n}", False)
    except redis.exceptions.NoPermissionError: chk(f"denied: {n}", True)
cfg = Settings().frontier
tmp = Path(tempfile.mkdtemp()); tp = tmp/"t.json"; tp.write_text('{"consumers": {}}'); tp.chmod(0o600)
rt = issue_token(tp,"r",{"ops:read"}); ct = issue_token(tp,"c",{"ops:read","ops:control"})
be = RedisOpsBackend(RedisFrontier(ops, cfg, namespace="crawler2"), strict=StrictSettings(mode=StrictMode.EXTERNAL_STRICT, allowed_domains=["filmhub.test"]))
srv = build_server(be, TokenStore.load(tp), host="127.0.0.1", port=18766); threading.Thread(target=srv.serve_forever, daemon=True).start()
def call(m, p, t, b=None):
    r = urllib.request.Request("http://127.0.0.1:18766"+p, method=m, data=json.dumps(b).encode() if b is not None else None)
    r.add_header("Content-Type","application/json")
    if t: r.add_header("Authorization","Bearer "+t)
    try:
        with urllib.request.urlopen(r, timeout=10) as x: return x.status, json.loads(x.read() or b"{}")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
chk("GET /v1/frontier 200", call("GET","/v1/frontier",rt)[0]==200)
chk("GET /v1/frontier/dead-letters 200", call("GET","/v1/frontier/dead-letters?limit=5",rt)[0]==200)
chk("GET /v1/config/strict 200", call("GET","/v1/config/strict",rt)[0]==200)
chk("POST /v1/pause read token 403", call("POST","/v1/pause",rt,{"queue":"http","reason":"p"})[0]==403)
chk("no token 401", call("GET","/v1/frontier",None)[0]==401)
chk("POST /v1/pause control 200", call("POST","/v1/pause",ct,{"queue":"http","reason":"live-acl-check"})[0]==200)
chk("POST /v1/resume control 200", call("POST","/v1/resume",ct,{"queue":"http"})[0]==200)
chk("/v1/workers 404", call("GET","/v1/workers",rt)[0]==404)
chk("/v1/failures/stats 404", call("GET","/v1/failures/stats",rt)[0]==404)
den = [e for e in adm.acl_log(50) if e["username"]=="ops" and e["reason"]!="auth"]
# denials expected only from negative controls; legit ops activity must add none beyond the 4 ops negatives
print("ops denials logged:", len(den), "(4 negative controls expected)")
chk("ops denials == negative controls only", len(den)==4)
print(f"{sum(res)}/{len(res)} passed"); tp.unlink(); tmp.rmdir()
raise SystemExit(0 if all(res) else 1)
