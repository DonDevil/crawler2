# ruff: noqa: E501, S101, S108, S603  (a standalone evidence script: long prose lines, asserts as checks, fixed commands)
"""Fingerprinter V2 event-bus Redis ACL verification on a THROWAWAY Redis (Current Phase 5, 5.4).

What it does (nothing here touches a real deployment; passwords are generated per run, kept in a 0700
directory on /mnt/data, never printed, and removed at the end):

 1. start redis:7.4.2 with an ACL file: ``default off`` (so nothing can fall back to an unauthenticated or
    default login), ``admin`` (used only by this script), ``fp_disc`` (scoped keys, broad commands) ;
 2. DISCOVERY: run the Fingerprinter V2 event-bus tests as ``fp_disc``; read ``INFO commandstats`` to get the
    exact commands the code issued (including the commands inside its Lua scripts);
 3. build ``fp_v2``: ``-@all`` + exactly those commands, key patterns scoped to the fingerprinter's namespace
    (coordination keys R/W; its own four streams R/W; crawler2's ``encode.requested.v1`` READ-ONLY), no pub/sub;
 4. ENFORCEMENT: rerun the same tests as ``fp_v2``; ACL LOG must hold no denial for it;
 5. NEGATIVE controls as ``fp_v2``: prohibited commands, unrelated keys, writes to the crawler's stream, pub/sub;
 6. NO-FALLBACK control: the same tests with the password but NO username must fail to authenticate.

The Fingerprinter code under test is the ``fp/credential-support`` branch (``RedisConfig.username``), cloned
separately at FP_DIR; the benchmark checkout of the fingerprinter is never touched.

    env/bin/python benchmarks/p5-redis-acl/fp_v2_acl_probe.py [FP_DIR]
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import redis

ROOT = Path(__file__).resolve().parents[2]
FP_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "/mnt/data/fp-cred-review")
FP_PY = Path.home() / "anti_piracy/fingerprinter/env/bin/python"
IMAGE = "docker.io/library/redis:7.4.2-alpine"
NAME, PORT = "c2-fpv2-acl", 16398
FOCUSED = [f"tests/v2/test_{n}.py" for n in ("intake", "events", "requests", "commit", "targets")]
FULL = [
    "tests/v2",
    "--deselect",
    "tests/v2/test_precision_tp3.py",
]  # the whole V2 suite (tp3 needs a precision corpus)
TESTS = FOCUSED
# Allowed because the SOURCE issues them, though no test reaches them (recorded as static, not observed).
STATIC_COMMANDS = {
    "xpending": "publish.py: coord.client.xpending(...) for a stream's consumer groups"
}
OWN_STREAMS = (
    "representation.ready.v1",
    "encode.failed.v1",
    "target.registered.v1",
    "target.retired.v1",
    "match.found.v1",  # matching.py
)
INTAKE = "encode.requested.v1"
# Used only by the test fixtures (cleanup scan, a simulated downstream consumer group) and by the tests
# that play crawler2 (XADD to the intake stream). Verified against the source below, never granted to production.
TEST_ONLY_COMMANDS = ("scan", "xack", "xdel", "xgroup|create", "xreadgroup")
SCRIPT_SIDE_COMMANDS = {
    "acl|log",
    "config|resetstat",
    "auth",
    "hello",
}  # this script's admin / not ACL-blockable


def scoping(coord: str, streams: str) -> str:
    """ACL key/channel scope: coordination keys, own streams read-write, crawler2's intake stream read-only."""
    own = " ".join(f"%RW~{streams}{s}" for s in OWN_STREAMS)
    return f"~{coord}* {own} %R~{streams}{INTAKE} resetchannels"


# Test run prefixes are per-test tags (``fpit:<tag>:``, ``fpit-events:<tag>:``): the glob covers any tag.
TEST_SCOPE = scoping("fpit:", "fpit-events:*:")
PROD_SCOPE = scoping(
    "fp:", "events:"
)  # production defaults of RedisConfig (prefix fp:, stream_prefix events:)


def sh(*cmd: str, check: bool = True, **kw: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=check, **kw)  # type: ignore[arg-type]


def admin_client(pw: str) -> redis.Redis:
    return redis.Redis(
        host="127.0.0.1", port=PORT, username="admin", password=pw, decode_responses=True
    )


def run_tests(
    user: str | None, password: str, label: str, tests: list[str] | None = None
) -> dict[str, object]:
    stack_env = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            stack_env[k.strip()] = v.strip()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FINGERPRINTER_", "CRAWLER2_"))}
    env.update(
        RUN_P9_INTEGRATION="1",
        PYTHONPATH=str(FP_DIR),
        FINGERPRINTER_SCYLLA__CONTACT_POINTS="127.0.0.1",
        FINGERPRINTER_SCYLLA__PORT="19042",
        FINGERPRINTER_SCYLLA__KEYSPACE="fingerprinter_it_p9",
        FINGERPRINTER_REDIS__HOST="127.0.0.1",
        FINGERPRINTER_REDIS__PORT=str(PORT),
        FINGERPRINTER_REDIS__PASSWORD=password,
        FINGERPRINTER_MINIO__ENDPOINT=f"127.0.0.1:{stack_env.get('MINIO_HOST_PORT', '19000')}",
        FINGERPRINTER_MINIO__ACCESS_KEY=stack_env["MINIO_ROOT_USER"],
        FINGERPRINTER_MINIO__SECRET_KEY=stack_env["MINIO_ROOT_PASSWORD"],
    )
    if user:
        env["FINGERPRINTER_REDIS__USERNAME"] = user
    t0 = time.time()
    p = subprocess.run(
        [str(FP_PY), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rf", *(tests or TESTS)],
        cwd=FP_DIR, env=env, text=True, capture_output=True, timeout=1500, check=False,
    )  # fmt: skip
    summary = [ln for ln in p.stdout.splitlines() if re.search(r"\d+ (passed|failed|error)", ln)]
    fails = [ln[:160] for ln in p.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))]
    return {
        "label": label,
        "user": user or "(none: password only)",
        "summary": summary[-1] if summary else "no summary",
        "failed": fails[:12],
        "seconds": round(time.time() - t0),
    }


def commandstats(r: redis.Redis) -> list[str]:
    out = []
    for key, val in r.info("commandstats").items():
        if val.get("calls", 0) > 0:
            out.append(key.removeprefix("cmdstat_"))
    return sorted(out)


def denials(r: redis.Redis, user: str) -> list[dict[str, object]]:
    rows = [e for e in r.acl_log() if e.get("username") == user]
    return [
        {k: e[k] for k in ("reason", "context", "object")} | {"count": e["count"]} for e in rows
    ]


def main() -> int:
    evidence: dict[str, object] = {
        "when": datetime.now(UTC).isoformat(timespec="seconds"),
        "redis": IMAGE,
        "fingerprinter_code": sh(
            "git", "-C", str(FP_DIR), "log", "-1", "--format=%h %s"
        ).stdout.strip()[:90],
        "crawler2_commit": sh(
            "git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"
        ).stdout.strip(),
        "test_files": TESTS,
        "scope_test_run": TEST_SCOPE,
        "scope_production_prefixes": PROD_SCOPE,
    }
    tmp = Path(tempfile.mkdtemp(prefix="fpv2acl-", dir="/mnt/data"))
    tmp.chmod(0o700)
    pw = {
        u: secrets.token_urlsafe(24) for u in ("admin", "fp_disc", "fp_v2", "fp_v2_test", "fp_prod")
    }
    try:
        # the module under test must come from the credential-support clone, not the benchmark checkout
        mod = sh(
            str(FP_PY),
            "-c",
            "import fingerprinter;print(fingerprinter.__file__)",
            env={"PYTHONPATH": str(FP_DIR)},
            cwd="/tmp",
        ).stdout.strip()  # type: ignore[arg-type]
        evidence["fingerprinter_module_path_ok"] = mod.startswith(str(FP_DIR))
        assert evidence["fingerprinter_module_path_ok"], mod

        src_hits = sh(
            "grep",
            "-nE",
            r"scan_iter|\.scan\(|\.xack\(|\.xdel\(|xgroup|\.xreadgroup\(",
            *map(str, sorted((FP_DIR / "fingerprinter").glob("*.py"))),
            check=False,
        ).stdout.strip()
        evidence["test_only_commands_absent_from_fingerprinter_source"] = src_hits == ""
        assert src_hits == "", (
            "a 'test-only' command is used by the production source:\n" + src_hits
        )

        def acl_file(final_cmds: list[str] | None) -> str:
            lines = ["user default off", f"user admin on >{pw['admin']} ~* &* +@all"]
            lines.append(
                f"user fp_disc on >{pw['fp_disc']} {TEST_SCOPE} %W~fpit-events:*:{INTAKE} -@all +@all -@admin -@dangerous"
            )
            if final_cmds is not None:
                cmds = " ".join(f"+{c}" for c in final_cmds)
                lines.append(f"user fp_v2 on >{pw['fp_v2']} {TEST_SCOPE} -@all {cmds}")
                test_cmds = " ".join(f"+{c}" for c in TEST_ONLY_COMMANDS)
                lines.append(  # production grant + the test-only additions (simulated crawler writes to the intake stream)
                    f"user fp_v2_test on >{pw['fp_v2_test']} {TEST_SCOPE} %W~fpit-events:*:{INTAKE} -@all {cmds} {test_cmds}"
                )
                lines.append(f"user fp_prod on >{pw['fp_prod']} {PROD_SCOPE} -@all {cmds}")
            return "\n".join(lines) + "\n"

        acl_path = tmp / "users.acl"
        sh("docker", "rm", "-f", NAME, check=False)

        def start(final_cmds: list[str] | None) -> None:
            sh("docker", "rm", "-f", NAME, check=False)
            acl_path.write_text(acl_file(final_cmds))
            acl_path.chmod(
                0o644
            )  # the container's redis user must read it; the 0700 parent dir keeps others out
            sh("docker", "run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:6379", "-v", f"{acl_path}:/etc/redis/users.acl:ro",
               IMAGE, "redis-server", "--aclfile", "/etc/redis/users.acl", "--appendonly", "no")  # fmt: skip
            for _ in range(40):
                try:
                    admin_client(pw["admin"]).ping()
                    return
                except redis.RedisError:
                    time.sleep(0.25)
            raise RuntimeError("redis did not start")

        # 1+2. discovery
        start(None)
        a = admin_client(pw["admin"])
        evidence["default_user_login_rejected"] = False
        try:
            redis.Redis(host="127.0.0.1", port=PORT, decode_responses=True).ping()
        except redis.AuthenticationError:
            evidence["default_user_login_rejected"] = True
        a.config_resetstat()
        a.acl_log_reset()
        disc = run_tests(
            "fp_disc",
            pw["fp_disc"],
            "discovery as fp_disc (broad commands, scoped keys), whole V2 suite",
            tests=FULL,
        )
        used = commandstats(a)
        evidence["discovery_run"] = disc
        evidence["discovery_denials"] = denials(a, "fp_disc")
        observed = [c for c in used if c not in SCRIPT_SIDE_COMMANDS]
        allow = sorted({c for c in observed if c not in TEST_ONLY_COMMANDS} | set(STATIC_COMMANDS))
        evidence["static_only_commands"] = {
            c: why for c, why in STATIC_COMMANDS.items() if c not in observed
        }
        evidence["commands_observed_in_the_run"] = observed
        evidence["test_only_commands"] = [c for c in observed if c in TEST_ONLY_COMMANDS]
        evidence["production_allowlist"] = allow

        # 3+4. enforcement under the explicit allowlist
        start(allow)
        a = admin_client(pw["admin"])
        a.acl_log_reset()
        prod = run_tests(
            "fp_v2",
            pw["fp_v2"],
            "production allowlist only (tests that simulate crawler2/consumers may fail)",
        )
        evidence["production_only_run"] = prod
        d_prod = denials(a, "fp_v2")
        evidence["production_only_denials_by_kind"] = {
            "intake_stream_write_or_trim": sum(
                1 for d in d_prod if str(d["object"]).endswith(INTAKE)
            ),
            "test_only_commands": sum(
                1 for d in d_prod if d["reason"] == "command" and d["object"] in TEST_ONLY_COMMANDS
            ),
            "other": [
                d
                for d in d_prod
                if not (str(d["object"]).endswith(INTAKE) or d["object"] in TEST_ONLY_COMMANDS)
            ],
        }
        a.acl_log_reset()
        enf = run_tests(
            "fp_v2_test",
            pw["fp_v2_test"],
            "enforcement: production allowlist + test-only grants, whole V2 suite",
            tests=FULL,
        )
        evidence["enforcement_run"] = enf
        evidence["enforcement_denials"] = denials(a, "fp_v2_test")
        a.acl_log_reset()

        # 6. no-fallback control: password but no username -> the (disabled) default user -> must not authenticate
        a.config_resetstat()
        nof = run_tests(
            None,
            pw["fp_v2"],
            "control: password only, no username",
            tests=["tests/v2/test_events.py"],
        )
        evidence["no_username_control"] = nof
        evidence["no_username_commands_executed"] = commandstats(a)

        # 5. negative controls, as fp_v2 (test prefixes) and fp_prod (production prefixes)
        neg: list[dict[str, object]] = []

        def probe(user: str, label: str, *cmd: str, expect_denied: bool = True) -> None:
            c = redis.Redis(
                host="127.0.0.1", port=PORT, username=user, password=pw[user], decode_responses=True
            )
            try:
                c.execute_command(*cmd)
                got = "allowed"
            except redis.exceptions.NoPermissionError:
                got = "denied"
            except (
                redis.ResponseError
            ) as exc:  # allowed by ACL, then rejected by the command itself (e.g. wrong type)
                got = f"allowed ({str(exc)[:40]})"
            ok = (got == "denied") == expect_denied
            neg.append(
                {
                    "user": user,
                    "probe": label,
                    "result": got,
                    "expected": "denied" if expect_denied else "allowed",
                    "ok": ok,
                }
            )

        for user, ck, sk in (("fp_v2", "fpit:x:", "fpit-events:x:"), ("fp_prod", "fp:", "events:")):
            for cmd in (
                "FLUSHALL",
                "FLUSHDB",
                "KEYS *",
                "CONFIG GET *",
                "ACL LIST",
                "SHUTDOWN",
                "SAVE",
            ):
                probe(user, cmd, *cmd.split())
            dry = a.execute_command(
                "ACL", "DRYRUN", user, "DEBUG", "SLEEP", "0"
            )  # DEBUG is also disabled by server config
            neg.append(
                {
                    "user": user,
                    "probe": "DEBUG SLEEP 0 (ACL DRYRUN)",
                    "result": "denied" if dry != "OK" else "allowed",
                    "expected": "denied",
                    "ok": dry != "OK",
                }
            )
            probe(user, "SET other:key", "SET", "other:key", "1")
            probe(user, "GET other:key", "GET", "other:key")
            probe(user, f"SET {ck}ok (own namespace)", "SET", f"{ck}ok", "1", expect_denied=False)
            probe(
                user,
                f"XADD {sk}representation.ready.v1 (own stream)",
                "XADD",
                f"{sk}representation.ready.v1",
                "*",
                "k",
                "v",
                expect_denied=False,
            )
            probe(
                user,
                f"XADD {sk}{INTAKE} (crawler's stream: write)",
                "XADD",
                f"{sk}{INTAKE}",
                "*",
                "k",
                "v",
            )
            probe(
                user,
                f"XTRIM {sk}{INTAKE} (crawler's stream: trim)",
                "XTRIM",
                f"{sk}{INTAKE}",
                "MAXLEN",
                "0",
            )
            probe(user, f"DEL {sk}{INTAKE} (crawler's stream)", "DEL", f"{sk}{INTAKE}")
            probe(
                user,
                f"XRANGE {sk}{INTAKE} (crawler's stream: read)",
                "XRANGE",
                f"{sk}{INTAKE}",
                "-",
                "+",
                expect_denied=False,
            )
            probe(user, f"XADD {sk}unknown.stream", "XADD", f"{sk}unknown.stream", "*", "k", "v")
            probe(user, "PUBLISH ch msg", "PUBLISH", "ch", "msg")
        evidence["negative_controls"] = neg
        evidence["negative_controls_all_ok"] = all(n["ok"] for n in neg)

        evidence["verdict"] = {
            "production_allowlist_plus_test_grants_clean": " failed" not in str(enf["summary"])
            and not evidence["enforcement_denials"],
            "production_only_denials_all_explained": not evidence[
                "production_only_denials_by_kind"
            ]["other"],
            "no_fallback": "passed" not in str(nof["summary"])
            or " failed" in str(nof["summary"])
            or "error" in str(nof["summary"]),
            "default_login_rejected": evidence["default_user_login_rejected"],
            "negative_controls_all_ok": evidence["negative_controls_all_ok"],
        }
    finally:
        sh("docker", "rm", "-f", NAME, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
    out_dir = ROOT / "benchmarks/p5-redis-acl/evidence"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"fp-v2-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    text = json.dumps(evidence, indent=1, default=str) + "\n"
    assert not any(v in text for v in pw.values()), "a generated password reached the evidence"
    out.write_text(text)
    print(json.dumps(evidence["verdict"], indent=1))
    print("evidence:", out.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
