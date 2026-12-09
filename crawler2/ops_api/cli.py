# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""``crawler2-ops``: ``serve`` the operational API, or ``token`` to issue a bearer token.

    crawler2-ops token --tokens secrets/ops_tokens.json --name control-center --scope ops:read --scope ops:control
    crawler2-ops serve --tokens secrets/ops_tokens.json [--host 127.0.0.1 --port 8765] [--tls-cert C --tls-key K]

Identities (environment, never argv): the reader is the normal ``CRAWLER2_SCYLLA__*`` settings (use the reader role).
The optional review-status writer is ``CRAWLER2_OPS_WRITER_USERNAME`` / ``CRAWLER2_OPS_WRITER_PASSWORD`` (the app role).
The sandbox reset is off unless ``CRAWLER2_OPS_SANDBOX_KEYSPACE`` and ``CRAWLER2_OPS_SANDBOX_REDIS_NAMESPACE`` are set.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any
from pathlib import Path

import structlog
from pydantic import SecretStr

from crawler2.core.configuration import Settings
from crawler2.core.worker_registry import WorkerRegistry
from crawler2.evidence.store import ScyllaEvidenceStore
from crawler2.frontier.redis import RedisFrontier
from crawler2.frontier.redis.frontier import connect_redis
from crawler2.frontier.runlimits import RunLimits
from crawler2.ops_api.auth import SCOPES, TokenStore, issue_token
from crawler2.ops_api.backend import CombinedBackend, ScyllaOpsBackend
from crawler2.ops_api.crawldata_backend import CrawlDataBackend
from crawler2.ops_api.evidence_backend import EvidenceOpsBackend
from crawler2.ops_api.redis_backend import RedisOpsBackend
from crawler2.ops_api.sandbox import SandboxConfig, SandboxResetter, delete_redis_namespace
from crawler2.ops_api.server import build_server
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage

log = structlog.get_logger("crawler2.ops_api")


def _writer(settings: Settings) -> ScyllaStorage | None:
    user, password = (
        os.environ.get("CRAWLER2_OPS_WRITER_USERNAME"),
        os.environ.get("CRAWLER2_OPS_WRITER_PASSWORD"),
    )
    if not user:
        return None
    scylla = settings.scylla.model_copy(
        update={"username": user, "password": SecretStr(password or "")}
    )
    return ScyllaStorage.open(scylla, instance="ops-api-writer")


def _sandbox(settings: Settings) -> SandboxResetter | None:
    keyspace = os.environ.get("CRAWLER2_OPS_SANDBOX_KEYSPACE")
    namespace = os.environ.get("CRAWLER2_OPS_SANDBOX_REDIS_NAMESPACE")
    if not keyspace or not namespace:
        return None
    config = SandboxConfig(keyspace, namespace, settings.scylla.keyspace, settings.redis.namespace)
    config.validate()
    sandbox_scylla = settings.scylla.model_copy(
        update={
            "keyspace": keyspace,
            "username": os.environ.get("CRAWLER2_OPS_SANDBOX_USERNAME", settings.scylla.username),
            "password": SecretStr(os.environ.get("CRAWLER2_OPS_SANDBOX_PASSWORD", ""))
            if os.environ.get("CRAWLER2_OPS_SANDBOX_USERNAME")
            else settings.scylla.password,
        }
    )

    def recreate(ks: str) -> None:
        # Fully qualified statements only; connect() never issues USE, so one session serves both steps.
        session = ScyllaSession.connect(sandbox_scylla, keyspace=ks)
        try:
            session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
            Migrator(session, sandbox_scylla, applied_by="ops-api-reset").migrate()
        finally:
            session.close()

    def delete_ns(ns: str) -> int:
        import redis

        client = redis.Redis(
            host=settings.redis.host,
            port=settings.redis.port,
            db=settings.redis.db,
            username=os.environ.get("CRAWLER2_OPS_SANDBOX_REDIS_USERNAME"),
            password=os.environ.get("CRAWLER2_OPS_SANDBOX_REDIS_PASSWORD"),
        )
        return delete_redis_namespace(client, ns)

    return SandboxResetter(config, recreate_keyspace=recreate, delete_namespace=delete_ns)


def _objects(settings: Settings) -> Callable[[], Any] | None:
    """Factory for a short-lived read-only object store, used only to show stored page text; None when MinIO credentials are not configured."""
    from crawler2.storage.objectstore.s3 import S3ObjectStore

    if settings.minio.access_key is None or settings.minio.secret_key is None:
        return None
    return lambda: S3ObjectStore(settings.minio, scratch_dir=settings.scratch_dir)


def _minio_check(settings: Settings) -> Callable[[], None]:
    """Read-only bucket probe with the service's own MinIO identity and a short, bounded timeout."""
    from crawler2.ops_api.readiness import DependencyProblemError
    from crawler2.storage.objectstore.s3 import S3ObjectStore

    short = settings.minio.model_copy(
        update={"request_timeout_s": min(settings.minio.request_timeout_s, 5.0)}
    )

    def check() -> None:
        if short.access_key is None or short.secret_key is None:
            raise DependencyProblemError("not_configured")
        store = S3ObjectStore(short, scratch_dir=settings.scratch_dir)
        try:
            status = store.head_bucket()
        finally:
            store.close()
        if status == 200:
            return
        if status in (401, 403):
            raise DependencyProblemError("access_denied")
        if status == 404:
            raise DependencyProblemError("bucket_missing")
        raise DependencyProblemError("unexpected_response")

    return check


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crawler2-ops", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    tok = sub.add_parser(
        "token", help="issue a bearer token (printed once; only its hash is stored)"
    )
    tok.add_argument("--tokens", type=Path, required=True)
    tok.add_argument("--name", required=True)
    tok.add_argument("--scope", action="append", required=True, choices=sorted(SCOPES))
    srv = sub.add_parser("serve", help="run the HTTP service")
    srv.add_argument("--tokens", type=Path, required=True)
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8765)
    srv.add_argument("--tls-cert")
    srv.add_argument("--tls-key")
    args = parser.parse_args(argv)

    if args.command == "token":
        print(issue_token(args.tokens, args.name, set(args.scope)))
        return 0

    settings = Settings()
    reader = ScyllaStorage.open(settings.scylla, instance="ops-api")
    scylla_backend = ScyllaOpsBackend(
        reader,
        writer=_writer(settings),
        migrator_settings=settings.scylla,
        sandbox=_sandbox(settings),
    )
    redis_client = connect_redis(settings.redis)
    frontier = RedisFrontier(redis_client, settings.frontier, namespace=settings.redis.namespace)
    backend = CombinedBackend(
        scylla_backend,
        RedisOpsBackend(
            frontier,
            strict=settings.workers.fetch.strict,
            registry=WorkerRegistry(redis_client, namespace=settings.redis.namespace),
            run_limits=RunLimits(redis_client, frontier, namespace=settings.redis.namespace),
        ),
        minio_check=_minio_check(settings),
        evidence=EvidenceOpsBackend(ScyllaEvidenceStore(reader.session), reader.evidence),
        crawldata=CrawlDataBackend(reader.session, objects=_objects(settings)),
    )
    server = build_server(
        backend,
        TokenStore.load(args.tokens),
        host=args.host,
        port=args.port,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
    )
    log.info("ops.listening", host=args.host, port=args.port, tls=bool(args.tls_cert))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        reader.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
