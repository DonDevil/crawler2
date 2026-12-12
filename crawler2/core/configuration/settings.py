"""The single typed configuration schema for every crawler2 process.

Every value can be overridden from the environment with the ``CRAWLER2_``
prefix; nested fields use ``__`` (e.g. ``CRAWLER2_REDIS__HOST=redis``).
Hosts differ only by configuration (host_id, roles, limits) — never by
code path (docs/adr/ADR-006-multi-host-topology.md).
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, Field, PositiveInt, SecretStr, model_validator
from pydantic.functional_validators import BeforeValidator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from crawler2.core.redirects import DEFAULT_MAX_REDIRECT_HOPS

# host_id is embedded in the colon-separated worker identity, so it must not
# contain ':' and must stay readable in logs and Redis keys.
HOST_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"


_ROOT_LIKE_USERS = frozenset({"minioadmin", "root", "admin", "crawler2-dev"})
_PLACEHOLDER_SECRETS = frozenset(
    {"minioadmin", "change-me", "changeme", "change-me-dev-only", "password"}
)


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class WorkerRole(StrEnum):
    """Capabilities a host may run (plan B.4 #6). Workers arrive in P3+."""

    HTTP = "http"
    BROWSER = "browser"
    TOR = "tor"
    EXTRACTION = "extraction"
    DISCOVERY = "discovery"
    INTELLIGENCE = "intelligence"
    MEDIA_PROBE = "media_probe"
    FINALIZER = "finalizer"
    ENCODER = "encoder"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


class ReplicationStrategy(StrEnum):
    SIMPLE = "SimpleStrategy"
    NETWORK_TOPOLOGY = "NetworkTopologyStrategy"


def _split_csv(value: object) -> object:
    """Accept ``"a,b"`` from env vars as well as real lists from code."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


CsvList = Annotated[list[str], NoDecode, BeforeValidator(_split_csv)]
RoleList = Annotated[list[WorkerRole], NoDecode, BeforeValidator(_split_csv)]


class RedisSettings(BaseModel):
    """Coordination store; also the authoritative clock (Redis TIME)."""

    host: str = "redis"
    port: int = Field(default=6379, ge=1, le=65535)
    db: int = Field(default=0, ge=0)
    username: str | None = None
    """Redis 6+ ACL user; ``None`` uses the ``default`` user."""
    password: SecretStr | None = None
    namespace: str = "crawler2"
    socket_timeout_s: float = Field(default=5.0, gt=0)


class ScyllaSettings(BaseModel):
    contact_points: CsvList = Field(default_factory=lambda: ["scylla"])
    port: int = Field(default=9042, ge=1, le=65535)
    keyspace: str = Field(default="crawler2", pattern=r"^[a-z][a-z0-9_]{0,47}$")
    local_dc: str = "datacenter1"
    replication_strategy: ReplicationStrategy = ReplicationStrategy.SIMPLE
    replication_factor: PositiveInt = 1
    connect_timeout_s: float = Field(default=10.0, gt=0)
    request_timeout_s: float = Field(default=10.0, gt=0)
    username: str | None = None
    password: SecretStr | None = None
    tls_enabled: bool = False
    """Encrypt client connections. Certificates are always verified (no opt-out)."""
    tls_ca_file: Path | None = None
    """PEM CA bundle that signed the Scylla server certificate (None = system trust store)."""
    tls_server_name: str | None = None
    """Name checked against the server certificate (default: the contact point as typed)."""
    tls_client_cert_file: Path | None = None
    tls_client_key_file: Path | None = None
    """Optional client certificate (mutual TLS); both or neither."""
    plaintext_acknowledged: bool = False
    """``environment=prod`` refuses plaintext unless this is set explicitly (loopback-only
    single-machine overlay); it never silently downgrades a ``tls_enabled`` connection."""
    reconnect_base_delay_s: float = Field(default=1.0, gt=0)
    reconnect_max_delay_s: float = Field(default=30.0, gt=0)
    """Driver reconnection to a down node: exponential backoff between these bounds."""

    @model_validator(mode="after")
    def _check_tls(self) -> Self:
        if (self.tls_client_cert_file is None) != (self.tls_client_key_file is None):
            raise ValueError("scylla.tls_client_cert_file and tls_client_key_file go together")
        tls_fields = (self.tls_ca_file, self.tls_server_name, self.tls_client_cert_file)
        if not self.tls_enabled and any(f is not None for f in tls_fields):
            raise ValueError("scylla.tls_* is configured but scylla.tls_enabled is false")
        if self.reconnect_max_delay_s < self.reconnect_base_delay_s:
            raise ValueError("scylla.reconnect_max_delay_s must be >= reconnect_base_delay_s")
        return self


class MinioSettings(BaseModel):
    endpoint: str = "minio:9000"
    secure: bool = False
    access_key: SecretStr | None = None
    secret_key: SecretStr | None = None
    bucket_raw: str = Field(default="crawler2-raw", pattern=r"^[a-z0-9][a-z0-9.-]{2,62}$")
    region: str = "us-east-1"
    request_timeout_s: float = Field(default=30.0, gt=0)
    max_object_bytes: PositiveInt = 256 * 1024 * 1024
    """Upper bound for one stored object; larger writes are refused, never truncated."""
    spool_memory_bytes: PositiveInt = 8 * 1024 * 1024
    """Writes up to this size are hashed in memory; larger ones spool to scratch_dir."""

    @property
    def base_url(self) -> str:
        return f"{'https' if self.secure else 'http'}://{self.endpoint}"


class EventSettings(BaseModel):
    """Event transport (Redis Streams, ADR-004) and outbox relay (ADR-013)."""

    stream_prefix: str = Field(default="events:", pattern=r"^[a-z0-9:._-]{0,32}$")
    """Stream key = prefix + ``<event_type>.v<major>``; shared with the fingerprinter."""
    stream_maxlen: PositiveInt = 100_000
    """Approximate entry cap for a stream that has no consumer group (ADR-022).
    Streams with groups are never trimmed past an unacknowledged entry."""
    stream_max_bytes: PositiveInt = 64 * 1024 * 1024
    """Byte budget per stream (ADR-022): a stream with groups refuses new entries
    (publisher backpressure) while its unacknowledged entries fill it; one without
    groups drops its oldest entries. Size Redis ``maxmemory`` for the frontier plus
    this budget times the number of streams."""
    relay_batch_size: PositiveInt = 500
    relay_settle_s: float = Field(default=600.0, gt=0)
    """A bucket older than this is assumed complete; the relay may move past it."""
    relay_poll_interval_s: float = Field(default=1.0, gt=0)
    relay_retry_max_s: float = Field(default=30.0, gt=0)
    """Longest pause between relay retries after a storage/transport error or
    backpressure (exponential from ``relay_poll_interval_s``); the relay never exits
    on these (ADR-022)."""


class ExecutionQueue(StrEnum):
    """Frontier execution classes (ADR-015): which worker pool runs a task.

    Distinct from the P1 ``FetchCapability`` (what a fetch can do); the
    frontier maps one onto the other. Adding a member adds a queue.
    """

    HTTP = "http"
    BROWSER = "browser"
    TOR = "tor"
    SELENIUM = "selenium"


_DEFAULT_MAX_DEPTH = {
    ExecutionQueue.HTTP: 200_000,
    ExecutionQueue.BROWSER: 50_000,
    ExecutionQueue.TOR: 50_000,
    ExecutionQueue.SELENIUM: 10_000,
}


class FrontierSettings(BaseModel):
    """Redis frontier mechanics (P3). Policy (what/when to crawl) is P6/P7."""

    default_interval_s: float = Field(default=1.0, ge=0)
    """Minimum time between two claims on one domain, across all queues."""
    lease_ttl_s: float = Field(default=90.0, gt=0)
    max_attempts: PositiveInt = 3
    """Attempts (claims) per task before it is exhausted; lease expiry counts."""
    base_backoff_s: float = Field(default=5.0, ge=0)
    max_backoff_s: float = Field(default=300.0, ge=0)
    defer_delay_s: float = Field(default=10.0, ge=0)
    max_inflight_per_domain: int = Field(default=2, ge=0)
    """Leased tasks allowed per domain at once, across all queues and hosts; 0 = unlimited
    (ADR-019). Bounds concurrency where ``default_interval_s`` only bounds the start rate."""
    promote_batch: PositiveInt = 256
    """Upper bound of scheduled tasks and of domain gates promoted per call."""
    recover_batch: PositiveInt = 200
    recovery_interval_s: float = Field(default=30.0, gt=0)
    dead_ttl_s: PositiveInt = 7 * 24 * 3600
    dead_max: PositiveInt = 100_000
    max_depth: dict[ExecutionQueue, PositiveInt] = Field(
        default_factory=lambda: dict(_DEFAULT_MAX_DEPTH)
    )
    """Admission limit per queue: scheduled + ready + leased tasks (ADR-016)."""

    @model_validator(mode="after")
    def _complete_depths(self) -> Self:
        for queue, limit in _DEFAULT_MAX_DEPTH.items():
            self.max_depth.setdefault(queue, limit)
        if self.max_backoff_s < self.base_backoff_s:
            raise ValueError("max_backoff_s must be >= base_backoff_s")
        return self


_KIB = 1024
_MIB = 1024 * 1024


class StrictMode(StrEnum):
    INTERNAL_STRICT = "internal_strict"
    EXTERNAL_STRICT = "external_strict"


class StrictSettings(BaseModel):
    """Strict navigation policy of the HTTP/Tor fetch path (static; restart to change).

    ``mode=None`` (default) keeps the historical behaviour: SSRF guard and ``max_redirects`` only.
    Env prefix ``CRAWLER2_WORKERS__FETCH__STRICT__``: ``MODE``, ``ALLOWED_DOMAINS``,
    ``MAX_EXTERNAL_REDIRECT_HOPS``.
    """

    mode: StrictMode | None = None
    allowed_domains: CsvList = Field(default_factory=list)
    """Piracy-site domains; a domain covers itself and its subdomains (hostname boundary)."""
    max_external_redirect_hops: int = Field(default=3, ge=0, le=30)
    """External hops per originating candidate download link (external_strict only)."""
    follow_review_leads: bool = False
    """external_strict only: also admit external ``nofollow`` mirror leads (``review_candidate``)
    as download candidates, under the same external-hop budget. They are recorded as leads either
    way; off keeps the guarantee that such links are never followed.
    Env: ``CRAWLER2_WORKERS__FETCH__STRICT__FOLLOW_REVIEW_LEADS``."""

    @model_validator(mode="after")
    def _needs_domains(self) -> Self:
        if self.mode is not None and not self.allowed_domains:
            raise ValueError("strict mode requires at least one allowed domain")
        return self


class HttpFetchSettings(BaseModel):
    """One HTTP attempt (P4 design §11, §15, §18). Also used by the Tor pool."""

    user_agent: str = Field(default="crawler2/0.1", min_length=1, max_length=200)
    connect_timeout_s: float = Field(default=10.0, gt=0)
    """TCP connect and TLS handshake together (httpx has no separate TLS budget)."""
    read_timeout_s: float = Field(default=15.0, gt=0)
    """Inactivity between two received chunks."""
    total_timeout_s: float = Field(default=30.0, gt=0)
    """Whole attempt incl. redirects and body; defeats slowloris trickling."""
    max_redirects: int = Field(default=DEFAULT_MAX_REDIRECT_HOPS, ge=0, le=30)
    """Redirect transitions followed per fetch (initial request = hop 0, each redirect = 1 hop,
    same-origin or not); the next one is blocked. See ``crawler2.core.redirects``."""
    max_body_bytes: PositiveInt = 5 * _MIB
    """Decoded page body limit; above it the attempt is ``too_large`` (nothing stored)."""
    max_manifest_bytes: PositiveInt = 1 * _MIB
    media_probe_bytes: PositiveInt = 64 * _KIB
    """Hard upper bound of body bytes read from a media response (D2)."""
    sniff_bytes: PositiveInt = 256 * _KIB
    """Prefix of an HTML body inspected for needs_js / captcha / block markers."""
    cookie_persist_s: int = Field(default=0, ge=0, le=3600)
    """Keep cookies between attempts of one fetch process for this many seconds (0 = never: each
    attempt keeps its own jar, the historical behaviour). Cookies stay bound to the host that set
    them; the whole jar is dropped when it ages out or exceeds 2000 cookies. Never applied to the
    Tor fetcher (cookies would link requests across circuits).
    Env: ``CRAWLER2_WORKERS__FETCH__COOKIE_PERSIST_S``."""
    send_referer: bool = False
    """Send ``Referer`` when the task knows the page it was discovered on (strict-mode candidates):
    the full URL to the same origin, only the origin to another origin, nothing when an https page
    links to http. Env: ``CRAWLER2_WORKERS__FETCH__SEND_REFERER``."""
    script_controls_need_js: bool = False
    """Also classify a page as ``needs_js`` when it shows download/mirror controls whose link only
    exists after the page's script runs (no ``href``, ``#``/``javascript:`` href or ``type=button``
    button with an ``onclick``/``data-*`` hook), not only anchor-poor pages. The page is then
    re-queued for the browser pool, so enable it only where a browser worker runs.
    Env: ``CRAWLER2_WORKERS__FETCH__SCRIPT_CONTROLS_NEED_JS``."""
    proxy: str | None = None
    """Outbound proxy URL (benchmarks' counting proxy); the Tor pool sets its own."""
    ssrf_allowed_networks: CsvList = Field(default_factory=list)
    """CIDRs exempt from the SSRF guard. Must be empty when ``environment=prod``."""
    strict: StrictSettings = Field(default_factory=StrictSettings)


class ClickMode(StrEnum):
    OFF = "off"
    AUTO = "auto"
    ON = "on"


def _click_mode(value: object) -> object:
    """Legacy booleans: ``true`` was the broad mode, ``false`` off."""
    if isinstance(value, bool):
        return ClickMode.ON if value else ClickMode.OFF
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes"):
        return ClickMode.ON
    if isinstance(value, str) and value.strip().lower() in ("false", "0", "no"):
        return ClickMode.OFF
    return value.strip().lower() if isinstance(value, str) else value


class BrowserSettings(BaseModel):
    """Playwright/Chromium pool (P4 design §12)."""

    max_redirects: int = Field(default=DEFAULT_MAX_REDIRECT_HOPS, ge=0, le=30)
    """Redirect transitions followed per navigation or sub-resource (same rule as HTTP)."""

    contexts: PositiveInt = 2
    pages_per_context: PositiveInt = 1
    recycle_pages: PositiveInt = 50
    """Pages served by one context before it is replaced."""
    browser_recycle_pages: PositiveInt = 500
    """Pages served by one browser process before it is relaunched."""
    browser_rss_limit_mb: PositiveInt = 1200
    """Browser process-tree RSS that triggers a drain-and-relaunch."""
    navigation_timeout_s: float = Field(default=30.0, gt=0)
    """One deadline for goto + settle (V1 applied it twice)."""
    settle_s: float = Field(default=3.0, ge=0)
    """Max wait for network idle after DOMContentLoaded, inside the navigation deadline."""
    operation_timeout_s: float = Field(default=10.0, gt=0)
    launch_timeout_s: float = Field(default=30.0, gt=0)
    acquire_timeout_s: float = Field(default=30.0, gt=0)
    relaunch_attempts: PositiveInt = 3
    max_body_bytes: PositiveInt = 5 * _MIB
    blocked_resource_types: CsvList = Field(default_factory=lambda: ["image", "font", "media"])
    """Cost control, not filtering (P6 attaches through the interception hook)."""
    headless: bool = True
    click_discovery: Annotated[ClickMode, BeforeValidator(_click_mode)] = ClickMode.AUTO
    """``off``: static extraction only. ``auto`` (default): click the controls whose text/attributes
    say download, wait, reveal or redirect. ``on``: also controls of uncertain purpose. Either way
    nothing is submitted, navigated or downloaded: ``window.open`` is stubbed, submits and non-GET
    sub-requests are cancelled, main-frame navigations are aborted and recorded, and every
    destination still goes through the SSRF check and, later, URL admission. Unsafe controls
    (payment, login, account, delete, POST forms) are never clicked. See ``clickdiscovery.py``."""
    click_discovery_max: PositiveInt = 10
    """Clicks per page in ``auto`` mode."""
    click_discovery_max_on: PositiveInt = 40
    """Clicks per page in ``on`` mode."""
    click_discovery_budget_s: float = Field(default=8.0, gt=0)
    """Total interaction time per page (enumeration + all clicks + waits)."""
    click_wait_s: float = Field(default=1.5, gt=0)
    """Wait per interaction for JavaScript, countdowns and delayed redirects."""
    click_scan_max: PositiveInt = 200
    """Controls enumerated per page (candidates beyond it are not considered)."""
    proxy: str | None = None
    egress_guard: bool | None = None
    """Route all browser traffic through the in-process validating egress proxy (closes R-1, DNS
    rebinding). ``None`` = on unless an external ``proxy`` (Tor/SOCKS) is configured; ``True``
    together with ``proxy`` is a configuration error; ``False`` restores the unpinned
    pre-Phase-5 behaviour."""

    @model_validator(mode="after")
    def _check_egress(self) -> Self:
        if self.egress_guard is True and self.proxy:
            raise ValueError("browser.egress_guard cannot be combined with browser.proxy")
        return self

    @property
    def egress_guard_enabled(self) -> bool:
        return self.proxy is None if self.egress_guard is None else self.egress_guard


class TorSettings(BaseModel):
    socks_proxy: str | None = None
    """Explicit ``socks5h://host:port``; else ``TOR_SOCKS_PROXY``/``TOR_SOCKS_PORT``/probe."""
    probe_ports: list[int] = Field(default_factory=lambda: [9050, 9150])
    health_interval_s: float = Field(default=30.0, gt=0)


class NetworkHealthSettings(BaseModel):
    """Per-process local-outage detection (V1 N1-N7, P4 design §16)."""

    enabled: bool = True
    trigger_threshold: PositiveInt = 10
    probe_timeout_s: float = Field(default=5.0, gt=0)
    probe_endpoints: CsvList = Field(
        default_factory=lambda: [
            "https://www.gstatic.com/generate_204",
            "https://www.msftconnecttest.com/connecttest.txt",
            "https://captive.apple.com/hotspot-detect.html",
        ]
    )
    confirm_delay_s: float = Field(default=5.0, ge=0)
    recovery_probe_interval_s: float = Field(default=15.0, gt=0)
    recovery_confirm_rounds: PositiveInt = 2

    @model_validator(mode="after")
    def _two_endpoints(self) -> Self:
        if self.enabled and len(self.probe_endpoints) < 2:
            raise ValueError("network health needs at least two independent probe_endpoints")
        return self


class PoolSettings(BaseModel):
    """Local capacity of one worker pool. Domain politeness is P3's, not this."""

    processes: PositiveInt = 1
    concurrency: PositiveInt = 8
    idle_poll_min_s: float = Field(default=0.2, gt=0)
    idle_poll_max_s: float = Field(default=2.0, gt=0)
    attempt_grace_s: float = Field(default=5.0, ge=0)
    """Added to the fetcher's own total deadline for the runtime's hard cap."""
    shutdown_grace_s: float = Field(default=20.0, ge=0)
    report_retry_s: float = Field(default=0.5, gt=0)
    """Pause between retries of an outcome report while the frontier is unavailable."""


class RateLimitBackoffSettings(BaseModel):
    """Per-domain interval widening after 429 / ``Retry-After`` (P6 X-14, crawlers/backoff.py)."""

    enabled: bool = True
    base_s: float = Field(default=5.0, gt=0)
    """Interval after the first 429; doubles per consecutive 429 from this process."""
    max_s: float = Field(default=600.0, gt=0)
    """Ceiling for the interval, including any ``Retry-After`` the server asks for."""
    min_window_s: float = Field(default=60.0, gt=0)
    """The widened interval stays at least this long before the sweep may clear it."""


class WorkersSettings(BaseModel):
    http: PoolSettings = Field(default_factory=lambda: PoolSettings(concurrency=32))
    browser: PoolSettings = Field(default_factory=lambda: PoolSettings(concurrency=2))
    tor: PoolSettings = Field(default_factory=lambda: PoolSettings(concurrency=8))
    fetch: HttpFetchSettings = Field(default_factory=HttpFetchSettings)
    browser_engine: BrowserSettings = Field(default_factory=BrowserSettings)
    tor_network: TorSettings = Field(default_factory=TorSettings)
    network_health: NetworkHealthSettings = Field(default_factory=NetworkHealthSettings)
    rate_limit_backoff: RateLimitBackoffSettings = Field(default_factory=RateLimitBackoffSettings)
    recover_every_s: float = Field(default=30.0, gt=0)
    """How often each worker process runs ``frontier.recover()`` (safe concurrently)."""


class LoggingSettings(BaseModel):
    level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    format: LogFormat = LogFormat.JSON


class MetricsSettings(BaseModel):
    enabled: bool = True
    namespace: str = Field(default="crawler2", pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    port: int = Field(default=9100, ge=1, le=65535)
    """Base port; each process role adds its own offset (``ROLE_PORT_OFFSETS``)."""
    bind: str = "127.0.0.1"
    """Listen address of /metrics. Loopback by default; set to a private interface address
    (never a public one) on hosts a remote Prometheus scrapes."""


class ResourceLimits(BaseModel):
    """Per-host budgets. Enforced by the worker pools that arrive in P4/P9."""

    max_memory_mb: PositiveInt = 512
    http_concurrency: PositiveInt = 64
    browser_contexts: PositiveInt = 2
    gpu_vram_mb: int = Field(default=0, ge=0)


class ExtractionSettings(BaseModel):
    """P5 extraction consumer (docs/phases/p05-extraction-page-intelligence/design.md)."""

    consumer_group: str = Field(default="extraction", pattern=r"^[a-z0-9._-]{1,64}$")
    batch_size: PositiveInt = 50
    block_ms: PositiveInt = 2000
    claim_idle_ms: PositiveInt = 60_000
    """Pending entries idle this long (a dead consumer's) are reclaimed."""
    archival_sample_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    """Default ``ArchivalProfile.sample_rate`` until P7/P12 supply profiles."""


class FilterSettings(BaseModel):
    """P6 filter runtime (docs/phases/p06-filter-discovery/design.md §14, §17).

    The decision policy (block threshold, blockable classes) is part of each
    published ruleset, not of process configuration, so decisions are
    reproducible from the ruleset id.
    """

    ruleset_name: str = Field(default="default", pattern=r"^[a-z0-9._-]{1,64}$")
    reload_interval_s: float = Field(default=15.0, gt=0)
    browser_interception: bool = True
    """Browser pools consult the active ruleset (an empty/absent ruleset allows everything)."""
    decision_ttl_s: PositiveInt = 90 * 24 * 3600
    """F6 decision-history rows expire after this."""


class DiscoverySettings(BaseModel):
    """P6 discovery admission, seeds and the static M1 policy (design §10, §16, §22)."""

    consumer_group: str = Field(default="discovery-admission", pattern=r"^[a-z0-9._-]{1,64}$")
    batch_size: PositiveInt = 50
    block_ms: PositiveInt = 2000
    claim_idle_ms: PositiveInt = 60_000
    revisit_after_s: float = Field(default=24 * 3600.0, ge=0)
    """A rediscovered URL is admitted again once its last admission is this old (Q3)."""
    blocked_retry_s: float = Field(default=900.0, ge=0)
    """A URL that crawl policy refused is admitted again this long after the refusal, instead of
    waiting out ``revisit_after_s``: a refusal fetched nothing, so it must not use up the revisit
    window. 0 keeps the full window."""
    policy_sync: bool = True
    """At start, if the crawl policy changed since the last start (allowed domains, mode, hops,
    redirects, review leads), re-admit the URLs it had refused (``crawler2-discover seeds`` and
    ``crawler2-discover policy-sync``)."""
    seed_revisit_s: float = Field(default=6 * 3600.0, gt=0)
    """``crawler2-discover seeds --every`` default (Q3)."""
    scope_refresh_s: float = Field(default=60.0, gt=0)
    """How often an admission process re-reads the rooted-site list (F11)."""
    priority_seed: int = Field(default=70, ge=0, le=100)
    priority_search: int = Field(default=60, ge=0, le=100)
    priority_link: int = Field(default=50, ge=0, le=100)
    priority_leaf: int = Field(default=40, ge=0, le=100)


class IntelligenceSettings(BaseModel):
    """P7 source-profile projection and admission advice (P7 design §9, ADR-023)."""

    advice_enabled: bool = False
    """P6 admission consults P7 source advice. Off by default: admission is then
    exactly the P6 behaviour (B.5 #1)."""
    projection: str = Field(default="sources", pattern=r"^[a-z0-9._-]{1,64}$")
    poll_interval_s: float = Field(default=30.0, gt=0)
    retry_max_s: float = Field(default=300.0, gt=0)
    max_buckets_per_cycle: PositiveInt = 60
    outbox_retention_s: PositiveInt = 14 * 24 * 3600
    """Must equal the outbox TTL (ADR-013); older buckets count as lost (gap)."""
    retention_margin_s: PositiveInt = 3600
    """Buckets this close to expiry are not trusted for a rebuild."""
    dedupe_window: PositiveInt = 200_000
    """Idempotency keys remembered by the reader to drop duplicate facts."""
    snapshot_refresh_s: float = Field(default=300.0, gt=0)
    max_snapshot_age_s: float = Field(default=1800.0, gt=0)
    """An admission snapshot older than this gives no advice (fallback)."""
    max_lag_s: float = Field(default=3600.0, gt=0)
    """A projection checkpoint lagging more than this gives no advice (fallback)."""


class FeedbackSettings(BaseModel):
    """P11 match feedback (docs/phases/p11-feedback-loop/design.md §6)."""

    enabled: bool = False
    """P6 admission adds the P11 priority boost. Off by default: admission is then
    exactly the P6/P7 behaviour (B.5 #1). The consumer may run either way."""
    consumer_group: str = Field(default="crawl-feedback", pattern=r"^[a-z0-9._-]{1,64}$")
    batch_size: PositiveInt = 50
    block_ms: PositiveInt = 2000
    claim_idle_ms: PositiveInt = 60_000
    snapshot_refresh_s: float = Field(default=60.0, gt=0)
    max_snapshot_age_s: float = Field(default=900.0, gt=0)
    """An admission snapshot older than this gives no boost (fallback)."""
    tau_days: float = Field(default=14.0, gt=0)
    max_source_boost: int = Field(default=15, ge=0, le=50)
    max_pattern_boost: int = Field(default=5, ge=0, le=50)
    max_total_boost: int = Field(default=20, ge=0, le=50)
    explore_percent: int = Field(default=20, ge=0, le=100)


class EvidenceSettings(BaseModel):
    """P12 evidence collector & finalizer (docs/phases/p12-evidence-collector/design.md)."""

    consumer_group: str = Field(default="evidence-collector", pattern=r"^[a-z0-9._-]{1,64}$")
    batch_size: PositiveInt = 50
    block_ms: PositiveInt = 2000
    claim_idle_ms: PositiveInt = 60_000
    max_media_per_match: int = Field(default=50, ge=1, le=500)
    max_sources: int = Field(default=50, ge=1, le=500)
    """Source pages recorded per evidence item; more are counted and declared truncated."""
    sighting_window_days: int = Field(default=90, ge=1, le=3650)
    max_artifact_bytes: PositiveInt = 32 * 1024 * 1024
    """Larger artifacts are not read for verification or packaging (declared, not dropped)."""
    max_package_bytes: PositiveInt = 256 * 1024 * 1024
    """Upper bound on the bytes of one exported case package (it is assembled in memory)."""


class AnalyticsSettings(BaseModel):
    """P13 offline analytics (docs/phases/p13-analytics/design.md).

    Exports read the crawler2 keyspace with full token-range scans; they never write
    to Scylla, Redis or MinIO. Everything is written under ``root``.
    """

    root: Path = Path("var/analytics")
    """Exports, run records, derived graphs and clusters (git-ignored under var/)."""
    segments: int = Field(default=64, ge=1, le=4096)
    """Token-range segments per table: the unit of checkpointing and retry."""
    max_retries: int = Field(default=3, ge=0, le=20)
    retry_backoff_s: float = Field(default=2.0, ge=0)
    duckdb_memory_limit: str = Field(default="1GB", pattern=r"^[0-9]+(\.[0-9]+)?\s*[KMGT]i?B$")
    duckdb_threads: int = Field(default=2, ge=1, le=64)


class MediaSettings(BaseModel):
    """P8 media registry (docs/phases/p08-media-registry/design.md, ADR-024).

    Probe/hash defaults are the approved initial values (P8 Q2); they are
    assumptions, not performance-validated.
    """

    locator_ignore_params: CsvList = Field(
        default_factory=lambda: ["exp", "expires", "hash", "sig", "signature", "token"]
    )
    """Query parameters left out of a media's identity (its stable locator). A link with
    per-visit values (``exp``, ``hash``, a base64 ``dl`` payload) would otherwise be a new media on
    every visit. Empty: identity is the whole URL, as before. Changing it changes media ids."""
    max_link_renewals: PositiveInt = 3
    """How often one content's expired source link is renewed within 24 h (``source_expired``)."""
    reader: str = Field(default="resolver", pattern=r"^[a-z0-9._-]{1,64}$")
    """Name of the resolver's reader-state row (one active reader per name)."""
    lease_ttl_s: float = Field(default=60.0, gt=0)
    """Resolver lease; a standby takes over this long after the owner stops renewing."""
    poll_interval_s: float = Field(default=15.0, gt=0)
    retry_max_s: float = Field(default=300.0, gt=0)
    max_buckets_per_cycle: PositiveInt = 60
    outbox_retention_s: PositiveInt = 14 * 24 * 3600
    """Must equal the outbox TTL (ADR-013); an older checkpoint is a gap (halt)."""
    retention_margin_s: PositiveInt = 3600
    lag_warn_s: PositiveInt = 3 * 24 * 3600
    lag_critical_s: PositiveInt = 7 * 24 * 3600
    reprobe_after_s: PositiveInt = 7 * 24 * 3600
    rehash_after_s: PositiveInt = 30 * 24 * 3600
    """Re-hash interval for media whose probes carry no validator at all."""
    probe_concurrency: PositiveInt = 8
    probe_per_host_interval_s: float = Field(default=2.0, ge=0)
    probe_lease_s: PositiveInt = 300
    hash_concurrency: PositiveInt = 2
    hash_per_host_concurrency: PositiveInt = 1
    hash_max_bytes: PositiveInt = 8 * 1024**3
    """Above this, no content key and no encode (outcome ``too_large``)."""
    hash_timeout_s: float = Field(default=3600.0, gt=0)
    hash_read_timeout_s: float = Field(default=60.0, gt=0)
    """Inactivity bound between two received chunks of a hash read."""
    queue_block_s: float = Field(default=2.0, gt=0)
    ssrf_allowed_networks: CsvList = Field(default_factory=list)
    """CIDRs exempt from the SSRF guard. Empty in production; fixtures/tests only."""
    claim_emit_grace_s: float = Field(default=300.0, gt=0)
    """An encode claim without ``emitted_at`` this old is re-emitted by the sweeper."""
    sweep_interval_s: float = Field(default=60.0, gt=0)
    sweep_lookback_days: PositiveInt = 2
    consumer_group: str = Field(default="media-registry", pattern=r"^[a-z0-9._-]{1,64}$")
    """Group on representation.ready / encode.failed (fingerprinter streams, design §7.3)."""
    batch_size: PositiveInt = 50
    block_ms: PositiveInt = 2000
    claim_idle_ms: PositiveInt = 60_000

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.lag_critical_s < self.lag_warn_s:
            raise ValueError("lag_critical_s must be >= lag_warn_s")
        if self.lag_critical_s >= self.outbox_retention_s:
            raise ValueError("lag_critical_s must alarm before the outbox retention expires")
        return self


class SearchSettings(BaseModel):
    """P6 search discovery adapters (design §15)."""

    engines: CsvList = Field(default_factory=lambda: ["duckduckgo", "bing", "brave", "ahmia"])
    max_results: PositiveInt = 20
    timeout_s: float = Field(default=15.0, gt=0)
    blocked_cooldown_queries: PositiveInt = 999
    """V1 default: after a captcha/verification page the engine sits out this many queries."""
    pause_s: float = Field(default=2.0, ge=0)
    """Pause between two requests to the same engine."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CRAWLER2_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    environment: Environment = Environment.DEV
    service: str = Field(default="crawler2", pattern=r"^[a-z][a-z0-9_]*$")
    host_id: str = Field(default="dev-1", pattern=HOST_ID_PATTERN)
    roles: RoleList = Field(default_factory=list)
    # Cache/scratch only (ADR-006: no authoritative local state).
    scratch_dir: Path = Path("/tmp/crawler2")  # noqa: S108 — scratch by definition

    redis: RedisSettings = Field(default_factory=RedisSettings)
    scylla: ScyllaSettings = Field(default_factory=ScyllaSettings)
    minio: MinioSettings = Field(default_factory=MinioSettings)
    events: EventSettings = Field(default_factory=EventSettings)
    frontier: FrontierSettings = Field(default_factory=FrontierSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    metrics: MetricsSettings = Field(default_factory=MetricsSettings)
    limits: ResourceLimits = Field(default_factory=ResourceLimits)
    workers: WorkersSettings = Field(default_factory=WorkersSettings)
    extraction: ExtractionSettings = Field(default_factory=ExtractionSettings)
    filter: FilterSettings = Field(default_factory=FilterSettings)
    discovery: DiscoverySettings = Field(default_factory=DiscoverySettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    intelligence: IntelligenceSettings = Field(default_factory=IntelligenceSettings)
    media: MediaSettings = Field(default_factory=MediaSettings)
    feedback: FeedbackSettings = Field(default_factory=FeedbackSettings)
    evidence: EvidenceSettings = Field(default_factory=EvidenceSettings)
    analytics: AnalyticsSettings = Field(default_factory=AnalyticsSettings)

    def _check_production_secrets(self) -> None:
        """P14 (TC-065): a production process refuses to start without authenticated backends
        and with placeholder or root-looking credentials."""
        problems: list[str] = []
        if self.redis.password is None:
            problems.append("redis.password is not set (Redis must require authentication)")
        if self.scylla.username is None or self.scylla.password is None:
            problems.append("scylla.username/password are not set (PasswordAuthenticator)")
        if not self.scylla.tls_enabled and not self.scylla.plaintext_acknowledged:
            problems.append(
                "scylla.tls_enabled is false (set tls_enabled, or plaintext_acknowledged "
                "for a loopback-only single-machine stack)"
            )
        key, secret = self.minio.access_key, self.minio.secret_key
        if key is None or secret is None:
            problems.append("minio.access_key/secret_key are not set")
        else:
            if key.get_secret_value().lower() in _ROOT_LIKE_USERS:
                problems.append(
                    "minio.access_key looks like a root/default user; use a "
                    "least-privilege service user"
                )
            if (
                secret.get_secret_value().lower() in _PLACEHOLDER_SECRETS
                or len(secret.get_secret_value()) < 16
            ):
                problems.append("minio.secret_key is a placeholder or shorter than 16 characters")
        if problems:
            raise ValueError("production configuration refused: " + "; ".join(problems))

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if len(set(self.roles)) != len(self.roles):
            raise ValueError(f"duplicate roles: {[r.value for r in self.roles]}")
        if WorkerRole.ENCODER in self.roles and self.limits.gpu_vram_mb == 0:
            raise ValueError("role 'encoder' requires limits.gpu_vram_mb > 0 (GPU hosts only)")
        if self.environment is Environment.PROD:
            self._check_production_secrets()
            exempt = {
                "workers.fetch": self.workers.fetch.ssrf_allowed_networks,
                "media": self.media.ssrf_allowed_networks,
            }
            bad = sorted(name for name, nets in exempt.items() if nets)
            if bad:
                raise ValueError(
                    f"ssrf_allowed_networks must be empty when environment=prod (set in: {bad})"
                )
        return self
