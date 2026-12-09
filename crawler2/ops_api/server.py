# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""HTTP layer of ``crawler2-ops``: fixed routes, scope checks, error model, audit log. No business logic here."""

from __future__ import annotations

import json
import re
import ssl
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import structlog

from crawler2.core.configuration import ExecutionQueue, WorkerRole
from crawler2.core.configuration.settings import HOST_ID_PATTERN
from crawler2.ops_api.auth import Consumer, TokenStore

log = structlog.get_logger("crawler2.ops_api")
MAX_BODY_BYTES = 4096


class OpsError(Exception):
    """An error with a stable code and a message that is safe to show to the caller."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def bad_request(message: str) -> OpsError:
    return OpsError(400, "invalid_request", message)


class NotImplementedOpError(OpsError):
    def __init__(self, what: str) -> None:
        super().__init__(501, "not_implemented", f"{what} is not implemented yet")


class Backend(Protocol):
    """Everything the routes may call. Each method is one fixed library operation."""

    def ready(self) -> dict[str, Any]: ...
    def jobs_recent(self, limit: int) -> dict[str, Any]: ...
    def job_get(self, crawl_job_id: str) -> dict[str, Any]: ...
    def trace_correlation(self, correlation_id: str, limit: int) -> dict[str, Any]: ...
    def trace_attempt(self, attempt_id: str) -> dict[str, Any]: ...
    def review_list(self, domain: str, status: str | None, limit: int) -> dict[str, Any]: ...
    def review_set_status(
        self, domain: str, candidate_id: str, status: str, actor: str
    ) -> dict[str, Any]: ...
    def sandbox_reset(self, confirm: str, actor: str) -> dict[str, Any]: ...
    def frontier_status(self) -> dict[str, Any]: ...
    def dead_letters(self, limit: int) -> dict[str, Any]: ...
    def pause(self, queue: str | None, reason: str, actor: str) -> dict[str, Any]: ...
    def resume(self, queue: str | None, actor: str) -> dict[str, Any]: ...
    def run_status(self) -> dict[str, Any]: ...
    def run_start(
        self, max_pages: int | None, runtime_minutes: int | None, actor: str
    ) -> dict[str, Any]: ...
    def run_clear(self, actor: str) -> dict[str, Any]: ...
    def config_strict(self) -> dict[str, Any]: ...
    def workers(
        self,
        status: str | None,
        worker_type: str | None,
        host_id: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]: ...
    def failures_stats(self) -> dict[str, Any]: ...
    def evidence_get(self, evidence_id: str) -> dict[str, Any]: ...
    def evidence_audit(self, evidence_id: str, limit: int) -> dict[str, Any]: ...
    def evidence_for_target(self, target_id: str, month: str) -> dict[str, Any]: ...
    def domains(self, limit: int, after: str | None, q: str | None) -> dict[str, Any]: ...
    def domain_get(self, domain_id: str) -> dict[str, Any]: ...
    def domain_urls(self, domain_id: str, limit: int, after: str | None) -> dict[str, Any]: ...
    def domain_stats(self, domain_id: str, cap: int) -> dict[str, Any]: ...
    def url_body(self, url_id: str, version_id: str, max_bytes: int) -> dict[str, Any]: ...
    def url_get(self, url_id: str) -> dict[str, Any]: ...
    def url_versions(self, url_id: str, months: int) -> dict[str, Any]: ...
    def url_changes(self, url_id: str, limit: int) -> dict[str, Any]: ...
    def url_links(self, url_id: str, direction: str, limit: int) -> dict[str, Any]: ...
    def url_attempts(self, url_id: str, limit: int) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class Route:
    method: str
    pattern: re.Pattern[str]
    scope: str | None  # None = unauthenticated liveness only
    handler: str
    mutating: bool = False


def _r(method: str, path: str, scope: str | None, handler: str, mutating: bool = False) -> Route:
    return Route(method, re.compile("^" + path + "$"), scope, handler, mutating)


ROUTES: tuple[Route, ...] = (
    _r("GET", r"/v1/health", None, "health"),
    _r("GET", r"/v1/ready", "ops:read", "ready"),
    _r("GET", r"/v1/jobs", "ops:read", "jobs"),
    _r("GET", r"/v1/jobs/(?P<id>[^/]+)", "ops:read", "job"),
    _r("GET", r"/v1/trace/correlation/(?P<id>[^/]+)", "ops:read", "trace_correlation"),
    _r("GET", r"/v1/trace/attempt/(?P<id>[^/]+)", "ops:read", "trace_attempt"),
    _r("GET", r"/v1/review-candidates", "ops:read", "review_list"),
    _r(
        "POST",
        r"/v1/review-candidates/(?P<id>[^/]+)/status",
        "ops:control",
        "review_status",
        mutating=True,
    ),
    _r("POST", r"/v1/sandbox/reset", "ops:admin", "sandbox_reset", mutating=True),
    _r("GET", r"/v1/frontier", "ops:read", "frontier"),
    _r("GET", r"/v1/frontier/dead-letters", "ops:read", "dead_letters"),
    _r("GET", r"/v1/config/strict", "ops:read", "config_strict"),
    _r("GET", r"/v1/workers", "ops:read", "workers"),
    _r("GET", r"/v1/evidence", "ops:read", "evidence_for_target"),
    _r("GET", r"/v1/evidence/(?P<id>[^/]+)", "ops:read", "evidence_get"),
    _r("GET", r"/v1/evidence/(?P<id>[^/]+)/audit", "ops:read", "evidence_audit"),
    _r("GET", r"/v1/failures/stats", "ops:read", "failures_stats"),
    _r("GET", r"/v1/domains", "ops:read", "domains"),
    _r("GET", r"/v1/domains/(?P<id>[^/]+)", "ops:read", "domain_get"),
    _r("GET", r"/v1/domains/(?P<id>[^/]+)/urls", "ops:read", "domain_urls"),
    _r("GET", r"/v1/domains/(?P<id>[^/]+)/stats", "ops:read", "domain_stats"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)/versions/(?P<vid>[^/]+)/body", "ops:read", "url_body"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)", "ops:read", "url_get"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)/versions", "ops:read", "url_versions"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)/changes", "ops:read", "url_changes"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)/links", "ops:read", "url_links"),
    _r("GET", r"/v1/urls/(?P<id>[^/]+)/jobs", "ops:read", "url_jobs"),
    _r("POST", r"/v1/pause", "ops:control", "pause", mutating=True),
    _r("POST", r"/v1/resume", "ops:control", "resume", mutating=True),
    _r("GET", r"/v1/run", "ops:read", "run_status"),
    _r("POST", r"/v1/run/start", "ops:control", "run_start", mutating=True),
    _r("POST", r"/v1/run/clear", "ops:control", "run_clear", mutating=True),
)

_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_STATUSES = frozenset({"new", "confirmed", "rejected", "ignored"})
_QUEUES = frozenset(q.value for q in ExecutionQueue)
_WORKER_STATUSES = frozenset({"online", "idle", "busy", "draining", "unhealthy", "offline"})
_WORKER_TYPES = frozenset(r.value for r in WorkerRole)
_HOST_ID = re.compile(HOST_ID_PATTERN)


def _limit(query: dict[str, list[str]], default: int, maximum: int, name: str = "limit") -> int:
    raw = query.get(name, [str(default)])[0]
    if not raw.isdigit() or not 1 <= int(raw) <= maximum:
        raise bad_request(f"{name} must be an integer between 1 and {maximum}")
    return int(raw)


def _one(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0] if values else None


def _workers(backend: Backend, query: dict[str, list[str]]) -> dict[str, Any]:
    status, wtype, host = _one(query, "status"), _one(query, "worker_type"), _one(query, "host_id")
    if status is not None and status not in _WORKER_STATUSES:
        raise bad_request(f"status must be one of {sorted(_WORKER_STATUSES)}")
    if wtype is not None and wtype not in _WORKER_TYPES:
        raise bad_request(f"worker_type must be one of {sorted(_WORKER_TYPES)}")
    if host is not None and not _HOST_ID.fullmatch(host):
        raise bad_request("host_id is not a valid host id")
    raw = _one(query, "offset") or "0"
    if not raw.isdigit() or int(raw) > 100_000:
        raise bad_request("offset must be a non-negative integer")
    return backend.workers(status, wtype, host, _limit(query, 50, 200), int(raw))


def _json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    if "application/json" not in (handler.headers.get("Content-Type") or ""):
        raise OpsError(415, "unsupported_media_type", "Content-Type must be application/json")
    length_header = handler.headers.get("Content-Length")
    if length_header is None or not length_header.isdigit():
        raise OpsError(411, "length_required", "Content-Length is required")
    length = int(length_header)
    if length > MAX_BODY_BYTES:
        raise OpsError(413, "payload_too_large", f"body larger than {MAX_BODY_BYTES} bytes")
    try:
        body = json.loads(handler.rfile.read(length) or b"{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise bad_request("body is not valid JSON") from None
    if not isinstance(body, dict):
        raise bad_request("body must be a JSON object")
    return body


def _dispatch(
    backend: Backend,
    route: Route,
    match: re.Match[str],
    query: dict[str, list[str]],
    body: dict[str, Any] | None,
    consumer: Consumer | None,
) -> dict[str, Any]:
    actor = consumer.name if consumer else "anonymous"
    ident = match.groupdict().get("id", "")
    vid = match.groupdict().get("vid", "")
    match route.handler:
        case "health":
            return {"status": "ok"}
        case "ready":
            return backend.ready()
        case "jobs":
            return backend.jobs_recent(_limit(query, 50, 200))
        case "job":
            return backend.job_get(ident)
        case "trace_correlation":
            return backend.trace_correlation(ident, _limit(query, 50, 200))
        case "trace_attempt":
            return backend.trace_attempt(ident)
        case "review_list":
            domain = (query.get("domain") or [""])[0].lower()
            if not _DOMAIN.match(domain):
                raise bad_request("domain is required and must be a host name")
            status: str | None = query["status"][0] if query.get("status") else None
            if status is not None and status not in _STATUSES:
                raise bad_request(f"status must be one of {sorted(_STATUSES)}")
            return backend.review_list(domain, status, _limit(query, 50, 200))
        case "review_status":
            body = body or {}
            domain, new_status = str(body.get("domain", "")).lower(), body.get("status")
            if not _DOMAIN.match(domain):
                raise bad_request("body.domain is required and must be a host name")
            if new_status not in _STATUSES:
                raise bad_request(f"body.status must be one of {sorted(_STATUSES)}")
            unknown = set(body) - {"domain", "status"}
            if unknown:
                raise bad_request(f"unknown fields: {sorted(unknown)}")
            return backend.review_set_status(domain, ident, new_status, actor)
        case "sandbox_reset":
            body = body or {}
            unknown = set(body) - {"confirm"}
            if unknown or not isinstance(body.get("confirm"), str):
                raise bad_request('body must be exactly {"confirm": "<phrase>"}')
            return backend.sandbox_reset(body["confirm"], actor)
        case "frontier":
            return backend.frontier_status()
        case "dead_letters":
            return backend.dead_letters(_limit(query, 50, 200))
        case "config_strict":
            return backend.config_strict()
        case "workers":
            return _workers(backend, query)
        case "evidence_get":
            return backend.evidence_get(ident)
        case "evidence_audit":
            return backend.evidence_audit(ident, _limit(query, 100, 500))
        case "evidence_for_target":
            target, month = _one(query, "target_id"), _one(query, "month")
            if not target or not month:
                raise bad_request("target_id and month (YYYY-MM) are required")
            return backend.evidence_for_target(target, month)
        case "domains":
            return backend.domains(
                _limit(query, 100, 500),
                _one(query, "after"),
                (_one(query, "q") or "")[:100] or None,
            )
        case "domain_get":
            return backend.domain_get(ident)
        case "domain_urls":
            return backend.domain_urls(ident, _limit(query, 100, 500), _one(query, "after"))
        case "domain_stats":
            return backend.domain_stats(ident, _limit(query, 10000, 100000, name="cap"))
        case "url_body":
            return backend.url_body(ident, vid, _limit(query, 262144, 1000000, name="max_bytes"))
        case "url_get":
            return backend.url_get(ident)
        case "url_versions":
            return backend.url_versions(ident, _limit(query, 12, 36) if "limit" in query else 12)
        case "url_changes":
            return backend.url_changes(ident, _limit(query, 100, 500))
        case "url_links":
            direction = _one(query, "direction") or "out"
            if direction not in ("in", "out"):
                raise bad_request("direction must be in or out")
            return backend.url_links(ident, direction, _limit(query, 100, 500))
        case "url_jobs":
            return backend.url_attempts(ident, _limit(query, 50, 200))
        case "failures_stats":
            return backend.failures_stats()
        case "run_status":
            return backend.run_status()
        case "run_start":
            body = body or {}
            if set(body) - {"max_pages", "runtime_minutes"}:
                raise bad_request(
                    "body may hold only max_pages and runtime_minutes (whole numbers or null)"
                )
            return backend.run_start(body.get("max_pages"), body.get("runtime_minutes"), actor)
        case "run_clear":
            return backend.run_clear(actor)
        case "pause" | "resume":
            body = body or {}
            unknown = set(body) - {"queue", "reason"}
            queue = body.get("queue")
            reason = body.get("reason", "")
            if unknown or (queue is not None and queue not in _QUEUES):
                raise bad_request(f"body may hold only queue (one of {sorted(_QUEUES)}) and reason")
            if not isinstance(reason, str) or len(reason) > 200:
                raise bad_request("reason must be a string of at most 200 characters")
            if route.handler == "pause":
                return backend.pause(queue, reason, actor)
            return backend.resume(queue, actor)
    raise OpsError(500, "internal_error", "unrouted handler")  # pragma: no cover


def make_handler(backend: Backend, tokens: TokenStore) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "crawler2-ops"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, status: int, payload: dict[str, Any], request_id: str) -> None:
            data = json.dumps({"request_id": request_id, **payload}, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Request-Id", request_id)
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method: str) -> None:
            request_id = uuid.uuid4().hex
            consumer: Consumer | None = None
            route: Route | None = None
            try:
                parts = urlsplit(self.path)
                query = parse_qs(parts.query, keep_blank_values=True)
                matched: tuple[Route, re.Match[str]] | None = None
                path_known = False
                for r in ROUTES:
                    m = r.pattern.match(parts.path)
                    if m:
                        path_known = True
                        if r.method == method:
                            matched = (r, m)
                            break
                if matched is None:
                    if path_known:
                        raise OpsError(405, "method_not_allowed", f"{method} is not allowed here")
                    raise OpsError(404, "not_found", "no such endpoint")
                route, match = matched
                if route.scope is not None:
                    auth = self.headers.get("Authorization") or ""
                    token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
                    consumer = tokens.authenticate(token)
                    if consumer is None:
                        raise OpsError(401, "unauthenticated", "a valid bearer token is required")
                    if route.scope not in consumer.scopes:
                        raise OpsError(403, "forbidden", f"scope {route.scope} is required")
                body = _json_body(self) if route.mutating else None
                data = _dispatch(backend, route, match, query, body, consumer)
                if route.mutating:
                    log.info(
                        "ops.audit",
                        consumer=consumer.name if consumer else None,
                        action=route.handler,
                        outcome="ok",
                        request_id=request_id,
                    )
                self._send(200, {"data": data}, request_id)
            except OpsError as exc:
                if route is not None and route.mutating:
                    log.warning(
                        "ops.audit",
                        consumer=consumer.name if consumer else None,
                        action=route.handler,
                        outcome=exc.code,
                        request_id=request_id,
                    )
                self._send(
                    exc.status, {"error": {"code": exc.code, "message": exc.message}}, request_id
                )
            except Exception:
                log.exception("ops.unhandled", request_id=request_id)
                self._send(
                    500,
                    {"error": {"code": "internal_error", "message": "internal error"}},
                    request_id,
                )

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

    return Handler


def is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"}


def build_server(
    backend: Backend,
    tokens: TokenStore,
    *,
    host: str,
    port: int,
    tls_cert: str | None = None,
    tls_key: str | None = None,
) -> ThreadingHTTPServer:
    """TLS is mandatory off loopback: a non-loopback bind without a certificate is refused, never downgraded."""
    if not is_loopback(host) and not (tls_cert and tls_key):
        raise ValueError(
            "binding off loopback requires --tls-cert and --tls-key (plaintext is refused)"
        )
    server = ThreadingHTTPServer((host, port), make_handler(backend, tokens))
    server.daemon_threads = True
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server
