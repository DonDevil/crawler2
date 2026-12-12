"""``crawler2-discover``: P6 discovery — admission consumer, seed loader, search runs.

``admit`` consumes ``urls.discovered`` in the ``discovery.consumer_group``
group; any number of processes on any hosts may share it (redelivery is
harmless: the frontier deduplicates active tasks and the rows are
idempotent). ``seeds`` and ``search`` admit through the same path.
``--every`` repeats a seed or search run on a static interval (§22 Q3).
No intelligence service is needed (B.5 #1): P7 source advice is used only
with ``intelligence.advice_enabled`` and falls back to the P6 behaviour.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from antipiracy_contracts.events import ContractError
from antipiracy_contracts.events.web import UrlsDiscovered
from antipiracy_contracts.ids import CrawlJobId
from antipiracy_contracts.models.web import UrlRef
from pydantic import ValidationError

from crawler2.core.worker_registry import start_process_beat
from crawler2.core.configuration import Settings, WorkerRole
from crawler2.core.identity import WorkerIdentity
from crawler2.core.observability import Metrics, configure_logging, get_logger
from crawler2.crawlers.policy import NavigationPolicy
from crawler2.discovery.admission import Admitter, LinkAdmissionService, Scope
from crawler2.discovery.policy_sync import RedisMarker
from crawler2.discovery.policy_sync import sync as policy_sync
from crawler2.discovery.requeue import RequeueReport, find_blocked, requeue
from crawler2.discovery.search.runner import SearchRunner, http_fetch, read_queries
from crawler2.discovery.seeds import load_seeds
from crawler2.filtering.store import RulesetHolder
from crawler2.frontier.errors import FrontierUnavailableError
from crawler2.storage.errors import StorageError
from crawler2.storage.events.consumer import (
    IdempotentConsumer,
    RedisStreamReader,
    StreamEntry,
    connect_stream_client,
)
from crawler2.storage.events.publisher import stream_name

_log = get_logger("discovery.cli")


@dataclass
class Context:
    settings: Settings
    identity: str
    storage: Any
    redis: Any
    holder: RulesetHolder
    admitter: Admitter
    scope: Scope
    metrics: Metrics


def build(settings: Settings) -> Context:
    from crawler2.frontier.redis.frontier import RedisFrontier, connect_redis
    from crawler2.storage.scylla import ScyllaStorage

    identity = str(WorkerIdentity.create(settings.host_id, WorkerRole.DISCOVERY))
    storage = ScyllaStorage.open(settings.scylla, instance=identity)
    metrics = Metrics(settings)
    redis = connect_redis(settings.redis)
    frontier = RedisFrontier(redis, settings.frontier, namespace=settings.redis.namespace)
    holder = RulesetHolder(
        storage.filter_rules,
        name=settings.filter.ruleset_name,
        interval_s=settings.filter.reload_interval_s,
        metrics=metrics,
    )
    holder.refresh()
    admitter = Admitter(
        frontier=frontier,
        discovery=storage.discovery,
        holder=holder,
        settings=settings.discovery,
        decision_ttl_s=settings.filter.decision_ttl_s,
        metrics=metrics,
        advisor=_source_advisor(settings, storage, metrics),
        prioritizer=_feedback_prioritizer(settings, storage, metrics),
        job_urls=storage.crawl_job_urls,
    )
    scope = Scope(storage.discovery, refresh_s=settings.discovery.scope_refresh_s)
    return Context(settings, identity, storage, redis, holder, admitter, scope, metrics)


def _source_advisor(settings: Settings, storage: Any, metrics: Metrics) -> Any:
    """P7 source advice (P7 design §9.4), only when enabled. The snapshot loads in the
    background: admission never waits for P7 and falls back while it is missing."""
    intel = settings.intelligence
    if not intel.advice_enabled:
        return None
    from datetime import UTC, datetime, timedelta

    from crawler2.intelligence.advice import SnapshotAdvisor, load_snapshot
    from crawler2.intelligence.sources import DEFAULT_POLICY
    from crawler2.intelligence.store import ScyllaSourceProfileStore

    store = ScyllaSourceProfileStore(storage.session)
    advisor = SnapshotAdvisor(
        lambda: load_snapshot(
            store, intel.projection, now=datetime.now(UTC), policy=DEFAULT_POLICY
        ),
        max_lag=timedelta(seconds=intel.max_lag_s),
        max_snapshot_age=timedelta(seconds=intel.max_snapshot_age_s),
        refresh_s=intel.snapshot_refresh_s,
        metrics=metrics,
    )
    advisor.start()
    return advisor


def _feedback_prioritizer(settings: Settings, storage: Any, metrics: Metrics) -> Any:
    """P11 match feedback (P11 design §6), only when enabled; loads in the background
    like P7 advice, and admission uses static priorities while it is missing."""
    if not settings.feedback.enabled:
        return None
    from crawler2.intelligence.feedback_service import build_prioritizer

    prioritizer = build_prioritizer(settings, storage, metrics)
    prioritizer.start()
    return prioritizer


class AdmissionLoop:
    """The ``urls.discovered`` consumer loop (the P5 extraction loop's pattern)."""

    def __init__(
        self,
        reader: RedisStreamReader,
        consumer: IdempotentConsumer[UrlsDiscovered],
        settings: Settings,
        holder: RulesetHolder,
    ) -> None:
        self._reader = reader
        self._consumer = consumer
        self._s = settings.discovery
        self._holder = holder
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True

    def run_once(self) -> int:
        self._holder.maybe_refresh()
        entries = self._reader.claim_stale(
            min_idle_ms=self._s.claim_idle_ms, count=self._s.batch_size
        )
        if not entries:
            entries = self._reader.read(count=self._s.batch_size, block_ms=self._s.block_ms)
        done: list[StreamEntry] = []
        for entry in entries:
            try:
                self._consumer.handle(entry.envelope)
            except (ContractError, ValidationError):
                _log.exception("invalid_event_skipped", entry_id=entry.entry_id)
            except (StorageError, FrontierUnavailableError):
                # Left pending: redelivered by claim_stale once idle (maybe to another host).
                _log.exception("dependency_unavailable", entry_id=entry.entry_id)
                break
            done.append(entry)
        self._reader.ack(done)
        return len(done)

    def run(self, *, max_idle_polls: int | None = None) -> None:
        idle = 0
        while not self._stopping:
            try:
                handled = self.run_once()
            except (StorageError, FrontierUnavailableError):
                _log.exception("poll_failed")
                time.sleep(1.0)
                continue
            idle = 0 if handled else idle + 1
            if max_idle_polls is not None and idle >= max_idle_polls:
                return


def build_admission_loop(ctx: Context) -> AdmissionLoop:
    s = ctx.settings
    service = LinkAdmissionService(
        ctx.admitter,
        ctx.scope,
        ctx.storage.pages,
        ctx.storage.discovery,
        ctx.holder,
        metrics=ctx.metrics,
        policy=NavigationPolicy.from_settings(s.workers.fetch.strict),
        review_store=ctx.storage.review_candidates,
        attempts=ctx.storage.fetch_attempts,
    )
    reader = RedisStreamReader(
        connect_stream_client(s.redis),
        stream_name(s.events, UrlsDiscovered.EVENT_TYPE, UrlsDiscovered.SCHEMA_MAJOR),
        s.discovery.consumer_group,
        ctx.identity,
    )
    reader.ensure_group()
    consumer = IdempotentConsumer(
        s.discovery.consumer_group,
        UrlsDiscovered,
        service.handle,
        ctx.storage.processed_events,
        metrics=ctx.metrics,
    )
    _log.info("discovery_admission_start", worker=ctx.identity, stream=reader.stream)
    return AdmissionLoop(reader, consumer, s, ctx.holder)


def _repeat(every: float | None, action: Any) -> int:
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    while True:
        action()
        if every is None:
            return 0
        deadline = time.monotonic() + every
        while not stopping and time.monotonic() < deadline:
            time.sleep(min(1.0, deadline - time.monotonic()))
        if stopping:
            return 0


def cmd_admit(args: Any, settings: Settings) -> int:
    ctx = build(settings)
    ctx.metrics.serve("admit")
    start_process_beat(settings, ctx.metrics, "admit")
    loop = build_admission_loop(ctx)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: loop.stop())
    loop.run(max_idle_polls=args.exit_when_idle)
    return 0


def _start_job(ctx: Any, kind: str, source: str, label: str) -> CrawlJobId:
    """One run = one crawl job (an ``--every`` repetition is a new job). Registered before any URL
    is admitted so every tagged task has a registry row; a registry failure never blocks the run
    (the id is still minted and propagated, the job simply has no registry row)."""
    job = CrawlJobId.new()
    try:
        ctx.storage.crawl_jobs.register(
            job, kind=kind, source=source[:100], label=label[:100], started_at=datetime.now(UTC)
        )
    except StorageError as exc:
        _log.warning("crawl_job_register_failed", crawl_job_id=str(job), error=str(exc)[:200])
    return job


def _finish_job(ctx: Any, job: CrawlJobId) -> None:
    """Only a run that completed writes ``finished_at``; a crash leaves it NULL (= unknown)."""
    try:
        ctx.storage.crawl_jobs.finish(job, finished_at=datetime.now(UTC))
    except StorageError as exc:
        _log.warning("crawl_job_finish_failed", crawl_job_id=str(job), error=str(exc)[:200])


def _policy_sync(ctx: Any, settings: Settings, *, apply: bool = True) -> Any:
    """Re-admit policy-refused pages if the crawl policy changed since the last start."""
    job = _start_job(ctx, "policy-sync", "policy", "policy_blocked") if apply else None

    def urls_of_host(host: str) -> Any:
        ref = UrlRef.of(f"https://{host}/")
        for known in ctx.storage.urls.urls_of_domain(ref.domain_id):
            yield known.url, known.url_id

    report = policy_sync(
        settings,
        RedisMarker(ctx.redis, namespace=settings.redis.namespace),
        urls_of_host,
        ctx.storage.fetch_attempts,
        ctx.admitter,
        crawl_job_id=job,
        apply=apply,
    )
    if job is not None:
        _finish_job(ctx, job)
    return report


def cmd_policy_sync(args: Any, settings: Settings) -> int:
    ctx = build(settings)
    report = _policy_sync(ctx, settings, apply=args.apply)
    doc = {
        "state": report.state,
        "fingerprint": report.fingerprint,
        "previous": report.previous,
        "requeue": report.requeue.to_doc() if report.requeue else None,
        "dry_run": not args.apply,
    }
    print(json.dumps(doc, indent=2, sort_keys=True), flush=True)
    return 0


def cmd_seeds(args: Any, settings: Settings) -> int:
    ctx = build(settings)
    meta = dict(item.split("=", 1) for item in args.meta)
    if settings.discovery.policy_sync:
        try:  # a failed sync must never keep the seeds from loading
            report = _policy_sync(ctx, settings)
            print(json.dumps({"policy_sync": report.state, "fingerprint": report.fingerprint}))
        except Exception as exc:  # noqa: BLE001
            _log.warning("policy_sync_failed", error=str(exc)[:300])

    def run() -> None:
        job = _start_job(ctx, "seeds", args.source, Path(args.file).name)
        report = load_seeds(
            Path(args.file),
            source=args.source,
            metadata=meta,
            admitter=ctx.admitter,
            scope=ctx.scope,
            repo=ctx.storage.discovery,
            crawl_job_id=job,
        )
        print(json.dumps(asdict(report) | {"crawl_job_id": str(job)}, sort_keys=True), flush=True)
        _finish_job(ctx, job)

    return _repeat(args.every, run)


def cmd_search(args: Any, settings: Settings) -> int:
    ctx = build(settings)
    queries, digest = read_queries(Path(args.queries))
    fetch = settings.workers.fetch
    fetchers = {"clearnet": http_fetch(settings.search.timeout_s, fetch.user_agent, fetch.proxy)}
    if settings.workers.tor_network.socks_proxy:
        proxy = settings.workers.tor_network.socks_proxy
        fetchers["tor"] = http_fetch(settings.search.timeout_s, fetch.user_agent, proxy)
    runner = SearchRunner(
        settings.search,
        fetchers=fetchers,
        admitter=ctx.admitter,
        scope=ctx.scope,
        repo=ctx.storage.discovery,
        metrics=ctx.metrics,
    )

    def run() -> None:
        job = _start_job(ctx, "search", "search", Path(args.queries).name)
        for report in runner.run(queries, crawl_job_id=job):
            doc = asdict(report) | {"query_file_sha256": digest, "crawl_job_id": str(job)}
            print(json.dumps(doc, sort_keys=True), flush=True)
        _finish_job(ctx, job)

    return _repeat(args.every, run)


def _requeue_urls(ctx: Any, args: Any) -> Any:
    """(url, url_id) of what the operator pointed at: all URLs of the given hosts and crawl jobs."""
    seen: set[str] = set()
    for host in args.domain:
        ref = UrlRef.of(f"https://{host.strip().lower()}/")
        for known in ctx.storage.urls.urls_of_domain(ref.domain_id):
            if str(known.url_id) not in seen:
                seen.add(str(known.url_id))
                yield known.url, known.url_id
    for raw in args.job:
        for ju in ctx.storage.crawl_job_urls.urls_for_job(CrawlJobId(raw), limit=100_000):
            if str(ju.url_id) not in seen:
                seen.add(str(ju.url_id))
                yield ju.url, ju.url_id


def cmd_requeue(args: Any, settings: Settings) -> int:
    """Find URLs that crawl policy refused; with --apply re-admit them. Dry run by default."""
    if not args.domain and not args.job:
        print("give at least one --domain HOST or --job JOB_ID", file=sys.stderr)
        return 2
    since = None
    if args.since:
        since = datetime.fromisoformat(args.since)
        since = since if since.tzinfo else since.replace(tzinfo=UTC)
    ctx = build(settings)
    report = RequeueReport()
    blocked = find_blocked(
        _requeue_urls(ctx, args),
        ctx.storage.fetch_attempts,
        since=since,
        limit=args.limit,
        report=report,
    )
    if not args.apply:
        for _ in blocked:  # exhaust the generator: it only reads
            pass
        print(
            json.dumps(
                report.to_doc() | {"dry_run": True, "hint": "add --apply to re-admit these URLs"},
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    job = _start_job(ctx, "requeue", ",".join(args.domain + args.job), "policy_blocked")
    requeue(blocked, ctx.admitter, crawl_job_id=job, report=report)
    print(json.dumps(report.to_doc() | {"dry_run": False}, indent=2, sort_keys=True), flush=True)
    _finish_job(ctx, job)
    return 0


def cmd_decisions(args: Any, settings: Settings) -> int:
    from crawler2.storage.scylla import ScyllaStorage

    storage = ScyllaStorage.open(settings.scylla, instance="crawler2-discover")
    ref = UrlRef.of(args.url)
    state = storage.discovery.admission_states([ref.url_id]).get(ref.url_id)
    rows = storage.discovery.decisions(ref.url_id)
    print(
        json.dumps(
            {
                "url": ref.url,
                "state": asdict(state) if state else None,
                "decisions": [asdict(r) | {"decision": json.loads(r.decision)} for r in rows],
            },
            indent=2,
            sort_keys=True,
            default=str,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crawler2-discover", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("admit", help="consume urls.discovered and admit links")
    p.add_argument("--exit-when-idle", type=int, default=None, help="stop after N empty polls")
    p.set_defaults(func=cmd_admit)
    p = sub.add_parser("seeds", help="load a seed file and admit its URLs")
    p.add_argument("file")
    p.add_argument("--source", required=True, help="seed source name (provenance)")
    p.add_argument("--meta", action="append", default=[], help="operator metadata k=v")
    p.add_argument("--every", type=float, default=None, help="repeat every S seconds")
    p.set_defaults(func=cmd_seeds)
    p = sub.add_parser("search", help="run operator queries through the search adapters")
    p.add_argument("--queries", required=True, help="operator query file")
    p.add_argument("--every", type=float, default=None, help="repeat every S seconds")
    p.set_defaults(func=cmd_search)
    p = sub.add_parser(
        "requeue",
        help="re-admit URLs that crawl policy refused (dry run unless --apply)",
    )
    p.add_argument(
        "--domain",
        action="append",
        default=[],
        help="host whose known URLs are checked (repeatable)",
    )
    p.add_argument(
        "--job",
        action="append",
        default=[],
        help="crawl job id whose URLs are checked (repeatable)",
    )
    p.add_argument(
        "--since",
        default=None,
        help="only refusals finished at/after this ISO time (UTC if no zone)",
    )
    p.add_argument("--limit", type=int, default=None, help="stop after N refused URLs")
    p.add_argument("--apply", action="store_true", help="really re-admit (default: only count)")
    p.set_defaults(func=cmd_requeue)
    p = sub.add_parser(
        "policy-sync",
        help="re-admit policy-refused URLs if the crawl policy changed since the last start",
    )
    p.add_argument("--apply", action="store_true", help="really re-admit (default: only count)")
    p.set_defaults(func=cmd_policy_sync)
    p = sub.add_parser("decisions", help="show the recorded filter decisions of a URL")
    p.add_argument("url")
    p.set_defaults(func=cmd_decisions)
    args = parser.parse_args(argv)
    settings = Settings()
    configure_logging(settings)
    result: int = args.func(args, settings)
    return result


if __name__ == "__main__":
    sys.exit(main())
