"""Strict navigation policy: may this URL be requested, given where the chain came from?

Transport-independent (no Redis, Scylla, Playwright or sockets): a fetcher asks
``NavigationPolicy.decide`` *before every request it would send* (the initial URL and
every redirect target) and acts on the verdict. Phase 2 enforces it on the HTTP path
(``HttpFetcher``, hence ``TorFetcher``); browser, frontier and Selenium are not wired.

Two presets of one policy:

``internal_strict``
    Only the configured piracy-site domains. Any external destination is blocked.
    No hop ceiling on internal navigation (loop detection stays in the fetcher).
``external_strict``
    Internal navigation as above, plus: a **candidate download link** may leave the
    allowed domains. Every redirect hop whose destination is external consumes one hop
    of *that link's* budget (``max_external_hops``, default 3); internal hops are free.
    A direct external candidate link is hop 1. Ordinary (non-download) links never
    leave the allowed domains. An exhausted budget blocks before the request is sent.

Accounting lives in ``Provenance`` (immutable; the fetcher evolves a copy per hop and
returns the final one in ``NavigationRecord``). The budget belongs to the originating
link (``link_id``), not to a URL, worker or job: the same external URL reached from two
links is two budgets, and a retry that carries its provenance continues the same budget.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from crawler2.core.configuration.settings import StrictMode, StrictSettings

__all__ = [
    "Disposition",
    "LinkClass",
    "NavStep",
    "NavigationDecision",
    "NavigationPolicy",
    "NavigationRecord",
    "NavigationTracker",
    "Provenance",
    "StrictMode",
    "TraversalStatus",
    "Verdict",
    "host_in_domains",
    "link_id_for",
    "normalize_host",
    "utc_now",
]

_SCHEMES = frozenset({"http", "https"})


class LinkClass(StrEnum):
    ORDINARY = "ordinary"
    CANDIDATE_DOWNLOAD = "candidate_download"


_PROV_FIELDS = (
    "link_id",
    "origin_page_url",
    "link_url",
    "origin_domain",
    "chain_id",
    "external_hops_consumed",
    "charged_url",
    "resume_url",
    "link_kind",
    "classification_confidence",
    "strict_mode",
    "max_external_hops",
)


def link_id_for(page_url: str, link_url: str) -> str:
    """Stable id of a link (page -> target edge): same inputs, same id, forever.

    Derived, never random, so re-extraction, retries, requeues and crashes cannot mint a new
    identity (and with it a fresh external-hop budget).
    """
    digest = hashlib.sha256(f"{page_url}\n{link_url}".encode()).hexdigest()[:24]
    return f"lnk_{digest}"


class Verdict(StrEnum):
    ALLOW_INTERNAL = "allow_internal"
    ALLOW_EXTERNAL_DOWNLOAD = "allow_external_download"
    BLOCK_EXTERNAL = "block_external"
    BLOCK_BUDGET_EXHAUSTED = "block_budget_exhausted"
    BLOCK_INVALID = "block_invalid"

    @property
    def allowed(self) -> bool:
        return self in (Verdict.ALLOW_INTERNAL, Verdict.ALLOW_EXTERNAL_DOWNLOAD)


@dataclass(frozen=True, slots=True)
class Provenance:
    """Where a navigation came from; stable across redirects and retries.

    ``link_id`` identifies the originating link (e.g. its extracted-link id, or any
    stable string the caller derives from page + link); it owns the external budget.
    ``external_hops_consumed`` / ``charged_url`` are the only mutable-by-evolution
    fields: ``charged_url`` is the URL whose entry was already charged, so a retry
    that resumes at it is not charged twice.
    """

    link_id: str
    origin_page_url: str
    link_url: str
    link_class: LinkClass = LinkClass.ORDINARY
    origin_domain: str = ""
    chain_id: str = ""
    external_hops_consumed: int = 0
    charged_url: str | None = None
    resume_url: str | None = None
    """Where a retry continues (the hop that failed), set by the worker on fail/defer."""
    link_kind: str | None = None
    """``LinkKind`` value assigned at classification (informational; policy uses link_class)."""
    classification_confidence: float | None = None
    strict_mode: str | None = None
    """Mode/ceiling the admitting process used. Informational: the *worker's* policy decides."""
    max_external_hops: int | None = None

    def to_json(self) -> str:
        """Compact, versioned form carried in the Redis task (``TaskContext.payload``)."""
        doc: dict[str, Any] = {"v": 1, "link_class": self.link_class.value}
        for name in _PROV_FIELDS:
            value = getattr(self, name)
            if value not in (None, "", 0):
                doc[name] = value
        return json.dumps(doc, separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> Provenance:
        doc = json.loads(raw)
        if doc.get("v") != 1:
            raise ValueError(f"unsupported provenance version: {doc.get('v')!r}")
        fields = {name: doc[name] for name in _PROV_FIELDS if name in doc}
        return cls(link_class=LinkClass(doc["link_class"]), **fields)

    @classmethod
    def for_seed(cls, url: str) -> Provenance:
        """A top-level request with no originating page (seed, revisit): ordinary."""
        host = normalize_host(url) or ""
        return cls(link_id=f"seed:{url}", origin_page_url=url, link_url=url, origin_domain=host)


@dataclass(frozen=True, slots=True)
class NavigationDecision:
    verdict: Verdict
    reason: str
    destination_url: str
    destination_domain: str | None
    external: bool = False
    hops_consumed: int = 0
    """External hops consumed *after* this decision (charged only if allowed)."""

    @property
    def allowed(self) -> bool:
        return self.verdict.allowed


class Disposition(StrEnum):
    FETCHED = "fetched"
    BLOCKED = "blocked"
    FAILED = "failed"
    """Policy-approved and sent, but the transport failed or timed out."""


class TraversalStatus(StrEnum):
    """Final disposition of one policed fetch (the persistable verdict)."""

    SUCCESS = "success"
    BUDGET_EXHAUSTED = "budget_exhausted"
    POLICY_BLOCKED = "policy_blocked"
    FETCH_FAILED = "fetch_failed"
    TIMEOUT = "timeout"
    REDIRECT_LOOP = "redirect_loop"
    REDIRECT_LIMIT = "redirect_limit"
    """More redirect transitions than ``max_redirects`` (initial request is hop 0)."""
    SSRF_BLOCKED = "ssrf_blocked"


@dataclass(frozen=True, slots=True)
class NavStep:
    url: str
    disposition: Disposition
    verdict: Verdict
    reason: str
    status: int | None = None
    external: bool = False
    hops_consumed: int = 0
    at: str = ""
    """UTC ISO-8601 time the step was decided/answered."""


@dataclass(frozen=True, slots=True)
class NavigationRecord:
    """What a policed fetch saw and did not see (input to a future traversal record)."""

    mode: StrictMode
    provenance: Provenance
    """The *final* provenance (hops consumed); resume a retry with it."""
    max_external_hops: int
    steps: tuple[NavStep, ...] = ()
    last_fetched_url: str | None = None
    blocked_source_url: str | None = None
    blocked_url: str | None = None
    blocked_source_domain: str | None = None
    blocked_domain: str | None = None
    blocked_verdict: Verdict | None = None
    stop_reason: str | None = None
    """None when the chain ended normally; else e.g. ``external_not_permitted``,
    ``budget_exhausted``, ``redirect_loop``, ``invalid_destination``, ``transport_failure``."""
    pending_url: str | None = None
    """The approved URL whose request failed in transport (a retry resumes here)."""
    status: TraversalStatus = TraversalStatus.SUCCESS
    started_at: str = ""
    finished_at: str = ""
    surface: str = "http"
    """Which enforcement surface produced the record: ``http`` or ``browser``."""

    @property
    def external_hops_consumed(self) -> int:
        return self.provenance.external_hops_consumed

    def resume_provenance(self) -> Provenance:
        """Provenance for a retry/requeue of this traversal (hops carried, resume point set)."""
        return _resume(self.provenance, self.pending_url or self.last_fetched_url)

    def to_dict(self) -> dict[str, Any]:
        """The crawler-side persistence contract (JSON-safe; field list in docs, Phase 3)."""
        p = self.provenance
        return {
            "v": 1,
            "link_id": p.link_id,
            "origin_domain": p.origin_domain,
            "origin_page_url": p.origin_page_url,
            "link_url": p.link_url,
            "link_class": p.link_class.value,
            "link_kind": p.link_kind,
            "classification_confidence": p.classification_confidence,
            "chain_id": p.chain_id,
            "resume_url": p.resume_url,
            "charged_url": p.charged_url,
            "mode": self.mode.value,
            "max_external_hops": self.max_external_hops,
            "external_hops_consumed": p.external_hops_consumed,
            "surface": self.surface,
            "status": self.status.value,
            "stop_reason": self.stop_reason,
            "last_fetched_url": self.last_fetched_url,
            "blocked": None
            if self.blocked_url is None
            else {
                "source_url": self.blocked_source_url,
                "destination_url": self.blocked_url,
                "source_domain": self.blocked_source_domain,
                "destination_domain": self.blocked_domain,
                "verdict": self.blocked_verdict.value if self.blocked_verdict else None,
            },
            "pending_url": self.pending_url,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "steps": [
                {
                    "url": s.url,
                    "disposition": s.disposition.value,
                    "verdict": s.verdict.value,
                    "reason": s.reason,
                    "status": s.status,
                    "external": s.external,
                    "hops_consumed": s.hops_consumed,
                    "at": s.at,
                }
                for s in self.steps
            ],
        }


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def normalize_host(url: str) -> str | None:
    """Lower-case, IDNA/punycode hostname of an http(s) URL; None if unusable.

    Ports, userinfo and a trailing dot are ignored/removed. Anything that is not an
    http(s) URL with a valid hostname is None (never "allowed by default").
    """
    try:
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in _SCHEMES:
            return None
        parts.port  # noqa: B018  (raises ValueError on a malformed port)
        host = parts.hostname
    except ValueError:
        return None
    return _canonical_host(host)


def _canonical_host(host: str | None) -> str | None:
    if not host:
        return None
    host = host.strip().rstrip(".").lower()
    if not host:
        return None
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def host_in_domains(host: str, domains: frozenset[str]) -> bool:
    """Hostname-boundary match: ``host == d`` or ``host`` is a subdomain of ``d``.

    IP-literal entries match exactly only. Never a substring test.
    """
    for domain in domains:
        if host == domain:
            return True
        if not _is_ip(domain) and host.endswith("." + domain):
            return True
    return False


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class NavigationPolicy:
    mode: StrictMode
    allowed_domains: frozenset[str]
    max_external_hops: int = 3
    follow_review_leads: bool = False

    def __post_init__(self) -> None:
        if not self.allowed_domains:
            raise ValueError("a strict navigation policy needs at least one allowed domain")
        if self.max_external_hops < 0:
            raise ValueError("max_external_hops must be >= 0")

    @classmethod
    def build(
        cls,
        mode: StrictMode,
        domains: list[str],
        max_external_hops: int = 3,
        follow_review_leads: bool = False,
    ) -> NavigationPolicy:
        canonical: set[str] = set()
        for raw in domains:
            value = raw.strip()
            if not value or (any(c in value for c in "/:@*?# ") and not _is_ip(value)):
                raise ValueError(f"not a bare domain name: {raw!r}")
            host = _canonical_host(value)
            if host is None:
                raise ValueError(f"not a valid domain name: {raw!r}")
            canonical.add(host)
        return cls(mode, frozenset(canonical), max_external_hops, follow_review_leads)

    @classmethod
    def from_settings(cls, s: StrictSettings) -> NavigationPolicy | None:
        if s.mode is None:
            return None
        return cls.build(
            s.mode, s.allowed_domains, s.max_external_redirect_hops, s.follow_review_leads
        )

    def is_internal(self, host: str) -> bool:
        return host_in_domains(host, self.allowed_domains)

    def domain_of(self, host: str) -> str | None:
        """The configured domain covering ``host`` (the originating piracy domain)."""
        matches = [d for d in self.allowed_domains if host_in_domains(host, frozenset({d}))]
        return max(matches, key=len) if matches else None

    def decide(
        self, url: str, provenance: Provenance, *, source_url: str | None = None
    ) -> NavigationDecision:
        """Verdict for requesting ``url`` next (``source_url`` = the redirecting URL).

        Pure: charging is reported in ``hops_consumed``; the caller adopts it with
        ``adopt`` only when it actually sends the request.
        """
        host = normalize_host(url)
        consumed = provenance.external_hops_consumed
        if host is None:
            return NavigationDecision(
                Verdict.BLOCK_INVALID,
                "invalid_or_unsupported_url",
                url,
                None,
                hops_consumed=consumed,
            )
        if self.is_internal(host):
            return NavigationDecision(
                Verdict.ALLOW_INTERNAL, "in_scope", url, host, hops_consumed=consumed
            )
        # External destination.
        if self.mode is StrictMode.INTERNAL_STRICT:
            return NavigationDecision(
                Verdict.BLOCK_EXTERNAL, "external_not_permitted", url, host, True, consumed
            )
        if provenance.link_class is not LinkClass.CANDIDATE_DOWNLOAD:
            return NavigationDecision(
                Verdict.BLOCK_EXTERNAL, "external_not_candidate_download", url, host, True, consumed
            )
        if url == provenance.charged_url:  # resuming at an already-charged hop
            return NavigationDecision(
                Verdict.ALLOW_EXTERNAL_DOWNLOAD, "resumed_charged_hop", url, host, True, consumed
            )
        if consumed >= self.max_external_hops:
            return NavigationDecision(
                Verdict.BLOCK_BUDGET_EXHAUSTED,
                "external_hop_budget_exhausted",
                url,
                host,
                True,
                consumed,
            )
        return NavigationDecision(
            Verdict.ALLOW_EXTERNAL_DOWNLOAD, "candidate_download_hop", url, host, True, consumed + 1
        )

    def decide_subrequest(
        self, url: str, provenance: Provenance, *, destination_host: str | None
    ) -> NavigationDecision:
        """Verdict for a non-navigation request (script, image, XHR, sub-frame, websocket).

        Never charges the budget. Allowed: in-scope hosts, and (candidate traversal only)
        the host of the external page currently being inspected. Third parties are refused.
        """
        host = normalize_host(url)
        consumed = provenance.external_hops_consumed
        if host is None:
            return NavigationDecision(
                Verdict.BLOCK_INVALID, "invalid_or_unsupported_url", url, None, False, consumed
            )
        if self.is_internal(host):
            return NavigationDecision(
                Verdict.ALLOW_INTERNAL, "in_scope", url, host, False, consumed
            )
        if (
            self.mode is StrictMode.EXTERNAL_STRICT
            and provenance.link_class is LinkClass.CANDIDATE_DOWNLOAD
            and destination_host is not None
            and host == destination_host
        ):
            return NavigationDecision(
                Verdict.ALLOW_EXTERNAL_DOWNLOAD,
                "same_host_as_destination",
                url,
                host,
                True,
                consumed,
            )
        return NavigationDecision(
            Verdict.BLOCK_EXTERNAL, "external_subrequest_not_permitted", url, host, True, consumed
        )

    @staticmethod
    def adopt(provenance: Provenance, decision: NavigationDecision) -> Provenance:
        """Provenance after the request for an *allowed* decision is sent."""
        if not decision.allowed:
            raise ValueError("cannot adopt a blocked decision")
        charged = decision.destination_url if decision.external else provenance.charged_url
        return replace(
            provenance, external_hops_consumed=decision.hops_consumed, charged_url=charged
        )


class NavigationTracker:
    """Per-fetch bookkeeping shared by every enforcement surface (HTTP and browser).

    ``check`` is the single gate for navigations: it decides, charges the budget when the
    request is going to be sent, and records the step. ``screen`` is the read-only gate for
    sub-requests. ``finish`` freezes the audit record.
    """

    MAX_STEPS = 300

    def __init__(
        self, policy: NavigationPolicy, provenance: Provenance, *, surface: str = "http"
    ) -> None:
        self.policy = policy
        self.prov = provenance
        self.surface = surface
        self.steps: list[NavStep] = []
        self.last_fetched: str | None = None
        self.last_status: int | None = None
        self.stop: str | None = None
        self.blocked: tuple[NavigationDecision, str | None] | None = None
        self.started_at = utc_now()
        self.destination_host: str | None = None
        self._pending: dict[str, NavigationDecision] = {}

    @property
    def pending(self) -> str | None:
        return next(reversed(self._pending), None)

    @property
    def _decision(self) -> NavigationDecision | None:
        last = self.pending
        return self._pending[last] if last is not None else None

    def check(self, url: str, source_url: str | None) -> NavigationDecision:
        d = self.policy.decide(url, self.prov, source_url=source_url)
        if d.allowed:
            self.prov = self.policy.adopt(self.prov, d)
            self._pending[url] = d
            self.destination_host = d.destination_domain
            return d
        self._block(d, source_url)
        return d

    def screen(self, url: str, source_url: str | None = None) -> NavigationDecision:
        """Sub-request gate (never charges); blocks are recorded like navigation blocks."""
        d = self.policy.decide_subrequest(url, self.prov, destination_host=self.destination_host)
        if not d.allowed:
            self._block(d, source_url)
        return d

    def block_popup(self, url: str, source_url: str | None) -> NavigationDecision:
        """An unrelated popup/new tab (ad, tracker, shortener): refused, recorded, no charge."""
        host = normalize_host(url)
        d = NavigationDecision(
            Verdict.BLOCK_EXTERNAL,
            "popup_not_candidate_download",
            url,
            host,
            True,
            self.prov.external_hops_consumed,
        )
        self._block(d, source_url)
        return d

    def _block(self, d: NavigationDecision, source_url: str | None) -> None:
        if self.blocked is None:  # keep the FIRST block: later ones are consequences
            self.blocked = (d, source_url)
            self.stop = d.reason
        if len(self.steps) < self.MAX_STEPS:
            self.steps.append(
                NavStep(
                    d.destination_url,
                    Disposition.BLOCKED,
                    d.verdict,
                    d.reason,
                    None,
                    d.external,
                    d.hops_consumed,
                    utc_now(),
                )
            )

    def fetched(self, url: str, status: int) -> None:
        """A response arrived for an approved URL."""
        d = self._pending.pop(url, None)
        if d is None:
            return
        if len(self.steps) < self.MAX_STEPS:
            self.steps.append(
                NavStep(
                    url,
                    Disposition.FETCHED,
                    d.verdict,
                    d.reason,
                    status,
                    d.external,
                    d.hops_consumed,
                    utc_now(),
                )
            )
        self.last_fetched, self.last_status = url, status

    def finish(self, outcome: Any) -> NavigationRecord:
        steps = list(self.steps)
        stop = self.stop
        pending = self.pending
        for url, d in self._pending.items():  # approved, never answered
            steps.append(
                NavStep(
                    url,
                    Disposition.FAILED,
                    d.verdict,
                    d.reason,
                    None,
                    d.external,
                    d.hops_consumed,
                    utc_now(),
                )
            )
        if pending is not None:
            stop = stop or "transport_failure"
        b = self.blocked
        return NavigationRecord(
            mode=self.policy.mode,
            provenance=self.prov,
            max_external_hops=self.policy.max_external_hops,
            steps=tuple(steps),
            last_fetched_url=self.last_fetched,
            blocked_source_url=b[1] if b else None,
            blocked_url=b[0].destination_url if b else None,
            blocked_source_domain=normalize_host(b[1]) if b and b[1] else None,
            blocked_domain=b[0].destination_domain if b else None,
            blocked_verdict=b[0].verdict if b else None,
            stop_reason=stop,
            pending_url=pending,
            status=_status_of(stop, outcome),
            started_at=self.started_at,
            finished_at=utc_now(),
            surface=self.surface,
        )

    def resume_provenance(self) -> Provenance:
        """Provenance to store for a retry: carries consumed hops and where to resume."""
        return _resume(self.prov, self.pending or self.last_fetched)


def _resume(prov: Provenance, at: str | None) -> Provenance:
    # Only a traversal that already spent external hops needs to resume mid-chain; otherwise
    # the retry simply starts again from the candidate link.
    return replace(prov, resume_url=at if prov.external_hops_consumed > 0 else None)


def _status_of(stop: str | None, outcome: Any) -> TraversalStatus:
    value = getattr(outcome, "value", outcome)
    if stop == "external_hop_budget_exhausted":
        return TraversalStatus.BUDGET_EXHAUSTED
    if stop == "redirect_loop":
        return TraversalStatus.REDIRECT_LOOP
    if stop == "redirect_limit_exceeded":
        return TraversalStatus.REDIRECT_LIMIT
    if stop == "ssrf_blocked":
        return TraversalStatus.SSRF_BLOCKED
    if stop in (
        "external_not_permitted",
        "external_not_candidate_download",
        "invalid_or_unsupported_url",
        "external_subrequest_not_permitted",
        "popup_not_candidate_download",
    ):
        return TraversalStatus.POLICY_BLOCKED
    if value == "timeout":
        return TraversalStatus.TIMEOUT
    if value in ("ok", "not_modified", "media", "captcha", "needs_js", "blocked", "too_large"):
        return TraversalStatus.SUCCESS
    return TraversalStatus.FETCH_FAILED
