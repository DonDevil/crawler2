# ruff: noqa: E501  (standalone evidence script)
"""Verify the `ops` Redis ACL user against a throwaway Redis loaded with the RENDERED template.

usage: ops_user_probe.py SECRETS_DIR PORT   (passwords are read from files and never printed)
Seeds one task as the crawler2 app user, then runs the real RedisOpsBackend as `ops` and probes denials.
"""

import sys
from pathlib import Path

import redis

from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictSettings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier
from crawler2.ops_api.redis_backend import RedisOpsBackend

d, port = Path(sys.argv[1]), int(sys.argv[2])
pw = lambda n: (d / n).read_text().strip()  # noqa: E731


def client(user: str, password: str) -> redis.Redis:
    return redis.Redis(
        host="127.0.0.1", port=port, username=user, password=password, decode_responses=True
    )


cfg = Settings().frontier
app = RedisFrontier(client("crawler2", pw("redis_app_password")), cfg, namespace="crawler2")
ops_client = client("ops", pw("redis_ops_password"))
ops = RedisOpsBackend(RedisFrontier(ops_client, cfg, namespace="crawler2"), strict=StrictSettings())
admin = client("operator", pw("redis_operator_password"))
admin.acl_log_reset()
admin.config_resetstat()

from tests.integration.frontier.conftest import url  # noqa: E402

app.admit(Admission(url("ops", 1)))
res: dict[str, object] = {}
res["status"] = ops.frontier_status()["queues"]["http"]
res["dead_letters"] = ops.dead_letters(5)["returned"]
res["pause"] = ops.pause("http", "probe", "probe")["paused"]
from crawler2.core.configuration import ExecutionQueue as Q  # noqa: E402

res["claim_blocked_while_paused"] = app.claim(Q.HTTP) is None
res["resume"] = ops.resume("http", "probe")["paused"]
res["claim_after_resume"] = app.claim(Q.HTTP) is not None
denials_in_use = [
    e["reason"] + ":" + e["object"] for e in admin.acl_log() if e["username"] == "ops"
]
res["denials_during_real_use"] = denials_in_use

neg = {
    "FLUSHALL": lambda: ops_client.flushall(),
    "KEYS": lambda: ops_client.keys("*"),
    "SCAN": lambda: list(ops_client.scan_iter(match="crawler2:fr:*")),
    "CONFIG GET": lambda: ops_client.config_get("*"),
    "ACL LIST": lambda: ops_client.acl_list(),
    "EVALSHA": lambda: ops_client.evalsha("0" * 40, 0),
    "EVAL": lambda: ops_client.eval("return 1", 0),
    "PUBLISH": lambda: ops_client.publish("x", "y"),
    "XADD events stream": lambda: ops_client.xadd("events:match.found.v1", {"a": "b"}),
    "XRANGE events stream": lambda: ops_client.xrange("events:match.found.v1"),
    "SET fr key": lambda: ops_client.set("crawler2:fr:depth", "1"),
    "HSET other fr hash": lambda: ops_client.hset("crawler2:fr:stats", "x", "1"),
    "HDEL other fr hash": lambda: ops_client.hdel("crawler2:fr:stats", "x"),
    "DEL fr key": lambda: ops_client.delete("crawler2:fr:dead"),
    "HSET foreign key": lambda: ops_client.hset("other:x", "a", "b"),
    "HGETALL foreign key": lambda: ops_client.hgetall("fp:x"),
    "UNLINK paused": lambda: ops_client.unlink("crawler2:fr:paused"),
}
out = []
for name, fn in neg.items():
    try:
        fn()
        out.append((name, "ALLOWED"))
    except redis.exceptions.NoPermissionError:
        out.append((name, "denied"))
    except Exception as e:  # noqa: BLE001
        out.append((name, f"other:{type(e).__name__}"))
res["negative_controls"] = out
res["allowed_writes_still_work_after_negatives"] = (
    ops_client.hset("crawler2:fr:paused", "*", "x") == 1
    and ops_client.hdel("crawler2:fr:paused", "*") == 1
)
for k, v in res.items():
    print(k, v)
bad = [n for n, r in out if r != "denied"]
ok = (
    not denials_in_use
    and not bad
    and res["claim_blocked_while_paused"]
    and res["claim_after_resume"]
)
print("VERDICT", "PASS" if ok else f"FAIL {bad}")
sys.exit(0 if ok else 1)
