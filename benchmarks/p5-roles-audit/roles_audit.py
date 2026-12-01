# ruff: noqa: E402, E501, BLE001, S603, S608
"""Scylla service-role audit (Phase 5) on the ISOLATED TLS node only, with a throwaway keyspace and throwaway roles.

Provisions {admin, migrator, app, reader} with ``deploy/secure/provision-scylla-roles.sh`` under the prefix ``aud_`` and a
fresh keyspace, then drives each role through a matrix of real operations over verified TLS. Never touches c2_xhost or the
live node; every role and the keyspace are dropped at the end. Passwords are random, live in a 0700 temp dir, never printed.
Usage: python -I benchmarks/p5-roles-audit/roles_audit.py OUT.json    env: CRAWLER2_SCYLLA__* (TLS) + ADMIN_PASSWORD (the node's superuser `cassandra`)
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.ids import CorrelationId
from cassandra import AuthenticationFailed, Unauthorized
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster, NoHostAvailable
from cassandra.query import SimpleStatement

from crawler2.core.configuration import Settings
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.review_candidates import ReviewCandidate
from tests.fixtures.contracts import fetch_attempt, url

HOST = os.environ["CRAWLER2_SCYLLA__CONTACT_POINTS"]
PORT = int(os.environ["CRAWLER2_SCYLLA__PORT"])
CA = os.environ["CRAWLER2_SCYLLA__TLS_CA_FILE"]
CONTAINER = "scylla-tls-xhost"
PREFIX = "aud_"
OTHER_KS = "c2_xhost"  # exists on the node; a role of the audit must NOT reach it
ks = f"aud_{uuid.uuid4().hex[:8]}"
tmp = Path(tempfile.mkdtemp(prefix="roles-audit-"))
tmp.chmod(0o700)
pws = {r: secrets.token_hex(16) for r in ("admin", "migrator", "app", "reader")}
for r, p in pws.items():
    (tmp / f"scylla_{r}_password").write_text(p)
(tmp / "bootstrap").write_text(os.environ["ADMIN_PASSWORD"])
(tmp / "bootstrap").chmod(0o600)


def connect(user: str, password: str, keyspace: str | None = None):
    ctx = ssl.create_default_context(cafile=CA)
    ctx.check_hostname = True
    cl = Cluster(
        [HOST], port=PORT, ssl_context=ctx, auth_provider=PlainTextAuthProvider(user, password)
    )
    return cl, cl.connect(keyspace) if keyspace else cl.connect()


def attempt(session, cql: str, params=None) -> str:
    try:
        session.execute(SimpleStatement(cql), params, timeout=30)
        return "OK"
    except Unauthorized:
        return "DENIED"
    except Exception as exc:
        return f"ERR:{type(exc).__name__}:{str(exc)[:70]}"


results: dict = {
    "keyspace": ks,
    "node": CONTAINER,
    "roles": {},
    "at": datetime.now(UTC).isoformat(),
}
admin_cl, admin_s = connect("cassandra", os.environ["ADMIN_PASSWORD"])
try:
    admin_s.execute(
        f"CREATE KEYSPACE {ks} WITH replication = {{'class':'SimpleStrategy','replication_factor':1}}"
    )
    env = {
        **os.environ,
        "SCYLLA_CONTAINER": CONTAINER,
        "KEYSPACE": ks,
        "BOOTSTRAP_USER": "cassandra",
        "BOOTSTRAP_PASSWORD_FILE": str(tmp / "bootstrap"),
        "SECRETS_DIR": str(tmp),
        "ROLE_PREFIX": PREFIX,
        "CQL_HOST": os.environ.get("CQL_HOST", ""),
    }
    subprocess.run(
        [str(ROOT / "deploy/secure/provision-scylla-roles.sh"), "--tls"],
        check=True,
        env=env,
        capture_output=True,
        cwd=ROOT,
    )
    # second run = idempotence of the provisioning script
    again = subprocess.run(
        [str(ROOT / "deploy/secure/provision-scylla-roles.sh"), "--tls"],
        env=env,
        capture_output=True,
        cwd=ROOT,
    )
    results["provisioning_rerun_ok"] = again.returncode == 0

    def settings_for(role: str) -> Settings:
        os.environ["CRAWLER2_SCYLLA__USERNAME"] = PREFIX + role
        os.environ["CRAWLER2_SCYLLA__PASSWORD"] = pws[role]
        return Settings()

    # ---- migrator: applies the whole schema with no superuser ----
    ms = settings_for("migrator")
    sess = ScyllaSession.connect(ms.scylla, keyspace=ks)
    applied = Migrator(sess, ms.scylla, applied_by="roles-audit").migrate()
    results["migrator_applied_versions"] = (
        [applied[0], applied[-1], len(applied)] if applied else []
    )
    sess.close()
    cl, s = connect(PREFIX + "migrator", pws["migrator"], ks)
    results["roles"]["migrator"] = {
        "create_keyspace": attempt(
            s,
            "CREATE KEYSPACE aud_x WITH replication = {'class':'SimpleStrategy','replication_factor':1}",
        ),
        "create_table_in_ks": attempt(
            s, f"CREATE TABLE IF NOT EXISTS {ks}.aud_probe (k int PRIMARY KEY)"
        ),
        "alter_table_in_ks": attempt(s, f"ALTER TABLE {ks}.aud_probe ADD v int"),
        "drop_table": attempt(s, f"DROP TABLE {ks}.aud_probe"),
        "drop_keyspace": attempt(s, f"DROP KEYSPACE {ks}"),
        "create_role": attempt(s, "CREATE ROLE aud_evil WITH PASSWORD='x' AND LOGIN=true"),
        "select_other_keyspace": attempt(s, f"SELECT * FROM {OTHER_KS}.schema_migrations LIMIT 1"),
        "select_own": attempt(s, f"SELECT * FROM {ks}.schema_migrations LIMIT 1"),
    }
    cl.shutdown()

    # ---- app: runtime path through the real repositories, then the denial matrix ----
    as_ = settings_for("app")
    sess = ScyllaSession.connect(as_.scylla, keyspace=ks)
    st = ScyllaStorage.over(sess)
    target = url("/aud/1", host="aud.example")
    fa = fetch_attempt(target, seed="aud-1")
    corr_id = CorrelationId.new()
    corr = corr_id.uuid.hex
    st.fetch_attempts.record(fa, correlation_id=corr_id, attempt_number=1)
    st.review_candidates.record(
        ReviewCandidate(
            link_id="aud#1",
            origin_page_url="https://aud.example/w",
            candidate_url="https://m.example/g",
            origin_domain="aud.example",
            candidate_domain="m.example",
            strict_mode="external_strict",
            classification_confidence=0.4,
            classification_reasons=("x",),
            correlation_id=f"cor_{corr}",
            attempt_id=fa.fetch_attempt_id.uuid,
            attempt_number=1,
        ),
        observed_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    readback = (
        st.fetch_attempts.get(fa.fetch_attempt_id) is not None
        and len(st.fetch_attempts.for_correlation(corr_id)) == 1
    )
    sess.close()
    cl, s = connect(PREFIX + "app", pws["app"], ks)
    results["roles"]["app"] = {
        "repository_write_and_readback_incl_V012_table": readback,
        "create_table": attempt(s, f"CREATE TABLE {ks}.aud_app (k int PRIMARY KEY)"),
        "alter_table": attempt(s, f"ALTER TABLE {ks}.fetch_attempts ADD aud_col int"),
        "drop_table": attempt(s, f"DROP TABLE {ks}.fetch_attempts"),
        "create_keyspace": attempt(
            s,
            "CREATE KEYSPACE aud_y WITH replication = {'class':'SimpleStrategy','replication_factor':1}",
        ),
        "create_role": attempt(s, "CREATE ROLE aud_evil2 WITH PASSWORD='x' AND LOGIN=true"),
        "grant_to_self": attempt(s, f"GRANT ALL ON KEYSPACE {ks} TO {PREFIX}app"),
        "select_other_keyspace": attempt(s, f"SELECT * FROM {OTHER_KS}.schema_migrations LIMIT 1"),
        "insert_other_keyspace": attempt(
            s, f"INSERT INTO {OTHER_KS}.schema_migrations (version) VALUES (999)"
        ),
        "delete_own_row (MODIFY)": attempt(
            s,
            f"DELETE FROM {ks}.fetch_attempts WHERE fetch_attempt_id = {fa.fetch_attempt_id.uuid}",
        ),
        "truncate_own_table (known: MODIFY suffices)": attempt(
            s, f"TRUNCATE {ks}.review_candidate_sightings"
        ),
        "list_all_roles_visible": attempt(s, "LIST ROLES"),
        "read_system_auth_roles": attempt(s, "SELECT role FROM system.roles"),
    }
    cl.shutdown()

    # ---- reader: read-only ----
    cl, s = connect(PREFIX + "reader", pws["reader"], ks)
    results["roles"]["reader"] = {
        "select_own": attempt(s, f"SELECT * FROM {ks}.fetch_attempts LIMIT 1"),
        "insert": attempt(
            s, f"INSERT INTO {ks}.schema_migrations (version, name) VALUES (998, 'x')"
        ),
        "delete": attempt(
            s, f"DELETE FROM {ks}.fetch_attempts WHERE fetch_attempt_id = {uuid.uuid4()}"
        ),
        "truncate": attempt(s, f"TRUNCATE {ks}.fetch_attempts"),
        "create_table": attempt(s, f"CREATE TABLE {ks}.aud_r (k int PRIMARY KEY)"),
        "select_other_keyspace": attempt(s, f"SELECT * FROM {OTHER_KS}.schema_migrations LIMIT 1"),
    }
    cl.shutdown()

    # ---- migrator ownership: Scylla gives a table's creator ALL permissions on it, beyond the keyspace grants ----
    cl, s = connect(PREFIX + "migrator", pws["migrator"], ks)
    results["roles"]["migrator"]["creator_ownership"] = {
        "grant_on_own_table_to_reader (AUTHORIZE)": attempt(
            s, f"GRANT MODIFY ON {ks}.schema_migrations TO {PREFIX}reader"
        ),
        "truncate_migrated_table": attempt(s, f"TRUNCATE {ks}.review_candidate_sightings"),
        "drop_migrated_table": attempt(s, f"DROP TABLE {ks}.review_candidates"),
    }
    cl.shutdown()

    # ---- admin (superuser) and the retired default role ----
    cl, s = connect(PREFIX + "admin", pws["admin"])
    rows = list(
        s.execute(f"SELECT is_superuser, can_login FROM system.roles WHERE role = '{PREFIX}admin'")
    )
    results["roles"]["admin"] = {
        "superuser": bool(rows and rows[0].is_superuser),
        "can_login": bool(rows and rows[0].can_login),
    }
    cl.shutdown()
    bad = {}
    for label, (u, p) in {
        "wrong_password": (PREFIX + "app", "wrong"),
        "unknown_role": ("aud_nobody", "x"),
    }.items():
        try:
            c2, _ = connect(u, p)
            c2.shutdown()
            bad[label] = "CONNECTED (BAD)"
        except (AuthenticationFailed, NoHostAvailable):
            bad[label] = "refused"
    results["login_negative_controls"] = bad
finally:
    for r in ("admin", "migrator", "app", "reader", "evil", "evil2"):
        admin_s.execute(f"DROP ROLE IF EXISTS {PREFIX}{r}")
    admin_s.execute(f"DROP KEYSPACE IF EXISTS {ks}")
    for k in ("aud_x", "aud_y"):
        admin_s.execute(f"DROP KEYSPACE IF EXISTS {k}")
    left = [
        r.role
        for r in admin_s.execute("SELECT role FROM system.roles")
        if r.role.startswith(PREFIX)
    ]
    results["cleanup_roles_left"] = left
    admin_cl.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
    Path(sys.argv[1]).write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=1))
