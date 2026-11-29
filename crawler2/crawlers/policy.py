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

import ipaddress
from dataclasses import dataclass, replace
from enum import StrEnum
from urllib.parse import urlsplit

from crawler2.core.configuration.settings import StrictMode, StrictSettings

__all__ = [
    "Disposition",
    "LinkClass",
    "NavStep",
    "NavigationDecision",
    "NavigationPolicy",
    "NavigationRecord",
    "Provenance",
    "StrictMode",
    "Verdict",
    "host_in_domains",
    "normalize_host",
]

_SCHEMES = frozenset({"http", "https"})


class LinkClass(StrEnum):
    ORDINARY = "ordinary"
    CANDIDATE_DOWNLOAD = "candidate_download"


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


@dataclass(frozen=True, slots=True)
class NavStep:
    url: str
    disposition: Disposition
    verdict: Verdict
    reason: str
    status: int | None = None
    external: bool = False
    hops_consumed: int = 0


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

    @property
    def external_hops_consumed(self) -> int:
        return self.provenance.external_hops_consumed

    @property
    def blocked_destination_requested(self) -> bool:
        return False  # a blocked destination is never sent; kept explicit for audit readers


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

    def __post_init__(self) -> None:
        if not self.allowed_domains:
            raise ValueError("a strict navigation policy needs at least one allowed domain")
        if self.max_external_hops < 0:
            raise ValueError("max_external_hops must be >= 0")

    @classmethod
    def build(
        cls, mode: StrictMode, domains: list[str], max_external_hops: int = 3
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
        return cls(mode, frozenset(canonical), max_external_hops)

    @classmethod
    def from_settings(cls, s: StrictSettings) -> NavigationPolicy | None:
        if s.mode is None:
            return None
        return cls.build(s.mode, s.allowed_domains, s.max_external_redirect_hops)

    def is_internal(self, host: str) -> bool:
        return host_in_domains(host, self.allowed_domains)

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

    @staticmethod
    def adopt(provenance: Provenance, decision: NavigationDecision) -> Provenance:
        """Provenance after the request for an *allowed* decision is sent."""
        if not decision.allowed:
            raise ValueError("cannot adopt a blocked decision")
        charged = decision.destination_url if decision.external else provenance.charged_url
        return replace(
            provenance, external_hops_consumed=decision.hops_consumed, charged_url=charged
        )
