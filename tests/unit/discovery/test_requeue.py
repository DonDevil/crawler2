"""Re-queue of policy-refused URLs: find what a policy change can undo, pass the revisit gate."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from antipiracy_contracts.ids import CrawlJobId, FetchAttemptId, UrlId
from antipiracy_contracts.models.web import FetchOutcome, UrlRef

from crawler2.discovery.admission import Candidate, Origin
from crawler2.discovery.requeue import RequeueReport, detail_code, find_blocked, requeue
from tests.unit.discovery.test_admission import T0, World

T1 = T0 + timedelta(hours=1)
FAIL = FetchOutcome.CONNECTION_FAILURE


@dataclass
class Summary:
    fetch_attempt_id: FetchAttemptId
    outcome: FetchOutcome
    finished_at: datetime


@dataclass
class Full:
    detail: str | None


class Attempts:
    """Newest-first attempts per URL, like ``fetch_attempts_by_url``."""

    def __init__(self) -> None:
        self.by_url: dict[UrlId, list[Summary]] = {}
        self.full: dict[FetchAttemptId, Full] = {}

    def add(self, url: str, outcome: FetchOutcome, detail: str | None, at: datetime) -> None:
        summary = Summary(FetchAttemptId.new(), outcome, at)
        rows = self.by_url.setdefault(UrlRef.of(url).url_id, [])
        rows.append(summary)
        rows.sort(key=lambda s: s.finished_at, reverse=True)
        self.full[summary.fetch_attempt_id] = Full(detail)

    def recent_for_url(self, url_id: UrlId, *, limit: int = 20) -> list[Summary]:
        return self.by_url.get(url_id, [])[:limit]

    def get(self, fetch_attempt_id: FetchAttemptId) -> Any:
        return self.full.get(fetch_attempt_id)


def urls(*paths: str) -> list[tuple[str, UrlId]]:
    full = [f"https://site.test/{p}" for p in paths]
    return [(u, UrlRef.of(u).url_id) for u in full]


def build() -> tuple[Attempts, list[tuple[str, UrlId]]]:
    a = Attempts()
    a.add("https://site.test/blocked", FAIL, "policy_blocked", T0)
    a.add("https://site.test/budget", FAIL, "redirect_budget_exhausted", T0)
    a.add("https://site.test/fine", FetchOutcome.RESPONSE, "ok", T0)
    a.add("https://site.test/neterr", FAIL, "network_error", T0)
    a.add("https://site.test/fixed", FAIL, "policy_blocked", T0)
    a.add("https://site.test/fixed", FetchOutcome.RESPONSE, "ok", T1)  # blocked, fetched fine later
    a.add("https://site.test/old", FAIL, "policy_blocked", T0 - timedelta(days=3))
    names = ("blocked", "budget", "fine", "neterr", "fixed", "old", "never-fetched")
    return a, urls(*names)


def test_only_urls_whose_newest_attempt_was_a_policy_refusal_are_found() -> None:
    a, cand = build()
    rep = RequeueReport()
    got = list(find_blocked(cand, a, report=rep))
    assert sorted(b.url for b in got) == [
        "https://site.test/blocked",
        "https://site.test/budget",
        "https://site.test/old",
    ]
    assert (rep.scanned, rep.blocked) == (7, 3)
    assert dict(rep.by_detail) == {"policy_blocked": 2, "redirect_budget_exhausted": 1}


def test_the_recorders_detail_format_is_understood() -> None:
    # what the fetch recorder really stores (seen on production data): outcome=<code>;error=<kind>
    assert detail_code("outcome=policy_blocked;error=NavigationPolicy") == "policy_blocked"
    assert detail_code("error=X;outcome=redirect_budget_exhausted") == "redirect_budget_exhausted"
    assert detail_code("policy_blocked") == "policy_blocked"
    assert detail_code("outcome=timeout;error=ReadTimeout") == "timeout"
    assert detail_code(None) is None
    a = Attempts()
    a.add("https://site.test/p", FAIL, "outcome=policy_blocked;error=NavigationPolicy", T0)
    a.add("https://site.test/t", FAIL, "outcome=timeout;error=ReadTimeout", T0)
    got = list(find_blocked(urls("p", "t"), a))
    assert [b.url for b in got] == ["https://site.test/p"]
    assert got[0].detail == "policy_blocked"


def test_since_and_limit_narrow_the_search() -> None:
    a, cand = build()
    recent = find_blocked(cand, a, since=T0 - timedelta(hours=1))
    assert sorted(b.url for b in recent) == [
        "https://site.test/blocked",
        "https://site.test/budget",
    ]
    rep = RequeueReport()
    assert len(list(find_blocked(cand, a, limit=1, report=rep))) == 1
    assert rep.blocked == 1


def test_a_refused_url_stays_stuck_behind_the_revisit_gate_until_requeued() -> None:
    w = World()
    link = Candidate(
        UrlRef.of("https://site.test/blocked"), Origin.LINK, source_url="https://site.test/"
    )
    assert w.admitter.admit([link])[link.url.url_id].value == "admitted"
    w.frontier.active.clear()  # the task finished: a policy refusal completes it
    w.now += timedelta(hours=2)
    # the problem: still inside discovery.revisit_after_s, so a normal admission skips it
    assert w.admitter.admit([link])[link.url.url_id].value == "recent"

    a, cand = build()
    job = CrawlJobId.new()
    rep = requeue(find_blocked(cand, a), w.admitter, crawl_job_id=job)
    assert rep.applied
    assert rep.crawl_job_id == str(job)
    assert dict(rep.outcomes) == {"admitted": 3}
    queued = w.frontier.admitted[1:]
    assert "https://site.test/blocked" in [x.url.url for x in queued]
    assert all(x.crawl_job_id == job for x in queued)


def test_requeue_merges_a_url_that_is_already_queued_and_works_in_batches() -> None:
    w = World()
    a, cand = build()
    first = requeue(find_blocked(cand, a), w.admitter, crawl_job_id=None, batch=2)
    again = requeue(find_blocked(cand, a), w.admitter, crawl_job_id=None, batch=2)
    assert dict(first.outcomes) == {"admitted": 3}
    assert dict(again.outcomes) == {"merged": 3}
    assert len(w.frontier.admitted) == 3
