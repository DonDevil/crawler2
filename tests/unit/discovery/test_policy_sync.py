"""A changed crawl policy re-admits what the old one refused; an unchanged one does nothing."""

from __future__ import annotations

import contextlib
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictMode
from crawler2.discovery import cli
from crawler2.discovery.policy_sync import policy_fingerprint, sync
from tests.unit.discovery.test_admission import T0, World
from tests.unit.discovery.test_requeue import FAIL, Attempts, urls


def settings(
    domains: str, *, hops: int = 3, mode: StrictMode | None = StrictMode.EXTERNAL_STRICT
) -> Settings:
    base = Settings()
    strict = base.workers.fetch.strict.model_copy(
        update={
            "mode": mode,
            "allowed_domains": domains.split(",") if domains else [],
            "max_external_redirect_hops": hops,
        }
    )
    fetch = base.workers.fetch.model_copy(update={"strict": strict})
    return base.model_copy(update={"workers": base.workers.model_copy(update={"fetch": fetch})})


class Marker:
    def __init__(self, value: str | None = None) -> None:
        self.value = value
        self.writes: list[str] = []

    def get(self) -> str | None:
        return self.value

    def set(self, fingerprint: str) -> None:
        self.value = fingerprint
        self.writes.append(fingerprint)


def attempts() -> Attempts:
    a = Attempts()
    a.add("https://site.test/blocked", FAIL, "policy_blocked", T0)
    a.add("https://site.test/budget", FAIL, "redirect_budget_exhausted", T0)
    return a


def host_urls(_host: str) -> Any:
    return urls("blocked", "budget", "unknown")


def test_the_fingerprint_follows_exactly_the_options_that_decide_refusals() -> None:
    base = policy_fingerprint(settings("a.test,b.test"))
    assert base == policy_fingerprint(settings("B.test, a.test".replace(" ", "")))  # order, case
    assert base != policy_fingerprint(settings("a.test,b.test,c.test"))
    assert base != policy_fingerprint(settings("a.test,b.test", hops=4))
    assert base != policy_fingerprint(settings("a.test,b.test", mode=StrictMode.INTERNAL_STRICT))


def test_the_first_start_only_records_a_baseline() -> None:
    w, m = World(), Marker()
    report = sync(settings("site.test"), m, host_urls, attempts(), w.admitter, crawl_job_id=None)
    assert report.state == "baseline"
    assert m.value == policy_fingerprint(settings("site.test"))
    assert w.frontier.admitted == []


def test_an_unchanged_policy_re_admits_nothing() -> None:
    w = World()
    m = Marker(policy_fingerprint(settings("site.test")))
    report = sync(settings("site.test"), m, host_urls, attempts(), w.admitter, crawl_job_id=None)
    assert report.state == "unchanged"
    assert w.frontier.admitted == []
    assert m.writes == []


def test_a_changed_policy_re_admits_the_refused_pages_past_the_revisit_gate() -> None:
    w = World()
    old = Marker(policy_fingerprint(settings("old.test")))
    w.now += timedelta(hours=1)
    report = sync(settings("site.test"), old, host_urls, attempts(), w.admitter, crawl_job_id=None)
    assert report.state == "requeued"
    assert report.requeue is not None
    assert report.requeue.blocked == 2
    assert dict(report.requeue.outcomes) == {"admitted": 2}
    assert old.value == policy_fingerprint(settings("site.test"))  # recorded after the re-admit


def test_a_dry_run_counts_and_changes_nothing() -> None:
    w = World()
    old = Marker(policy_fingerprint(settings("old.test")))
    report = sync(
        settings("site.test"),
        old,
        host_urls,
        attempts(),
        w.admitter,
        crawl_job_id=None,
        apply=False,
    )
    assert report.requeue is not None
    assert report.requeue.blocked == 2
    assert w.frontier.admitted == []
    assert old.writes == []


def test_a_failed_re_admit_leaves_the_marker_so_the_next_start_retries() -> None:
    w = World()
    old = Marker(policy_fingerprint(settings("old.test")))

    def broken(candidates: Any, **kw: Any) -> Any:
        raise RuntimeError("frontier down")

    w.admitter.admit = broken  # type: ignore[method-assign]
    with contextlib.suppress(RuntimeError):
        sync(settings("site.test"), old, host_urls, attempts(), w.admitter, crawl_job_id=None)
    assert old.writes == []


def test_policy_sync_registers_a_supported_crawl_job_kind(monkeypatch) -> None:
    class Jobs:
        kind: str | None = None

        def register(self, _job: Any, **kwargs: Any) -> None:
            self.kind = kwargs["kind"]

        def finish(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    jobs = Jobs()
    ctx = SimpleNamespace(
        storage=SimpleNamespace(crawl_jobs=jobs, fetch_attempts=object()),
        redis=object(),
        admitter=object(),
    )
    monkeypatch.setattr(cli, "RedisMarker", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        cli,
        "policy_sync",
        lambda *_args, **_kwargs: SimpleNamespace(
            state="unchanged", fingerprint="x", previous=None, requeue=None
        ),
    )

    cli._policy_sync(ctx, settings("site.test"))

    assert jobs.kind == "seeds"


def test_manual_requeue_apply_registers_a_supported_crawl_job_kind(monkeypatch) -> None:
    class Jobs:
        kind: str | None = None

        def register(self, _job: Any, **kwargs: Any) -> None:
            self.kind = kwargs["kind"]

        def finish(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    jobs = Jobs()
    world = World()
    known_urls = [
        SimpleNamespace(url=url, url_id=url_id) for url, url_id in urls("blocked", "budget")
    ]
    storage = SimpleNamespace(
        crawl_jobs=jobs,
        fetch_attempts=attempts(),
        urls=SimpleNamespace(urls_of_domain=lambda _domain: known_urls),
    )
    ctx = SimpleNamespace(storage=storage, admitter=world.admitter)
    monkeypatch.setattr(cli, "build", lambda _settings: ctx)
    args = SimpleNamespace(domain=["site.test"], job=[], since=None, limit=None, apply=True)

    assert cli.cmd_requeue(args, settings("site.test")) == 0
    assert jobs.kind == "seeds"
