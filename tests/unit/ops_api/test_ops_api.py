# ruff: noqa: PT018, PT011, E501, RUF043  (compound asserts and per-case ValueError are clearer inline in these tests)
"""Operational API: authentication, scopes, input validation, failure handling, audit, destructive-operation guards."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from crawler2.ops_api.auth import TokenStore, issue_token
from crawler2.ops_api.sandbox import (
    SandboxConfig,
    SandboxResetter,
    delete_redis_namespace,
)
from crawler2.ops_api.server import NotImplementedOpError, OpsError, build_server


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.sandbox: SandboxResetter | None = None
        self.boom = False

    def _rec(self, name: str, *a: Any) -> dict[str, Any]:
        self.calls.append((name, a))
        if self.boom:
            raise RuntimeError("secret-password-in-exception cassandra://user:hunter2@db")
        return {"ok": name}

    def ready(self) -> dict[str, Any]:
        return self._rec("ready")

    def jobs_recent(self, limit: int) -> dict[str, Any]:
        return self._rec("jobs", limit)

    def job_get(self, crawl_job_id: str) -> dict[str, Any]:
        return self._rec("job", crawl_job_id)

    def trace_correlation(self, correlation_id: str, limit: int) -> dict[str, Any]:
        return self._rec("trace_correlation", correlation_id, limit)

    def trace_attempt(self, attempt_id: str) -> dict[str, Any]:
        raise NotImplementedOpError("attempt trace")

    def review_list(self, domain: str, status: str | None, limit: int) -> dict[str, Any]:
        return self._rec("review_list", domain, status, limit)

    def review_set_status(
        self, domain: str, candidate_id: str, status: str, actor: str
    ) -> dict[str, Any]:
        return self._rec("review_set_status", domain, candidate_id, status, actor)

    def frontier_status(self) -> dict[str, Any]:
        return self._rec("frontier")

    def dead_letters(self, limit: int) -> dict[str, Any]:
        return self._rec("dead_letters", limit)

    def pause(self, queue: str | None, reason: str, actor: str) -> dict[str, Any]:
        return self._rec("pause", queue, reason, actor)

    def resume(self, queue: str | None, actor: str) -> dict[str, Any]:
        return self._rec("resume", queue, actor)

    def workers(self, *a: Any) -> dict[str, Any]:
        return self._rec("workers", *a)

    def failures_stats(self) -> dict[str, Any]:
        return self._rec("failures_stats")

    def config_strict(self) -> dict[str, Any]:
        return self._rec("config_strict")

    def sandbox_reset(self, confirm: str, actor: str) -> dict[str, Any]:
        if self.sandbox is None:
            raise OpsError(
                403, "sandbox_reset_disabled", "sandbox reset is not enabled on this service"
            )
        return self.sandbox.reset(confirm, actor)


@pytest.fixture
def tokens(tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "tokens.json"
    return {
        "path": str(path),
        "read": issue_token(path, "reader", {"ops:read"}),
        "control": issue_token(path, "controller", {"ops:read", "ops:control"}),
        "admin": issue_token(path, "admin", {"ops:admin"}),
    }


@pytest.fixture
def service(tokens: dict[str, str]) -> Iterator[tuple[str, FakeBackend, dict[str, str]]]:
    backend = FakeBackend()
    server = build_server(backend, TokenStore.load(Path(tokens["path"])), host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", backend, tokens
    finally:
        server.shutdown()
        server.server_close()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- authentication and scopes ----------------------------------------------------------------


def test_health_is_open_and_everything_else_needs_a_token(service: Any) -> None:
    url, backend, _ = service
    assert httpx.get(f"{url}/v1/health").json()["data"] == {"status": "ok"}
    for path in (
        "/v1/ready",
        "/v1/jobs",
        "/v1/jobs/job_x",
        "/v1/trace/correlation/x",
        "/v1/review-candidates?domain=a.b",
    ):
        r = httpx.get(url + path)
        assert r.status_code == 401, path
        assert r.json()["error"]["code"] == "unauthenticated"
    assert backend.calls == []  # nothing reached the backend


def test_wrong_and_malformed_tokens_are_refused(service: Any) -> None:
    url, backend, t = service
    assert httpx.get(f"{url}/v1/ready", headers=auth("not-a-token")).status_code == 401
    assert (
        httpx.get(f"{url}/v1/ready", headers={"Authorization": t["read"]}).status_code == 401
    )  # no Bearer
    assert httpx.get(f"{url}/v1/ready", headers=auth(t["read"][:-1])).status_code == 401
    assert backend.calls == []


def test_scopes_do_not_imply_each_other(service: Any) -> None:
    url, backend, t = service
    body = {"domain": "example.org", "status": "confirmed"}
    cand = "/v1/review-candidates/00000000-0000-0000-0000-000000000001/status"
    assert httpx.post(url + cand, json=body, headers=auth(t["read"])).status_code == 403
    assert httpx.post(url + cand, json=body, headers=auth(t["admin"])).status_code == 403
    assert (
        httpx.get(f"{url}/v1/ready", headers=auth(t["admin"])).status_code == 403
    )  # admin has no read scope
    assert (
        httpx.post(
            f"{url}/v1/sandbox/reset", json={"confirm": "x"}, headers=auth(t["control"])
        ).status_code
        == 403
    )
    assert (
        httpx.post(
            f"{url}/v1/sandbox/reset", json={"confirm": "x"}, headers=auth(t["read"])
        ).status_code
        == 403
    )
    assert backend.calls == []


# --- input validation -------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "limit=abc", "limit=-1", "limit="])
def test_invalid_limits_are_rejected(service: Any, query: str) -> None:
    url, backend, t = service
    r = httpx.get(f"{url}/v1/jobs?{query}", headers=auth(t["read"]))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    assert backend.calls == []


def test_review_list_validates_domain_and_status(service: Any) -> None:
    url, backend, t = service
    for q in (
        "",
        "domain=",
        "domain=has space",
        "domain=a/b",
        "domain=-bad.example",
        "domain=ok.example&status=bogus",
    ):
        assert (
            httpx.get(f"{url}/v1/review-candidates?{q}", headers=auth(t["read"])).status_code == 400
        ), q
    ok = httpx.get(
        f"{url}/v1/review-candidates?domain=Example.ORG&status=new&limit=5", headers=auth(t["read"])
    )
    assert ok.status_code == 200
    assert backend.calls == [("review_list", ("example.org", "new", 5))]  # lower-cased, typed


def test_mutation_bodies_are_validated(service: Any) -> None:
    url, backend, t = service
    cand = f"{url}/v1/review-candidates/00000000-0000-0000-0000-000000000001/status"
    c = auth(t["control"])
    for body in (
        {"status": "confirmed"},
        {"domain": "a.example"},
        {"domain": "a.example", "status": "deleted"},
        {"domain": "a.example", "status": "confirmed", "extra": 1},
        {"domain": "a b", "status": "new"},
    ):
        assert httpx.post(cand, json=body, headers=c).status_code == 400, body
    assert (
        httpx.post(
            cand, content=b"{not json", headers={**c, "Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert (
        httpx.post(
            cand, content=b"[1]", headers={**c, "Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert (
        httpx.post(cand, content=b"{}", headers={**c, "Content-Type": "text/plain"}).status_code
        == 415
    )
    big = b'{"domain":"a.example","status":"new","x":"' + b"a" * 5000 + b'"}'
    assert (
        httpx.post(cand, content=big, headers={**c, "Content-Type": "application/json"}).status_code
        == 413
    )
    assert backend.calls == []


def test_a_valid_status_change_reaches_the_backend_with_the_authenticated_actor(
    service: Any,
) -> None:
    url, backend, t = service
    cand = "00000000-0000-0000-0000-000000000001"
    r = httpx.post(
        f"{url}/v1/review-candidates/{cand}/status",
        json={"domain": "A.example", "status": "confirmed"},
        headers=auth(t["control"]),
    )
    assert r.status_code == 200
    assert backend.calls == [
        ("review_set_status", ("a.example", cand, "confirmed", "controller"))
    ]  # actor from token


def test_unknown_paths_and_wrong_methods(service: Any) -> None:
    url, _, t = service
    assert httpx.get(f"{url}/v1/nope", headers=auth(t["read"])).status_code == 404
    assert httpx.get(f"{url}/v1/pause", headers=auth(t["read"])).status_code == 405  # POST only
    assert httpx.post(f"{url}/v1/jobs", json={}, headers=auth(t["control"])).status_code == 405
    for method in ("PUT", "DELETE", "PATCH"):
        assert (
            httpx.request(method, f"{url}/v1/jobs", headers=auth(t["control"])).status_code == 405
        )
    assert (
        httpx.get(f"{url}/v1/review-candidates/x/status", headers=auth(t["read"])).status_code
        == 405
    )


# --- failure handling and information hygiene ------------------------------------------------


def test_backend_failures_do_not_leak_internals(service: Any) -> None:
    url, backend, t = service
    backend.boom = True
    with capture_logs():
        r = httpx.get(f"{url}/v1/ready", headers=auth(t["read"]))
    assert r.status_code == 500
    text = r.text
    assert "hunter2" not in text and "cassandra://" not in text and "RuntimeError" not in text
    assert r.json()["error"] == {"code": "internal_error", "message": "internal error"}


def test_not_implemented_is_an_explicit_501(service: Any) -> None:
    url, _, t = service
    r = httpx.get(f"{url}/v1/trace/attempt/fat_x", headers=auth(t["read"]))
    assert r.status_code == 501 and r.json()["error"]["code"] == "not_implemented"


def test_every_response_carries_a_request_id_and_is_not_cacheable(service: Any) -> None:
    url, _, t = service
    r = httpx.get(f"{url}/v1/ready", headers=auth(t["read"]))
    assert r.json()["request_id"] == r.headers["X-Request-Id"] and len(r.json()["request_id"]) == 32
    assert r.headers["Cache-Control"] == "no-store"
    bad = httpx.get(f"{url}/v1/ready")
    assert bad.json()["request_id"] == bad.headers["X-Request-Id"]
    assert (
        httpx.get(f"{url}/v1/ready", headers=auth(t["read"])).json()["request_id"]
        != r.json()["request_id"]
    )


def test_mutations_are_audited_without_the_token(service: Any) -> None:
    url, _, t = service
    with capture_logs() as logs:
        httpx.post(
            f"{url}/v1/review-candidates/00000000-0000-0000-0000-000000000001/status",
            json={"domain": "a.example", "status": "ignored"},
            headers=auth(t["control"]),
        )
        httpx.post(
            f"{url}/v1/review-candidates/00000000-0000-0000-0000-000000000001/status",
            json={"domain": "a.example", "status": "ignored"},
            headers=auth(t["read"]),
        )  # denied
    audit = [e for e in logs if e["event"] == "ops.audit"]
    assert [(e["consumer"], e["outcome"]) for e in audit[:1]] == [("controller", "ok")]
    assert len(audit) == 2 and audit[1]["outcome"] == "forbidden"
    assert t["control"] not in json.dumps(logs, default=str) and t["read"] not in json.dumps(
        logs, default=str
    )


# --- token store and binding ----------------------------------------------------------------


def test_token_file_stores_only_hashes_and_must_be_private(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    token = issue_token(path, "cc", {"ops:read"})
    assert token not in path.read_text()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError):
        TokenStore.load(path)
    os.chmod(path, 0o600)
    assert TokenStore.load(path).authenticate(token).scopes == frozenset({"ops:read"})  # type: ignore[union-attr]
    assert TokenStore.load(path).authenticate("") is None


def test_a_root_owned_group_readable_token_file_is_private_enough_but_nothing_wider() -> None:
    from crawler2.ops_api.auth import token_file_is_private as ok

    assert ok(0o100600, 1000) and ok(0o100400, 1000)
    assert ok(0o100440, 0) and ok(
        0o100400, 0
    )  # root-owned 0440: how a container receives a secret file
    assert not ok(0o100440, 1000)  # group-readable but owned by an ordinary user
    assert not ok(0o100644, 0) and not ok(0o100604, 0)  # any access for others
    assert not ok(0o100460, 0) and not ok(0o100450, 0)  # group write or execute
    assert not ok(0o100660, 1000)


def test_unknown_scopes_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        issue_token(tmp_path / "t.json", "x", {"ops:everything"})
    with pytest.raises(ValueError):
        issue_token(tmp_path / "t.json", "x", set())


def test_binding_off_loopback_requires_tls(tokens: dict[str, str]) -> None:
    store = TokenStore.load(Path(tokens["path"]))
    with pytest.raises(ValueError, match="TLS|tls"):
        build_server(FakeBackend(), store, host="0.0.0.0", port=0)  # noqa: S104
    with pytest.raises(ValueError):
        build_server(FakeBackend(), store, host="192.168.0.5", port=0, tls_cert="only-cert")


# --- the destructive operation -----------------------------------------------------------------


def _resetter(**over: Any) -> tuple[SandboxResetter, list[Any]]:
    events: list[Any] = []
    cfg = SandboxConfig(
        over.get("keyspace", "crawler2_demo"),
        over.get("ns", "crawler2-demo"),
        "crawler2",
        "crawler2",
    )
    return SandboxResetter(
        cfg,
        recreate_keyspace=lambda ks: events.append(("recreate", ks)),
        delete_namespace=lambda ns: events.append(("delete", ns)) or 3,
    ), events


def test_sandbox_reset_is_disabled_unless_configured(service: Any) -> None:
    url, _, t = service
    r = httpx.post(
        f"{url}/v1/sandbox/reset", json={"confirm": "reset crawler2_demo"}, headers=auth(t["admin"])
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "sandbox_reset_disabled"


def test_sandbox_reset_needs_the_exact_confirmation(service: Any) -> None:
    url, backend, t = service
    backend.sandbox, events = _resetter()
    for confirm in ("", "reset crawler2", "RESET crawler2_demo", "reset crawler2_demo ", "yes"):
        r = httpx.post(
            f"{url}/v1/sandbox/reset", json={"confirm": confirm}, headers=auth(t["admin"])
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "confirmation_mismatch", (
            confirm
        )
    assert (
        httpx.post(f"{url}/v1/sandbox/reset", json={}, headers=auth(t["admin"])).status_code == 400
    )
    assert (
        httpx.post(
            f"{url}/v1/sandbox/reset",
            json={"confirm": "reset crawler2_demo", "keyspace": "crawler2"},
            headers=auth(t["admin"]),
        ).status_code
        == 400
    )  # the target can never be chosen by the caller
    assert events == []
    ok = httpx.post(
        f"{url}/v1/sandbox/reset", json={"confirm": "reset crawler2_demo"}, headers=auth(t["admin"])
    )
    assert ok.status_code == 200 and ok.json()["data"]["redis_keys_removed"] == 3
    assert events == [("recreate", "crawler2_demo"), ("delete", "crawler2-demo")]


@pytest.mark.parametrize(
    ("keyspace", "ns"),
    [
        ("crawler2", "crawler2-demo"),
        ("fingerprinter", "demo"),
        ("crawler2_demo", "crawler2"),
        ("crawler2_demo", "prod"),
        ("crawler2_demo; DROP KEYSPACE crawler2", "demo"),
        ("crawler2_demo", "demo:*"),
        ("system", "demo"),
    ],
)
def test_sandbox_config_can_never_point_at_live_data(keyspace: str, ns: str) -> None:
    with pytest.raises(ValueError):
        _resetter(keyspace=keyspace, ns=ns)


class FakeRedis:
    def __init__(self, keys: list[str]) -> None:
        self.keys, self.unlinked, self.flushed = keys, [], False

    def scan_iter(self, match: str, count: int) -> Iterator[str]:
        prefix = match[:-1]
        return iter([k for k in self.keys if k.startswith(prefix)])

    def unlink(self, *keys: str) -> int:
        self.unlinked.extend(keys)
        return len(keys)

    def flushdb(self) -> None:
        self.flushed = True

    def flushall(self) -> None:
        self.flushed = True


def test_redis_deletion_touches_only_the_sandbox_namespace() -> None:
    client = FakeRedis(["demo:a", "demo:b", "crawler2:frontier", "other"])
    assert delete_redis_namespace(client, "demo") == 2
    assert sorted(client.unlinked) == ["demo:a", "demo:b"] and client.flushed is False
    for bad in ("", "*", "crawler2", "prod", "demo:*"):
        with pytest.raises(ValueError):
            delete_redis_namespace(client, bad)
    assert sorted(client.unlinked) == ["demo:a", "demo:b"]


# --- Redis-side routes ------------------------------------------------------------------------


def test_frontier_reads_need_read_scope_and_pause_needs_control(service: Any) -> None:
    url, backend, t = service
    for path in ("/v1/frontier", "/v1/frontier/dead-letters", "/v1/config/strict"):
        assert httpx.get(url + path).status_code == 401
        assert httpx.get(url + path, headers=auth(t["read"])).status_code == 200
    for path in ("/v1/pause", "/v1/resume"):
        r = httpx.post(url + path, headers=auth(t["read"]), json={})
        assert r.status_code == 403  # read scope does not imply control
    assert [c[0] for c in backend.calls] == ["frontier", "dead_letters", "config_strict"]


def test_pause_and_resume_pass_validated_arguments_and_the_actor(service: Any) -> None:
    url, backend, t = service
    h = auth(t["control"])
    assert (
        httpx.post(
            url + "/v1/pause", headers=h, json={"queue": "browser", "reason": "deploy"}
        ).status_code
        == 200
    )
    assert httpx.post(url + "/v1/pause", headers=h, json={}).status_code == 200
    assert httpx.post(url + "/v1/resume", headers=h, json={"queue": "tor"}).status_code == 200
    assert backend.calls == [
        ("pause", ("browser", "deploy", "controller")),
        ("pause", (None, "", "controller")),
        ("resume", ("tor", "controller")),
    ]


@pytest.mark.parametrize(
    "body",
    [{"queue": "nope"}, {"queue": 3}, {"reason": "x" * 201}, {"reason": 5}, {"extra": 1}],
)
def test_pause_rejects_bad_bodies_before_the_backend(service: Any, body: dict[str, Any]) -> None:
    url, backend, t = service
    r = httpx.post(url + "/v1/pause", headers=auth(t["control"]), json=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    assert backend.calls == []


def test_dead_letter_limit_is_bounded(service: Any) -> None:
    url, backend, t = service
    assert (
        httpx.get(url + "/v1/frontier/dead-letters?limit=201", headers=auth(t["read"])).status_code
        == 400
    )
    assert (
        httpx.get(url + "/v1/frontier/dead-letters?limit=7", headers=auth(t["read"])).status_code
        == 200
    )
    assert backend.calls == [("dead_letters", (7,))]


# --- workers and failure statistics ---------------------------------------------------------------


def test_workers_and_failures_need_the_read_scope(service: Any) -> None:
    url, backend, t = service
    for path in ("/v1/workers", "/v1/failures/stats"):
        assert httpx.get(url + path).status_code == 401
        assert httpx.get(url + path, headers=auth(t["admin"])).status_code == 403
        assert httpx.get(url + path, headers=auth(t["read"])).status_code == 200
    assert [c[0] for c in backend.calls] == ["workers", "failures_stats"]


def test_workers_passes_validated_filters(service: Any) -> None:
    url, backend, t = service
    q = "status=busy&worker_type=http&host_id=host-1&limit=5&offset=10"
    assert httpx.get(f"{url}/v1/workers?{q}", headers=auth(t["read"])).status_code == 200
    assert backend.calls[-1] == ("workers", ("busy", "http", "host-1", 5, 10))
    assert httpx.get(f"{url}/v1/workers", headers=auth(t["read"])).status_code == 200
    assert backend.calls[-1] == ("workers", (None, None, None, 50, 0))


@pytest.mark.parametrize(
    "query",
    [
        "status=nope",
        "worker_type=nope",
        "host_id=a:b",
        "host_id=../x",
        "offset=-1",
        "offset=x",
        "limit=0",
    ],
)
def test_workers_rejects_bad_filters(service: Any, query: str) -> None:
    url, backend, t = service
    r = httpx.get(f"{url}/v1/workers?{query}", headers=auth(t["read"]))
    assert r.status_code == 400
    assert backend.calls == []
