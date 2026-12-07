"""``GET /v1/ready``: per-dependency readiness, reason codes, bounded time, no leaked internals."""

from __future__ import annotations

import http.server
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import redis
from cassandra import AuthenticationFailed, OperationTimedOut
from cassandra.cluster import NoHostAvailable
from pydantic import SecretStr

from crawler2.core.configuration import Settings
from crawler2.ops_api import readiness
from crawler2.ops_api.backend import CombinedBackend
from crawler2.ops_api.cli import _minio_check


def _ok() -> dict[str, Any]:
    return {}


def _raise(exc: BaseException) -> Callable[[], None]:
    def check() -> None:
        raise exc

    return check


# --- classification -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (redis.AuthenticationError("WRONGPASS hunter2"), "authentication_failed"),
        (redis.exceptions.NoPermissionError("NOPERM"), "access_denied"),
        (redis.ConnectionError("Connection refused 10.0.0.9"), "connection_failed"),
        (redis.TimeoutError("timed out"), "timeout"),
        (AuthenticationFailed("Bad credentials"), "authentication_failed"),
        (OperationTimedOut({}), "timeout"),
        (
            NoHostAvailable("x", {"10.0.0.1:9042": ssl.SSLCertVerificationError("bad cert")}),
            "tls_failed",
        ),
        (NoHostAvailable("x", {"10.0.0.1:9042": ConnectionRefusedError()}), "connection_failed"),
        (
            NoHostAvailable("x", {"10.0.0.1:9042": AuthenticationFailed("no")}),
            "authentication_failed",
        ),
        (ssl.SSLError("handshake"), "tls_failed"),
        (TimeoutError(), "timeout"),
        (ValueError("boom"), "error"),
    ],
)
def test_reason_codes(exc: BaseException, code: str) -> None:
    assert readiness.classify(exc) == code


def _wrapped() -> None:
    try:
        raise redis.AuthenticationError("x")
    except redis.AuthenticationError as inner:
        raise RuntimeError("frontier: wrapped") from inner


def test_reason_is_found_through_a_wrapped_cause() -> None:
    with pytest.raises(RuntimeError) as caught:
        _wrapped()
    assert readiness.classify(caught.value) == "authentication_failed"


# --- evaluation -----------------------------------------------------------------------------


def test_all_healthy() -> None:
    out = readiness.evaluate({"scylla": lambda: {"schema_version": 16}, "redis": _ok, "minio": _ok})
    assert out["status"] == "ready"
    assert out["dependencies"]["scylla"] == {"schema_version": 16, "status": "healthy"}
    assert out["dependencies"]["redis"] == {"status": "healthy"}


@pytest.mark.parametrize("down", ["scylla", "redis", "minio"])
def test_one_dependency_down_makes_service_not_ready(down: str) -> None:
    checks: dict[str, Callable[[], Any]] = {n: _ok for n in ("scylla", "redis", "minio")}
    checks[down] = _raise(ConnectionRefusedError("secret-host:9042"))
    out = readiness.evaluate(checks)
    assert out["status"] == "not_ready"
    assert out["dependencies"][down] == {"status": "unavailable", "reason": "connection_failed"}
    assert all(v["status"] == "healthy" for k, v in out["dependencies"].items() if k != down)


def test_several_down_and_no_message_leak() -> None:
    out = readiness.evaluate(
        {
            "scylla": _raise(AuthenticationFailed("user crawler2_app password hunter2")),
            "redis": _raise(redis.TimeoutError("10.1.2.3")),
            "minio": _ok,
        }
    )
    assert out["status"] == "not_ready"
    text = str(out)
    assert "hunter2" not in text
    assert "10.1.2.3" not in text
    assert out["dependencies"]["scylla"]["reason"] == "authentication_failed"
    assert out["dependencies"]["redis"]["reason"] == "timeout"


def test_status_override_for_outdated_schema() -> None:
    out = readiness.evaluate(
        {"scylla": lambda: {"status": "schema_outdated", "schema_up_to_date": False}}
    )
    assert out["status"] == "not_ready"
    assert out["dependencies"]["scylla"]["status"] == "schema_outdated"


def test_slow_dependency_is_bounded() -> None:
    started = time.monotonic()
    out = readiness.evaluate({"slow": lambda: time.sleep(5), "fast": _ok}, deadline_s=0.3)
    assert time.monotonic() - started < 2.0
    assert out["dependencies"]["slow"] == {"status": "unavailable", "reason": "timeout"}
    assert out["dependencies"]["fast"]["status"] == "healthy"


def test_combined_backend_composes_the_three_dependencies() -> None:
    class S:
        def ready_check(self) -> dict[str, Any]:
            return {"schema_version": 16, "schema_up_to_date": True}

    class R:
        def ready_check(self) -> None:
            raise redis.AuthenticationError("x")

    out = CombinedBackend(S(), R(), minio_check=_ok).ready()  # type: ignore[arg-type]
    assert out["status"] == "not_ready"
    assert set(out["dependencies"]) == {"scylla", "redis", "minio"}
    assert out["dependencies"]["redis"]["reason"] == "authentication_failed"


# --- the MinIO probe against a real local HTTP server ---------------------------------------


class _Bucket(http.server.BaseHTTPRequestHandler):
    status = 200
    delay = 0.0

    def do_HEAD(self) -> None:
        time.sleep(type(self).delay)
        self.send_response(type(self).status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def minio_server() -> Iterator[tuple[type[_Bucket], str]]:
    handler = type("H", (_Bucket,), {"status": 200, "delay": 0.0})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield handler, f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _settings(endpoint: str, *, keys: bool = True, timeout: float = 5.0) -> Settings:
    s = Settings()
    update: dict[str, Any] = {"endpoint": endpoint, "request_timeout_s": timeout}
    if keys:
        update["access_key"] = SecretStr("ak")
        update["secret_key"] = SecretStr("sk")
    return s.model_copy(update={"minio": s.minio.model_copy(update=update)})


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (403, "access_denied"),
        (401, "access_denied"),
        (404, "bucket_missing"),
        (418, "unexpected_response"),
    ],
)
def test_minio_probe_reasons(minio_server: Any, status: int, reason: str) -> None:
    handler, endpoint = minio_server
    handler.status = status
    out = readiness.evaluate({"minio": _minio_check(_settings(endpoint))})
    assert out["dependencies"]["minio"] == {"status": "unavailable", "reason": reason}


def test_minio_probe_healthy_and_does_not_create(minio_server: Any) -> None:
    _, endpoint = minio_server
    out = readiness.evaluate({"minio": _minio_check(_settings(endpoint))})
    assert out["status"] == "ready"


def test_minio_probe_server_error_is_unavailable(minio_server: Any) -> None:
    handler, endpoint = minio_server
    handler.status = 503
    out = readiness.evaluate({"minio": _minio_check(_settings(endpoint))})
    assert out["dependencies"]["minio"]["status"] == "unavailable"


def test_minio_probe_not_configured(minio_server: Any) -> None:
    _, endpoint = minio_server
    out = readiness.evaluate({"minio": _minio_check(_settings(endpoint, keys=False))})
    assert out["dependencies"]["minio"] == {"status": "unavailable", "reason": "not_configured"}


def test_minio_probe_connection_refused() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    out = readiness.evaluate({"minio": _minio_check(_settings(f"127.0.0.1:{port}"))})
    assert out["dependencies"]["minio"] == {"status": "unavailable", "reason": "connection_failed"}


def test_minio_probe_timeout(minio_server: Any) -> None:
    handler, endpoint = minio_server
    handler.delay = 1.5
    started = time.monotonic()
    out = readiness.evaluate({"minio": _minio_check(_settings(endpoint, timeout=0.3))})
    assert out["dependencies"]["minio"] == {"status": "unavailable", "reason": "timeout"}
    assert time.monotonic() - started < 5
