"""Durable NavigationRecord storage (V008, N1-N4). See docs/phases/p02-storage/navigation.md.

Input is the crawler's own ``NavigationRecord`` (``crawler2.crawlers.policy``); this module adds
no competing model. ``record`` is an idempotent upsert keyed by
(``link_id``, ``recorded_at``, ``chain_id``): replaying the same record converges to the same rows.
The caller supplies ``recorded_at`` (the traversal's completion time), never "now" inside the
repository, so a retried write cannot create a second row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from antipiracy_contracts.ids import FetchAttemptId, UrlId
from antipiracy_contracts.urls import CanonicalUrl, canonicalize_url

from crawler2.crawlers.policy import NavigationRecord
from crawler2.storage.layout import NAVIGATION_SHARDS, month_bucket, months_back, shard_of_text
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
EC = Consistency.EVENTUAL_READ
STRONG = Consistency.STRONG_READ

_BY_LINK = (
    "INSERT INTO {ks}.navigation_by_link (link_id, recorded_at, chain_id, origin_domain, "
    "origin_page_url, link_url, link_class, mode, max_external_hops, external_hops_consumed, "
    "last_fetched_url, final_status, stop_reason, blocked_source_url, blocked_url, "
    "blocked_domain, blocked_verdict, pending_url, steps_json, fetch_attempt_id) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_BY_SOURCE = (
    "INSERT INTO {ks}.navigation_by_source_page (source_url_id, month, recorded_at, link_id, "
    "chain_id, origin_domain, link_url, link_class, final_status, stop_reason, "
    "last_fetched_url, external_hops_consumed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_BY_DOMAIN = (
    "INSERT INTO {ks}.navigation_by_domain (origin_domain, month, shard, recorded_at, link_id, "
    "chain_id, origin_page_url, link_url, link_class, final_status, stop_reason, "
    "last_fetched_url, external_hops_consumed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_BLOCKED = (
    "INSERT INTO {ks}.navigation_blocked_by_domain (origin_domain, month, shard, recorded_at, "
    "link_id, chain_id, origin_page_url, blocked_source_url, blocked_url, blocked_domain, "
    "blocked_verdict, stop_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_GET_LINK = "SELECT * FROM {ks}.navigation_by_link WHERE link_id = ? LIMIT ?"
_GET_SOURCE = (
    "SELECT * FROM {ks}.navigation_by_source_page WHERE source_url_id = ? AND month = ? LIMIT ?"
)
_GET_DOMAIN = (
    "SELECT * FROM {ks}.navigation_by_domain "
    "WHERE origin_domain = ? AND month = ? AND shard = ? LIMIT ?"
)
_GET_BLOCKED = (
    "SELECT * FROM {ks}.navigation_blocked_by_domain "
    "WHERE origin_domain = ? AND month = ? AND shard = ? LIMIT ?"
)


def final_status(record: NavigationRecord) -> str:
    """completed | blocked | failed | stopped: derived from the crawler's own fields."""
    if record.stop_reason is None:
        return "completed"
    if record.blocked_url is not None:
        return "blocked"
    if record.pending_url is not None or record.stop_reason == "transport_failure":
        return "failed"
    return "stopped"


@dataclass(frozen=True, slots=True)
class NavigationRow:
    """One stored traversal (any of N1-N4; columns a table lacks are None)."""

    link_id: str
    recorded_at: datetime
    chain_id: str
    origin_domain: str | None
    origin_page_url: str | None
    link_url: str | None
    link_class: str | None
    final_status: str | None
    stop_reason: str | None
    last_fetched_url: str | None
    external_hops_consumed: int | None
    blocked_url: str | None
    blocked_domain: str | None
    blocked_verdict: str | None
    steps: tuple[dict[str, Any], ...]


def _row(r: Any) -> NavigationRow:
    def get(name: str) -> Any:
        return getattr(r, name, None)  # tables N1-N4 share only a subset of columns

    steps = get("steps_json")
    return NavigationRow(
        link_id=r.link_id,
        recorded_at=utc(r.recorded_at),
        chain_id=r.chain_id,
        origin_domain=get("origin_domain"),
        origin_page_url=get("origin_page_url"),
        link_url=get("link_url"),
        link_class=get("link_class"),
        final_status=get("final_status"),
        stop_reason=get("stop_reason"),
        last_fetched_url=get("last_fetched_url"),
        external_hops_consumed=get("external_hops_consumed"),
        blocked_url=get("blocked_url"),
        blocked_domain=get("blocked_domain"),
        blocked_verdict=get("blocked_verdict"),
        steps=tuple(json.loads(steps)) if steps else (),
    )


def _steps_json(record: NavigationRecord) -> str:
    return json.dumps(
        [
            {
                "url": s.url,
                "disposition": s.disposition.value,
                "verdict": s.verdict.value,
                "reason": s.reason,
                "status": s.status,
                "external": s.external,
                "hops_consumed": s.hops_consumed,
            }
            for s in record.steps
        ],
        separators=(",", ":"),
        sort_keys=True,
    )


def source_page_id(url: str) -> UrlId:
    """Identity of the originating page. Raises ``InvalidUrlError`` for a non-URL (never silent)."""
    return UrlId.of(CanonicalUrl(canonicalize_url(url)))


class ScyllaNavigationRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def record(
        self,
        record: NavigationRecord,
        *,
        recorded_at: datetime,
        fetch_attempt_id: FetchAttemptId | None = None,
    ) -> None:
        """Persist one finished (or stopped) traversal. Idempotent; raises on any failure."""
        s, p = self._s, record.provenance
        status = final_status(record)
        month = month_bucket(recorded_at)
        shard = shard_of_text(p.link_id, NAVIGATION_SHARDS)
        source_id = source_page_id(p.origin_page_url).uuid
        domain = p.origin_domain
        link_class = p.link_class.value if hasattr(p.link_class, "value") else str(p.link_class)
        statements = [
            s.bind(
                _BY_LINK,
                AUTH,
                (
                    p.link_id,
                    recorded_at,
                    p.chain_id,
                    domain,
                    p.origin_page_url,
                    p.link_url,
                    link_class,
                    record.mode.value,
                    record.max_external_hops,
                    record.external_hops_consumed,
                    record.last_fetched_url,
                    status,
                    record.stop_reason,
                    record.blocked_source_url,
                    record.blocked_url,
                    record.blocked_domain,
                    record.blocked_verdict.value if record.blocked_verdict else None,
                    record.pending_url,
                    _steps_json(record),
                    fetch_attempt_id.uuid if fetch_attempt_id else None,
                ),
            ),
            s.bind(
                _BY_SOURCE,
                AUTH,
                (
                    source_id,
                    month,
                    recorded_at,
                    p.link_id,
                    p.chain_id,
                    domain,
                    p.link_url,
                    link_class,
                    status,
                    record.stop_reason,
                    record.last_fetched_url,
                    record.external_hops_consumed,
                ),
            ),
            s.bind(
                _BY_DOMAIN,
                AUTH,
                (
                    domain,
                    month,
                    shard,
                    recorded_at,
                    p.link_id,
                    p.chain_id,
                    p.origin_page_url,
                    p.link_url,
                    link_class,
                    status,
                    record.stop_reason,
                    record.last_fetched_url,
                    record.external_hops_consumed,
                ),
            ),
        ]
        if record.blocked_url is not None:
            statements.append(
                s.bind(
                    _BLOCKED,
                    AUTH,
                    (
                        domain,
                        month,
                        shard,
                        recorded_at,
                        p.link_id,
                        p.chain_id,
                        p.origin_page_url,
                        record.blocked_source_url,
                        record.blocked_url,
                        record.blocked_domain,
                        record.blocked_verdict.value if record.blocked_verdict else None,
                        record.stop_reason,
                    ),
                )
            )
        # Up to four rows in four partitions: a small logged batch, applied all-or-nothing.
        s.execute(s.logged_batch(statements, AUTH))

    # --- reads -------------------------------------------------------------------------------

    def by_link(self, link_id: str, *, limit: int = 20) -> list[NavigationRow]:
        """Traversals of one link, newest first (N1). Read-after-write (STRONG)."""
        return [_row(r) for r in self._s.execute(self._s.bind(_GET_LINK, STRONG, (link_id, limit)))]

    def latest(self, link_id: str) -> NavigationRow | None:
        rows = self.by_link(link_id, limit=1)
        return rows[0] if rows else None

    def for_source_page(
        self, page_url: str, *, newest: datetime, oldest: datetime, limit: int = 200
    ) -> list[NavigationRow]:
        source_id = source_page_id(page_url).uuid
        out: list[NavigationRow] = []
        for month in months_back(newest, oldest):
            if len(out) >= limit:
                break
            rows = self._s.execute(
                self._s.bind(_GET_SOURCE, EC, (source_id, month, limit - len(out)))
            )
            out.extend(_row(r) for r in rows)
        return out

    def for_domain(
        self,
        domain: str,
        *,
        newest: datetime,
        oldest: datetime,
        limit: int = 200,
        blocked_only: bool = False,
    ) -> list[NavigationRow]:
        """Traversals (or only blocked ones, N4) of a domain, newest first, merged across shards."""
        cql = _GET_BLOCKED if blocked_only else _GET_DOMAIN
        merged: list[NavigationRow] = []
        for month in months_back(newest, oldest):
            statements = [
                self._s.bind(cql, EC, (domain, month, shard, limit))
                for shard in range(NAVIGATION_SHARDS)
            ]
            for result in self._s.execute_many(statements):
                merged.extend(_row(r) for r in result)
            if len(merged) >= limit:
                break
        merged.sort(key=lambda r: (r.recorded_at, r.link_id), reverse=True)
        return merged[:limit]
