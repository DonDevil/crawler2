"""Discovery admission: filter → scope → revisit gate → P3 admission (design §9, §10).

Every URL that reaches the frontier from P6 (a discovered link, a seed, a
search result) goes through ``Admitter.admit``: one filter decision per
URL, the static M1 scope and revisit rules (§22 Q2/Q3), then
``Frontier.admit_many``. Decisions are recorded as data (F5/F6), bounded
by "write on admission or when the decision changes".

Priorities are static per provenance and the revisit interval is uniform.
The only P7 input is optional source advice (P7 design §9.4), asked after
P6's own filter, scope and revisit decisions: it can defer a URL of a host
in a negative state and choose the starting queue, never admit what P6
rejected. Without an advisor, or when P7 has no informed advice, admission is
unchanged (B.5 #1).

The optional P11 prioritizer (P11 design §6) raises the static priority by a
bounded boost for hosts and URL templates whose pages carried matching media,
and may start such a host on the browser when only the browser reached its
media and P7 has no informed opinion. It never lowers a priority and never
admits or rejects anything; without it, or on fallback, priorities are static.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Protocol

from antipiracy_contracts.events import EventEnvelope
from antipiracy_contracts.events.web import UrlsDiscovered
from antipiracy_contracts.ids import CorrelationId, CrawlJobId, ObservationId, UrlId
from antipiracy_contracts.models.web import LinkRelation, UrlRef

from crawler2.core.configuration import DiscoverySettings, ExecutionQueue
from crawler2.core.observability import Metrics, get_logger
from crawler2.crawlers.policy import (
    LinkClass,
    NavigationPolicy,
    Provenance,
    StrictMode,
    link_id_for,
    normalize_host,
)
from crawler2.extraction.linkclass import LinkKind, classify_link
from crawler2.filtering.inputs import host_of, link_input, redirect_inputs, registrable_domain
from crawler2.filtering.model import Action, Decision
from crawler2.filtering.store import RulesetHolder
from crawler2.frontier.model import Admission, AdmitOutcome, AdmitResult, TaskContext
from crawler2.intelligence.advice import SourceAdvice, SourceAdvisor, fallback
from crawler2.intelligence.feedback import PriorityDecision
from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.repositories import (
    AdmittedUrl,
    AttemptByCorrelation,
    DiscoveryRepository,
    FilterDecisionRow,
    PageObservationRepository,
    RedirectDecisionRow,
    ScopeSite,
    UrlAdmissionState,
)
from crawler2.storage.scylla.crawl_job_urls import JobUrlState
from crawler2.storage.scylla.review_candidates import ReviewCandidate

_log = get_logger("discovery.admission")

REASON: Final = {"seed": "seed", "search": "search", "link": "discovered", "leaf": "discovered"}
_NEW: Final = frozenset({AdmitOutcome.READY, AdmitOutcome.SCHEDULED})


class Origin(StrEnum):
    SEED = "seed"
    SEARCH = "search"
    LINK = "link"
    """An in-scope link: the target is on a rooted site."""
    LEAF = "leaf"
    """An external link from a rooted site: fetched once, its own links not followed."""


class Outcome(StrEnum):
    ADMITTED = "admitted"
    MERGED = "merged"
    BLOCKED = "blocked"
    OUT_OF_SCOPE = "out_of_scope"
    RECENT = "recent"
    REJECTED_FULL = "rejected_full"
    INVALID = "invalid"
    REDIRECT_BLOCKED = "redirect_blocked"
    SOURCE_DEFERRED = "source_deferred"
    """P7: the host is in a negative state and no probe is due (not a filter decision)."""


class JobUrlSink(Protocol):
    """The job-to-URL association store, as the admitter uses it."""

    def associate(
        self,
        crawl_job_id: CrawlJobId,
        *,
        url_id: UrlId,
        url: str,
        domain_id: Any,
        state: JobUrlState,
        at: datetime,
        task_id: str | None = None,
        shared_with_job: CrawlJobId | None = None,
    ) -> bool: ...


class Prioritizer(Protocol):
    def prioritize(self, url: UrlRef, base: int, now: datetime) -> PriorityDecision:
        """Must not raise or block (admission still guards the call)."""
        ...


class AdmissionSink(Protocol):
    """The part of the P3 frontier P6 uses."""

    def admit_many(self, admissions: Iterable[Admission]) -> list[AdmitResult]: ...


@dataclass(frozen=True, slots=True)
class Candidate:
    """One URL offered for admission, with its provenance."""

    url: UrlRef
    origin: Origin
    relation: LinkRelation = LinkRelation.ANCHOR
    source_url: str | None = None
    """The linking page (first party); None for seeds and search results."""
    context: TaskContext | None = None
    """Strict-navigation provenance: a candidate download keeps its own task per link."""


class Scope:
    """Rooted registrable domains (F11), cached and refreshed periodically."""

    def __init__(
        self,
        repo: DiscoveryRepository,
        *,
        refresh_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._refresh_s = refresh_s
        self._clock = clock
        self._sites: set[str] = set()
        self._next = 0.0

    def rooted(self, host: str) -> bool:
        now = self._clock()
        if now >= self._next:
            self._sites = {s.domain for s in self._repo.scope_sites()}
            self._next = now + self._refresh_s
        return registrable_domain(host) in self._sites

    def add(self, hosts: Iterable[str], *, origin: str, at: datetime, detail: str = "") -> None:
        new = sorted({registrable_domain(h) for h in hosts} - self._sites)
        if not new:
            return
        self._repo.add_scope_sites([ScopeSite(d, origin, at, detail) for d in new])
        self._sites.update(new)


class Admitter:
    def __init__(
        self,
        *,
        frontier: AdmissionSink,
        discovery: DiscoveryRepository,
        holder: RulesetHolder,
        settings: DiscoverySettings,
        decision_ttl_s: int,
        metrics: Metrics | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        advisor: SourceAdvisor | None = None,
        prioritizer: Prioritizer | None = None,
        job_urls: JobUrlSink | None = None,
    ) -> None:
        self._job_urls = job_urls
        self._frontier = frontier
        self._advisor = advisor
        self._prioritizer = prioritizer
        self._repo = discovery
        self._holder = holder
        self._s = settings
        self._ttl = decision_ttl_s
        self._clock = clock
        self._priority = {
            Origin.SEED: settings.priority_seed,
            Origin.SEARCH: settings.priority_search,
            Origin.LINK: settings.priority_link,
            Origin.LEAF: settings.priority_leaf,
        }
        self._outcomes = None
        self._decisions = None
        if metrics is not None:
            self._outcomes = metrics.counter(
                "discovery_admissions_total",
                "URLs offered for admission, by provenance and outcome",
                ["origin", "outcome"],
            )
            self._decisions = metrics.counter(
                "filter_decisions_total",
                "Filter decisions by context, classification, action and rule source",
                ["context", "classification", "action", "source"],
            )

    def admit(
        self,
        candidates: Sequence[Candidate],
        *,
        observation_id: ObservationId | None = None,
        revisit_after_s: float | None = None,
        crawl_job_id: CrawlJobId | None = None,
    ) -> dict[UrlId, Outcome]:
        """Decide and admit; the outcome per URL. Deterministic order (by url_id)."""
        now = self._clock()
        revisit = self._s.revisit_after_s if revisit_after_s is None else revisit_after_s
        self._holder.maybe_refresh()
        engine = self._holder.engine
        # One entry per (url, traversal context): two links to one URL stay two tasks.
        unique = {
            (c.url.url_id, _ctx_key(c)): c
            for c in sorted(candidates, key=lambda c: (str(c.url.url_id), _ctx_key(c)))
        }
        states = self._repo.admission_states(sorted({k[0] for k in unique}))
        outcomes: dict[UrlId, Outcome] = {}
        assoc: list[tuple[Candidate, JobUrlState, CrawlJobId | None]] = []
        rows: list[FilterDecisionRow] = []
        admissions: list[tuple[Candidate, Decision, Admission]] = []
        for (url_id, _), cand in unique.items():
            if cand.origin is Origin.LEAF and cand.source_url is None:
                raise ValueError("a leaf candidate needs its source page")
            inp = link_input(cand.url.url, source_url=cand.source_url, relation=cand.relation)
            if inp is None:
                self._set(outcomes, cand, Outcome.INVALID)
                continue
            decision = engine.decide(inp)
            self._count_decision("link", decision)
            state = states.get(url_id)
            if decision.action is Action.BLOCK:
                self._set(outcomes, cand, Outcome.BLOCKED)
                assoc.append((cand, JobUrlState.BLOCKED, None))
                if _changed(state, decision):
                    rows.append(self._row(cand, decision, Outcome.BLOCKED, now, observation_id))
                continue
            last = state.last_admitted_at if state else None
            if cand.context is None and last is not None and (now - last).total_seconds() < revisit:
                self._set(outcomes, cand, Outcome.RECENT)
                assoc.append((cand, JobUrlState.SKIPPED_RECENT, None))
                continue
            queue = ExecutionQueue.TOR if inp.host.endswith(".onion") else ExecutionQueue.HTTP
            informed = False
            if self._advisor is not None and queue is ExecutionQueue.HTTP:  # no Tor profiles
                advice = self._source_advice(cand.url, now)
                informed = advice.fallback is None
                if not advice.admit:
                    self._set(outcomes, cand, Outcome.SOURCE_DEFERRED)
                    assoc.append((cand, JobUrlState.SOURCE_DEFERRED, None))
                    _log.debug(
                        "source_deferred",
                        url=cand.url.url,
                        reason=advice.reason,
                        policy=advice.policy,
                    )
                    continue
                if advice.capability == ExecutionQueue.BROWSER.value:
                    queue = ExecutionQueue.BROWSER
            priority = self._priority[cand.origin]
            if self._prioritizer is not None:
                fb = self._feedback(cand.url, priority, now)
                priority = fb.priority
                if (
                    fb.capability == ExecutionQueue.BROWSER.value
                    and queue is ExecutionQueue.HTTP
                    and not informed
                ):
                    queue = ExecutionQueue.BROWSER
            admissions.append(
                (
                    cand,
                    decision,
                    Admission(
                        url=cand.url,
                        queue=queue,
                        priority=priority,
                        reason=REASON[cand.origin.value],
                        context=cand.context,
                        crawl_job_id=crawl_job_id,
                    ),
                )
            )
        results = self._frontier.admit_many(a for _, _, a in admissions) if admissions else []
        admitted: list[AdmittedUrl] = []
        for (cand, decision, admission), result in zip(admissions, results, strict=True):
            if not result.accepted:
                self._set(outcomes, cand, Outcome.REJECTED_FULL)
                assoc.append((cand, JobUrlState.REJECTED_FULL, None))
                continue
            outcome = Outcome.ADMITTED if result.outcome in _NEW else Outcome.MERGED
            if outcome is Outcome.ADMITTED or result.existing_job == crawl_job_id:
                assoc.append((cand, JobUrlState.QUEUED, None))  # this job owns the task
            else:  # another job's (or an untagged) active task already covers the URL
                assoc.append((cand, JobUrlState.JOINED, result.existing_job))
            self._set(outcomes, cand, outcome)
            if cand.context is None:  # per-URL revisit state is for ordinary tasks only
                admitted.append(
                    AdmittedUrl(
                        cand.url, now, cand.origin.value, admission.priority, admission.queue.value
                    )
                )
            rows.append(self._row(cand, decision, outcome, now, observation_id))
        self._associate(crawl_job_id, assoc, now)
        if rows:
            self._repo.record_decisions(rows, ttl_s=self._ttl)
        if admitted:
            self._repo.mark_admitted(admitted)
        return outcomes

    def _associate(
        self,
        crawl_job_id: CrawlJobId | None,
        assoc: list[tuple[Candidate, JobUrlState, CrawlJobId | None]],
        now: datetime,
    ) -> None:
        """Record every job-tagged candidate against the job, whatever admission decided.

        Global deduplication (one active task per URL) and the revisit window decide whether a task
        is created; they never decide whether the job met the URL. Idempotent, so a retried batch
        (the handler re-runs after a failure here) repeats nothing. A storage error propagates like
        the other durable admission writes.
        """
        if crawl_job_id is None or self._job_urls is None:
            return
        for cand, state, shared in assoc:
            self._job_urls.associate(
                crawl_job_id,
                url_id=cand.url.url_id,
                url=cand.url.url,
                domain_id=cand.url.domain_id,
                state=state,
                at=now,
                task_id=cand.context.task_id(str(cand.url.url_id))
                if cand.context
                else str(cand.url.url_id),
                shared_with_job=shared,
            )

    def _source_advice(self, url: UrlRef, now: datetime) -> SourceAdvice:
        """P7 is optional: any failure is today's behaviour (admit on http)."""
        assert self._advisor is not None  # noqa: S101 -- checked by the caller
        try:
            return self._advisor.advise(str(url.domain_id), now)
        except Exception:  # noqa: BLE001 -- P7 is optional (B.5 #1)
            _log.exception("source_advice_failed", url=url.url)
            return fallback("error")

    def _feedback(self, url: UrlRef, base: int, now: datetime) -> PriorityDecision:
        """P11 is optional: any failure is the static priority."""
        assert self._prioritizer is not None  # noqa: S101 -- checked by the caller
        try:
            fb = self._prioritizer.prioritize(url, base, now)
        except Exception:  # noqa: BLE001 -- P11 is optional (B.5 #1)
            _log.exception("feedback_priority_failed", url=url.url)
            return PriorityDecision(base, base, reason="error", fallback="error")
        if not 0 <= fb.priority <= 100:  # never trust a broken boost with the frontier
            return PriorityDecision(base, base, reason="invalid", fallback="invalid")
        return fb

    def _row(
        self,
        cand: Candidate,
        decision: Decision,
        outcome: Outcome,
        now: datetime,
        observation_id: ObservationId | None,
    ) -> FilterDecisionRow:
        doc = decision.to_doc() | {"origin": cand.origin.value}
        return FilterDecisionRow(
            url_id=cand.url.url_id,
            url=cand.url.url,
            decided_at=now,
            context="link",
            outcome=outcome.value,
            decision=json.dumps(doc, sort_keys=True),
            action=decision.action.value,
            rule_id=decision.rule_id,
            ruleset=decision.ruleset,
            source_observation_id=observation_id,
        )

    def _set(self, outcomes: dict[UrlId, Outcome], cand: Candidate, outcome: Outcome) -> None:
        outcomes[cand.url.url_id] = outcome
        if self._outcomes is not None:
            self._outcomes.labels(cand.origin.value, outcome.value).inc()

    def _count_decision(self, context: str, d: Decision) -> None:
        if self._decisions is not None:
            source = d.rule_source.split("@", 1)[0]
            self._decisions.labels(context, d.classification.value, d.action.value, source).inc()


def _ctx_key(c: Candidate) -> str:
    return c.context.key if c.context else ""


def _changed(state: UrlAdmissionState | None, decision: Decision) -> bool:
    return state is None or (state.last_action, state.last_rule_id, state.last_ruleset) != (
        decision.action.value,
        decision.rule_id,
        decision.ruleset,
    )


class ReviewCandidateSink(Protocol):
    """Durable review-lead store (``ScyllaReviewCandidateRepository``)."""

    def record(self, candidate: ReviewCandidate, *, observed_at: datetime) -> None: ...


class AttemptsByCorrelation(Protocol):
    """``ScyllaFetchAttemptRepository.for_correlation`` (V012): the attempts of one task."""

    def for_correlation(
        self, correlation_id: CorrelationId, *, limit: int = 50
    ) -> list[AttemptByCorrelation]: ...


class LinkAdmissionService:
    """``urls.discovered`` handler: redirect check, scope, then ``Admitter`` (design §10)."""

    def __init__(
        self,
        admitter: Admitter,
        scope: Scope,
        pages: PageObservationRepository,
        discovery: DiscoveryRepository,
        holder: RulesetHolder,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        metrics: Metrics | None = None,
        policy: NavigationPolicy | None = None,
        review_store: ReviewCandidateSink | None = None,
        attempts: AttemptsByCorrelation | None = None,
    ) -> None:
        self._attempts = attempts
        self._policy = policy
        self._review_store = review_store
        self.blocked_log: deque[dict[str, Any]] = deque(maxlen=1000)
        self.review_log: deque[dict[str, Any]] = deque(maxlen=1000)
        """Review leads (external nofollow mirror links): recorded, never queued or followed."""
        """Recent strict-mode link blocks (also logged); durable persistence is deferred."""
        self._admitter = admitter
        self._scope = scope
        self._pages = pages
        self._repo = discovery
        self._holder = holder
        self._clock = clock
        self._links = None
        if metrics is not None:
            self._links = metrics.counter(
                "discovery_link_events_total", "urls.discovered events by result", ["result"]
            )

    def handle(self, envelope: EventEnvelope[UrlsDiscovered]) -> None:
        payload = envelope.payload
        if self._redirect_blocked(payload):
            self._event("redirect_blocked")
            return
        source = payload.page
        if self._policy is not None:
            self._handle_strict(envelope)
            return
        if not self._scope.rooted(host_of(source.url) or ""):
            # A leaf page: its links stay facts (P5) but are not expanded (§22 Q2).
            self._event("leaf_page")
            return
        candidates = []
        for link in payload.links:
            rooted = self._scope.rooted(host_of(link.target.url) or "")
            origin = Origin.LINK if rooted else Origin.LEAF
            candidates.append(
                Candidate(link.target, origin, relation=link.relation, source_url=source.url)
            )
        self._admitter.admit(
            candidates,
            observation_id=payload.page_observation_id,
            crawl_job_id=envelope.crawl_job_id,
        )
        self._event("admitted")

    def _handle_strict(self, envelope: EventEnvelope[UrlsDiscovered]) -> None:
        """Strict navigation: only in-scope links and genuine candidate downloads are admitted.

        Links on a page outside the allowed domains (an external download page) never expand
        the frontier; external ads/trackers/shorteners/ordinary links are blocked, not queued.
        """
        policy = self._policy
        assert policy is not None  # noqa: S101
        payload = envelope.payload
        source = payload.page
        leads: list[dict[str, Any]] = []
        src_host = normalize_host(source.url)
        if src_host is None or not policy.is_internal(src_host):
            self._event("strict_external_source")
            return
        candidates: list[Candidate] = []
        for link in payload.links:
            target = link.target.url
            host = normalize_host(target)
            cls = classify_link(
                target,
                source_url=source.url,
                relation=link.relation,
                anchor_text=link.anchor_text,
                nofollow=link.nofollow,
                internal=policy.allowed_domains,
            )
            if host is not None and policy.is_internal(host):
                # in scope: ordinary task (a candidate-looking internal link in internal_strict
                # is simply followed; its external redirect is blocked at fetch time)
                if cls.is_candidate and policy.mode is StrictMode.EXTERNAL_STRICT:
                    candidates.append(self._candidate(policy, source.url, link, cls, src_host))
                else:
                    candidates.append(
                        Candidate(link.target, Origin.LINK, link.relation, source.url)
                    )
            elif cls.is_candidate and policy.mode is StrictMode.EXTERNAL_STRICT:
                candidates.append(self._candidate(policy, source.url, link, cls, src_host))
            elif cls.is_review_candidate:
                leads.append(self._record_review_lead(policy, source.url, link, cls, src_host))
                if policy.follow_review_leads and policy.mode is StrictMode.EXTERNAL_STRICT:
                    # opt-in: also followed, as a candidate under the same hop budget
                    candidates.append(self._candidate(policy, source.url, link, cls, src_host))
                    self._event("strict_review_followed")
            else:
                self._block_link(policy, source.url, target, host, cls.kind, src_host)
        if candidates:
            self._admitter.admit(
                candidates,
                observation_id=payload.page_observation_id,
                crawl_job_id=envelope.crawl_job_id,
            )
        # Persist leads after admission so a storage outage never delays frontier work; a
        # StorageUnavailableError propagates, the event is redelivered and everything is idempotent.
        self._persist_review_leads(envelope, leads)
        self._event("admitted" if candidates else "strict_nothing_admitted")

    def _persist_review_leads(
        self, envelope: EventEnvelope[UrlsDiscovered], leads: list[dict[str, Any]]
    ) -> None:
        if self._review_store is None:
            return
        payload = envelope.payload
        for lead in leads:
            destination = lead["destination_url"]
            domain = normalize_host(destination)
            try:
                if domain is None:
                    raise InvalidRecordError(f"review lead has no host: {destination!r}")
                attempt_id, attempt_number = self._producing_attempt(payload, envelope)
                self._review_store.record(
                    ReviewCandidate(
                        link_id=lead["link_id"],
                        origin_page_url=lead["source_url"],
                        candidate_url=destination,
                        origin_domain=lead["source_domain"],
                        candidate_domain=domain,
                        strict_mode=lead["mode"],
                        classification_confidence=lead["classification_confidence"],
                        classification_reasons=tuple(lead["reasons"]),
                        anchor_text=lead["anchor_text"],
                        page_observation_id=payload.page_observation_id.uuid,
                        page_version_id=payload.page_version_id.uuid,
                        correlation_id=(
                            str(envelope.correlation_id) if envelope.correlation_id else None
                        ),
                        causation_id=str(envelope.event_id),
                        attempt_id=attempt_id,
                        attempt_number=attempt_number,
                        crawl_job_id=(
                            envelope.crawl_job_id.uuid if envelope.crawl_job_id else None
                        ),
                    ),
                    observed_at=envelope.occurred_at,
                )
            except InvalidRecordError as exc:
                # A permanent defect of this lead: it can never succeed on retry, so drop and log
                # (like navigation). StorageUnavailableError is deliberately not caught here.
                _log.warning("review_lead_invalid", link_id=lead["link_id"], error=str(exc))
                self._event("strict_review_invalid")

    @staticmethod
    def _candidate(
        policy: NavigationPolicy, page: str, link: Any, cls: Any, src_host: str
    ) -> Candidate:
        link_id = link_id_for(page, link.target.url)
        prov = Provenance(
            link_id=link_id,
            origin_page_url=page,
            link_url=link.target.url,
            link_class=LinkClass.CANDIDATE_DOWNLOAD,
            origin_domain=policy.domain_of(src_host) or src_host,
            chain_id=link_id,
            link_kind=cls.kind.value,
            classification_confidence=round(cls.confidence, 3),
            strict_mode=policy.mode.value,
            max_external_hops=policy.max_external_hops,
        )
        return Candidate(
            link.target,
            Origin.LINK,
            link.relation,
            page,
            context=TaskContext(link_id, prov.to_json()),
        )

    def _record_review_lead(
        self, policy: NavigationPolicy, page: str, link: Any, cls: Any, src_host: str
    ) -> dict[str, Any]:
        """Keep an external-nofollow lead as evidence only: no task, no frontier entry."""
        entry = {
            "link_id": link_id_for(page, link.target.url),
            "source_url": page,
            "destination_url": link.target.url,
            "source_domain": src_host,
            "link_kind": cls.kind.value,
            "classification_confidence": round(cls.confidence, 3),
            "reasons": list(cls.reasons),
            "anchor_text": link.anchor_text,
            "mode": policy.mode.value,
        }
        self.review_log.append(entry)
        _log.info("strict_review_lead", **entry)
        self._event("strict_review_candidate")
        return entry

    def _block_link(
        self,
        policy: NavigationPolicy,
        page: str,
        target: str,
        host: str | None,
        kind: LinkKind,
        src_host: str,
    ) -> None:
        entry = {
            "source_url": page,
            "destination_url": target,
            "source_domain": src_host,
            "destination_domain": host,
            "reason": f"not_candidate_download:{kind.value}",
            "mode": policy.mode.value,
        }
        self.blocked_log.append(entry)
        _log.info("strict_link_blocked", **entry)
        self._event(f"strict_blocked_{kind.value}")

    def _producing_attempt(
        self, payload: UrlsDiscovered, envelope: EventEnvelope[UrlsDiscovered]
    ) -> tuple[uuid.UUID | None, int | None]:
        """The attempt that produced the page (its observation) and its number within the task.

        Best effort: a missing observation or an attempt row not yet visible leaves the field
        ``None``; a storage outage propagates so the event is redelivered.
        """
        observation = self._pages.get(payload.page_observation_id)
        if observation is None:
            return None, None
        attempt_id = observation.fetch_attempt_id
        number = None
        if self._attempts is not None and envelope.correlation_id is not None:
            for row in self._attempts.for_correlation(envelope.correlation_id):
                if row.fetch_attempt_id == attempt_id:
                    number = row.attempt_number
                    break
        return attempt_id.uuid, number

    def _redirect_blocked(self, payload: UrlsDiscovered) -> bool:
        observation = self._pages.get(payload.page_observation_id)
        if observation is None or not observation.redirects:
            return False
        engine = self._holder.engine
        inputs = redirect_inputs(
            observation.requested.url,
            [hop.location.url for hop in observation.redirects],
            observation.final.url,
        )
        decisions = [engine.decide(inp) for inp in inputs]
        blocked = any(d.action is Action.BLOCK for d in decisions)
        self._repo.record_redirect(
            RedirectDecisionRow(
                observation_id=payload.page_observation_id,
                action=Action.BLOCK.value if blocked else Action.ALLOW.value,
                decisions=json.dumps([d.to_doc() for d in decisions], sort_keys=True),
                ruleset=engine.ruleset_id,
                decided_at=self._clock(),
            )
        )
        return blocked

    def _event(self, result: str) -> None:
        if self._links is not None:
            self._links.labels(result).inc()
