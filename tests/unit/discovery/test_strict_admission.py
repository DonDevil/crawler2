"""Strict-navigation admission (Phase 3A/3B): what may enter the frontier, and with what context."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from antipiracy_contracts.digests import ContentDigest
from antipiracy_contracts.events import EventEnvelope, new_event
from antipiracy_contracts.events.web import UrlsDiscovered
from antipiracy_contracts.ids import ObservationId, PageVersionId
from antipiracy_contracts.models.web import DiscoveredLink, LinkRelation, UrlRef

from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.policy import LinkClass, NavigationPolicy, Provenance, link_id_for
from crawler2.discovery.admission import LinkAdmissionService
from crawler2.frontier.model import Admission, AdmitOutcome, AdmitResult
from tests.unit.discovery.test_admission import PRODUCER, T0, Pages, World

PAGE = "https://isaidub.com/movie/abc"
EXT_URL = "https://download-random.example/file"


class ContextFrontier:
    """Dedups on (url, context key) like the real frontier."""

    def __init__(self) -> None:
        self.admitted: list[Admission] = []
        self._keys: set[tuple[str, str]] = set()

    def admit_many(self, admissions: Iterable[Admission]) -> list[AdmitResult]:
        out = []
        for a in admissions:
            key = (str(a.url.url_id), a.context.key if a.context else "")
            if key in self._keys:
                out.append(AdmitResult(AdmitOutcome.DUPLICATE, "ready"))
                continue
            self._keys.add(key)
            self.admitted.append(a)
            out.append(AdmitResult(AdmitOutcome.READY))
        return out


def event(page: str, links: list[tuple[str, str | None]]) -> EventEnvelope[UrlsDiscovered]:
    p = UrlRef.of(page)
    payload = UrlsDiscovered(
        page_observation_id=ObservationId.new(),
        page=p,
        page_version_id=PageVersionId.of(p.url_id, ContentDigest.of_bytes(b"x")),
        links=tuple(
            DiscoveredLink(target=UrlRef.of(u), relation=LinkRelation.ANCHOR, anchor_text=t)
            for u, t in links
        ),
    )
    return new_event(payload, producer=PRODUCER, occurred_at=T0)


def service(
    mode: StrictMode, hops: int = 3, follow: bool = False
) -> tuple[LinkAdmissionService, ContextFrontier]:
    w = World(rules=[])
    fr = ContextFrontier()
    w.admitter._frontier = fr
    pol = NavigationPolicy.build(mode, ["isaidub.com"], hops, follow)
    return LinkAdmissionService(
        w.admitter,
        w.scope,
        Pages(),  # type: ignore[arg-type]
        w.repo,
        w.holder,
        clock=lambda: w.now,
        policy=pol,
    ), fr


LINKS = [
    ("https://isaidub.com/category/tamil", "Tamil"),
    ("https://isaidub.com/dl/abc", "Download"),
    (EXT_URL, "Download"),
    ("https://ads-one.example/r/1", "Download now"),
    ("https://tracker-one.example/p", None),
    ("https://shortlink-one.example/s", "Download"),
    ("https://other.example/page", "Interesting"),
]


def urls(fr: ContextFrontier) -> set[str]:
    return {a.url.url for a in fr.admitted}


def test_internal_strict_admits_only_in_scope_links_and_logs_the_rest() -> None:  # Scenario A
    svc, fr = service(StrictMode.INTERNAL_STRICT)
    svc.handle(event(PAGE, LINKS))
    assert urls(fr) == {"https://isaidub.com/category/tamil", "https://isaidub.com/dl/abc"}
    assert all(a.context is None for a in fr.admitted)  # ordinary tasks; external redirect is
    # blocked at fetch time
    blocked = {b["destination_url"]: b for b in svc.blocked_log}
    assert EXT_URL in blocked
    assert blocked[EXT_URL]["source_domain"] == "isaidub.com"
    assert blocked[EXT_URL]["mode"] == "internal_strict"
    assert blocked[EXT_URL]["reason"].startswith("not_candidate_download:")


def test_external_strict_admits_candidates_with_stable_provenance() -> None:  # Scenario B
    svc, fr = service(StrictMode.EXTERNAL_STRICT, hops=2)
    svc.handle(event(PAGE, LINKS))
    by_url: dict[Any, Any] = {a.url.url: a for a in fr.admitted}
    assert set(by_url) == {
        "https://isaidub.com/category/tamil",
        "https://isaidub.com/dl/abc",
        EXT_URL,
    }
    assert by_url["https://isaidub.com/category/tamil"].context is None
    for u in ("https://isaidub.com/dl/abc", EXT_URL):
        ctx = by_url[u].context
        assert ctx is not None
        prov = Provenance.from_json(ctx.payload)
        assert ctx.key == prov.link_id == link_id_for(PAGE, u)
        assert (prov.origin_page_url, prov.link_url, prov.origin_domain) == (PAGE, u, "isaidub.com")
        assert prov.link_class is LinkClass.CANDIDATE_DOWNLOAD
        assert (prov.link_kind, prov.strict_mode, prov.max_external_hops) == (
            "candidate_download",
            "external_strict",
            2,
        )
        assert prov.external_hops_consumed == 0
        assert (prov.classification_confidence or 0) >= 0.5


def test_advertisements_trackers_shorteners_never_enter_the_frontier() -> None:  # Scenario C
    for mode in StrictMode:
        svc, fr = service(mode)
        svc.handle(event(PAGE, LINKS))
        admitted = urls(fr)
        for bad in (
            "ads-one.example",
            "tracker-one.example",
            "shortlink-one.example",
            "other.example",
        ):
            assert not any(bad in u for u in admitted)


def test_link_id_is_stable_across_re_extraction() -> None:
    svc, fr = service(StrictMode.EXTERNAL_STRICT)
    svc.handle(event(PAGE, [(EXT_URL, "Download")]))
    first = fr.admitted[0].context
    svc2, fr2 = service(StrictMode.EXTERNAL_STRICT)
    svc2.handle(event(PAGE, [(EXT_URL, "Download")]))
    assert first is not None
    assert fr2.admitted[0].context is not None
    assert first.key == fr2.admitted[0].context.key
    svc.handle(event(PAGE, [(EXT_URL, "Download")]))  # same link again: deduplicated
    assert len(fr.admitted) == 1


def test_two_links_to_one_destination_stay_two_tasks() -> None:  # Scenario D
    svc, fr = service(StrictMode.EXTERNAL_STRICT)
    svc.handle(event(PAGE, [(EXT_URL, "Download")]))
    svc.handle(event("https://isaidub.com/movie/xyz", [(EXT_URL, "Download")]))
    assert len(fr.admitted) == 2
    keys = {a.context.key for a in fr.admitted if a.context}
    assert len(keys) == 2
    assert {str(a.url.url_id) for a in fr.admitted} == {str(UrlRef.of(EXT_URL).url_id)}


def test_links_on_an_external_destination_page_never_expand_the_frontier() -> None:
    for mode in StrictMode:
        svc, fr = service(mode)
        svc.handle(event("https://download-random.example/page", LINKS))
        assert fr.admitted == []


def test_without_a_policy_admission_is_unchanged() -> None:
    w = World(rules=[])
    svc = LinkAdmissionService(
        w.admitter,
        w.scope,
        Pages(),  # type: ignore[arg-type]
        w.repo,
        w.holder,
        clock=lambda: w.now,
    )
    svc.handle(event("https://site.test/list", [("https://other.test/c", "Download")]))
    assert {a.url.url for a in w.frontier.admitted} == {"https://other.test/c"}


def nofollow_event(
    page: str, links: Sequence[tuple[str, str | None]]
) -> EventEnvelope[UrlsDiscovered]:
    p = UrlRef.of(page)
    payload = UrlsDiscovered(
        page_observation_id=ObservationId.new(),
        page=p,
        page_version_id=PageVersionId.of(p.url_id, ContentDigest.of_bytes(b"x")),
        links=tuple(
            DiscoveredLink(
                target=UrlRef.of(u), relation=LinkRelation.ANCHOR, anchor_text=t, nofollow=True
            )
            for u, t in links
        ),
    )
    return new_event(payload, producer=PRODUCER, occurred_at=T0)


NOFOLLOW_LINKS = [
    ("https://mirror-one.test/get/1", "Download Mirror 1"),
    ("https://mirror-two.test/page", "Related"),
    ("https://ads-one.test/r/1", "Download now"),
    ("https://tracker-one.test/p", "Download"),
    ("https://shortlink-one.test/s", "Download"),
]


def test_review_leads_are_recorded_but_never_enter_the_frontier() -> None:
    for mode in (StrictMode.INTERNAL_STRICT, StrictMode.EXTERNAL_STRICT):
        svc, fr = service(mode)
        svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS))
        assert fr.admitted == []  # nothing is followed
        assert [e["destination_url"] for e in svc.review_log] == [NOFOLLOW_LINKS[0][0]]
        lead = svc.review_log[0]
        assert lead["link_id"] == link_id_for(PAGE, NOFOLLOW_LINKS[0][0])
        assert lead["source_url"] == PAGE
        assert lead["link_kind"] == "review_candidate"
        assert lead["classification_confidence"] < 0.5
        assert lead["reasons"][0] == "external_nofollow"
        blocked = {b["destination_url"]: b["reason"] for b in svc.blocked_log}
        assert blocked["https://ads-one.test/r/1"] == "not_candidate_download:advertisement"
        assert blocked["https://tracker-one.test/p"] == "not_candidate_download:tracker"
        assert blocked["https://shortlink-one.test/s"] == "not_candidate_download:shortener"
        assert "https://mirror-one.test/get/1" not in blocked


def test_following_review_leads_is_opt_in_external_strict_only_and_keeps_the_hop_budget() -> None:
    svc, fr = service(StrictMode.EXTERNAL_STRICT, hops=2, follow=True)
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS))
    assert urls(fr) == {NOFOLLOW_LINKS[0][0]}  # only the mirror is followed
    # ... and it is still recorded as a lead
    assert [e["destination_url"] for e in svc.review_log] == [NOFOLLOW_LINKS[0][0]]
    ctx = fr.admitted[0].context
    assert ctx is not None
    compact = ctx.payload.replace(" ", "")
    assert '"link_kind":"review_candidate"' in compact
    assert '"max_external_hops":2' in compact
    blocked = {b["destination_url"] for b in svc.blocked_log}
    assert {NOFOLLOW_LINKS[2][0], NOFOLLOW_LINKS[3][0], NOFOLLOW_LINKS[4][0]} <= blocked
    svc, fr = service(StrictMode.INTERNAL_STRICT, follow=True)  # never follows external links
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS))
    assert fr.admitted == []


def test_review_lead_identity_is_stable_across_retries() -> None:
    svc, _ = service(StrictMode.EXTERNAL_STRICT)
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS[:1]))
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS[:1]))
    ids = {e["link_id"] for e in svc.review_log}
    assert len(svc.review_log) == 2
    assert len(ids) == 1


def test_provenance_round_trips_review_kind_without_becoming_a_candidate_class() -> None:
    prov = Provenance(
        link_id=link_id_for(PAGE, "https://mirror-one.test/get/1"),
        origin_page_url=PAGE,
        link_url="https://mirror-one.test/get/1",
        link_kind="review_candidate",
        classification_confidence=0.4,
    )
    back = Provenance.from_json(prov.to_json())
    assert back == prov
    assert back.link_class is LinkClass.ORDINARY  # policy never treats a lead as a candidate


class _Sink:
    """Review store double: records calls; can fail permanently or as an outage."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[tuple[object, object]] = []
        self.fail = fail

    def record(self, candidate: object, *, observed_at: object) -> None:
        if self.fail is not None:
            raise self.fail
        self.calls.append((candidate, observed_at))


def _with_sink(
    sink: _Sink, mode: StrictMode = StrictMode.EXTERNAL_STRICT
) -> tuple[LinkAdmissionService, ContextFrontier]:
    svc, fr = service(mode)
    svc._review_store = sink
    return svc, fr


def test_review_lead_is_persisted_with_event_identity_and_time() -> None:
    sink = _Sink()
    svc, fr = _with_sink(sink)
    env = nofollow_event(PAGE, NOFOLLOW_LINKS[:1])
    svc.handle(env)
    assert fr.admitted == []
    ((cand, observed_at),) = sink.calls
    lead = svc.review_log[0]
    assert observed_at == env.occurred_at  # event time, never wall clock
    assert cand.link_id == lead["link_id"]  # type: ignore[attr-defined]
    assert cand.candidate_url == NOFOLLOW_LINKS[0][0]  # type: ignore[attr-defined]
    assert cand.candidate_domain == "mirror-one.test"  # type: ignore[attr-defined]
    assert cand.origin_domain == "isaidub.com"  # type: ignore[attr-defined]
    assert cand.strict_mode == "external_strict"  # type: ignore[attr-defined]
    assert cand.classification_confidence == lead["classification_confidence"]  # type: ignore[attr-defined]
    assert cand.classification_reasons == tuple(lead["reasons"])  # type: ignore[attr-defined]
    assert cand.causation_id == str(env.event_id)  # type: ignore[attr-defined]
    assert cand.page_observation_id == env.payload.page_observation_id.uuid  # type: ignore[attr-defined]
    assert cand.page_version_id == env.payload.page_version_id.uuid  # type: ignore[attr-defined]


def test_review_lead_carries_the_events_crawl_job_and_none_without_one() -> None:
    from antipiracy_contracts.ids import CrawlJobId

    job = CrawlJobId.new()
    for event_job, expected in ((job, job.uuid), (None, None)):
        sink = _Sink()
        svc, _ = _with_sink(sink)
        env = nofollow_event(PAGE, NOFOLLOW_LINKS[:1]).model_copy(
            update={"crawl_job_id": event_job}
        )
        svc.handle(env)
        ((cand, _),) = sink.calls
        assert cand.crawl_job_id == expected  # type: ignore[attr-defined]


def test_invalid_review_lead_is_dropped_not_retried() -> None:
    from crawler2.storage.errors import InvalidRecordError

    sink = _Sink(fail=InvalidRecordError("bad"))
    svc, fr = _with_sink(sink)
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS[:1]))  # must not raise
    assert fr.admitted == []
    assert len(svc.review_log) == 1


def test_storage_outage_propagates_after_admission_and_replay_is_safe() -> None:
    import pytest

    from crawler2.storage.errors import StorageUnavailableError

    sink = _Sink(fail=StorageUnavailableError("down"))
    svc, fr = _with_sink(sink)
    env = nofollow_event(PAGE, [*NOFOLLOW_LINKS[:1], ("https://isaidub.com/dl/abc", "Download")])
    with pytest.raises(StorageUnavailableError):
        svc.handle(env)
    admitted_once = len(fr.admitted)
    assert admitted_once >= 1  # frontier work was not held back by the outage
    sink.fail = None
    svc.handle(env)  # redelivery after recovery
    assert len(sink.calls) == 1  # the lead is stored, not discarded
    assert len(fr.admitted) == admitted_once  # re-admission is deduplicated


def test_review_candidate_carries_the_producing_attempt_and_its_number() -> None:
    from types import SimpleNamespace

    from antipiracy_contracts.ids import CorrelationId, FetchAttemptId

    from crawler2.storage.repositories import AttemptByCorrelation

    sink = _Sink()
    svc, _ = _with_sink(sink)
    base = nofollow_event(PAGE, NOFOLLOW_LINKS[:1])
    corr = CorrelationId.new()
    env = new_event(base.payload, producer=PRODUCER, occurred_at=T0, correlation_id=corr)
    first, second = FetchAttemptId.new(), FetchAttemptId.new()
    pages = Pages()
    pages.observations[env.payload.page_observation_id] = SimpleNamespace(  # type: ignore[assignment]
        fetch_attempt_id=second, redirects=()
    )
    svc._pages = pages  # type: ignore[assignment]

    class Attempts:
        def for_correlation(
            self, c: CorrelationId, *, limit: int = 50
        ) -> list[AttemptByCorrelation]:
            assert c == corr
            return [
                SimpleNamespace(fetch_attempt_id=second, attempt_number=2),  # type: ignore[list-item]
                SimpleNamespace(fetch_attempt_id=first, attempt_number=1),  # type: ignore[list-item]
            ]

    svc._attempts = Attempts()
    svc.handle(env)
    ((cand, _),) = sink.calls
    assert cand.attempt_id == second.uuid  # type: ignore[attr-defined]
    assert cand.attempt_number == 2  # type: ignore[attr-defined]
    assert cand.correlation_id == str(corr)  # type: ignore[attr-defined]  # V011 text form kept


def test_review_candidate_attempt_fields_stay_none_without_an_observation() -> None:
    sink = _Sink()
    svc, _ = _with_sink(sink)
    svc.handle(nofollow_event(PAGE, NOFOLLOW_LINKS[:1]))
    ((cand, _),) = sink.calls
    assert (cand.attempt_id, cand.attempt_number) == (None, None)  # type: ignore[attr-defined]
