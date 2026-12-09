# ruff: noqa: E501, S608  (LIMIT is a clamped int, never user text; values are bound)
"""Read-only crawl-data view for ``GET /v1/domains``, ``/v1/urls/...``: what was learned about domains and pages, page versions, field-level change history and
links. Metadata and history come from Scylla; page BODIES live in object storage (content-addressed) and are not served here. Every query is bounded and read-only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from crawler2.ops_api.server import OpsError, bad_request
from crawler2.storage.errors import StorageUnavailableError
from crawler2.storage.layout import INLINK_SHARDS, URLS_BY_DOMAIN_SHARDS
from crawler2.storage.scylla.session import Consistency

_R = Consistency.EVENTUAL_READ
MAX_SCAN = 5000  # rows examined by one text search of the domain list
MAX_MONTHS = 36
MAX_COUNT = 100_000
MAX_BODY = 1_000_000


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(UTC).isoformat() if v is not None else None


def _uuid(raw: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise bad_request(f"{what} is not a valid UUID") from None


class CrawlDataBackend:
    def __init__(self, session: Any, objects: Any = None) -> None:
        self._s = session
        self._objects = objects  # zero-argument factory returning a read-only object store (``close()``-able), or None

    def _q(self, cql: str, *vals: Any) -> list[Any]:
        try:
            return list(self._s.execute(self._s.bind(cql, _R, vals)))
        except StorageUnavailableError:
            raise OpsError(
                503, "storage_unavailable", "the database is currently unavailable"
            ) from None

    def domains(self, limit: int, after: str | None, q: str | None) -> dict[str, Any]:
        """Token order (stable, not alphabetical). ``q`` filters on the host name and examines at most MAX_SCAN rows per call; ``next`` continues."""
        out: list[dict[str, Any]] = []
        cur, examined = after, 0
        needle = (q or "").lower()
        while len(out) < limit and examined < (MAX_SCAN if needle else limit):
            page = min(500 if needle else limit, MAX_SCAN)
            if cur:
                rows = self._q(
                    "SELECT domain_id, host, first_seen FROM {ks}.domains WHERE token(domain_id) > token(?) LIMIT "
                    + str(page),
                    _uuid(cur, "after"),
                )
            else:
                rows = self._q(
                    "SELECT domain_id, host, first_seen FROM {ks}.domains LIMIT " + str(page)
                )
            if not rows:
                cur = None
                break
            for r in rows:
                examined += 1
                cur = str(r.domain_id)
                if not needle or needle in (r.host or "").lower():
                    out.append(
                        {
                            "domain_id": str(r.domain_id),
                            "host": r.host,
                            "first_seen": _iso(r.first_seen),
                        }
                    )
                    if len(out) >= limit:
                        break
            if len(rows) < page:
                cur = None
                break
        return {"domains": out, "next": cur if len(out) >= limit or examined >= MAX_SCAN else None}

    def domain_get(self, domain_id: str) -> dict[str, Any]:
        d = _uuid(domain_id, "domain id")
        rows = self._q(
            "SELECT domain_id, host, first_seen FROM {ks}.domains WHERE domain_id = ?", d
        )
        if not rows:
            raise OpsError(404, "not_found", "no such domain")
        return {
            "domain_id": domain_id,
            "host": rows[0].host,
            "first_seen": _iso(rows[0].first_seen),
        }

    def domain_urls(self, domain_id: str, limit: int, after: str | None) -> dict[str, Any]:
        """Pages of one domain across its 64 shards. ``after`` = ``<shard>:<url_id>`` (or empty to start)."""
        d = _uuid(domain_id, "domain id")
        shard, last = 0, None
        if after:
            try:
                sh, _, u = after.partition(":")
                shard, last = int(sh), (_uuid(u, "after") if u else None)
            except ValueError:
                raise bad_request("after is not a valid cursor") from None
        out: list[dict[str, Any]] = []
        while len(out) < limit and shard < URLS_BY_DOMAIN_SHARDS:
            want = limit - len(out)
            base = "SELECT url_id, url, first_seen, last_observed_at, last_status FROM {ks}.urls_by_domain WHERE domain_id = ? AND shard = ?"
            rows = self._q(
                base + (" AND url_id > ?" if last else "") + f" LIMIT {want}",
                *((d, shard, last) if last else (d, shard)),
            )
            for r in rows:
                out.append(
                    {
                        "url_id": str(r.url_id),
                        "url": r.url,
                        "first_seen": _iso(r.first_seen),
                        "last_observed_at": _iso(r.last_observed_at),
                        "last_status": r.last_status,
                    }
                )
                last = r.url_id
            if len(rows) < want:
                shard, last = shard + 1, None
        nxt = (
            f"{shard}:{last}"
            if shard < URLS_BY_DOMAIN_SHARDS and last
            else (f"{shard}:" if shard < URLS_BY_DOMAIN_SHARDS else None)
        )
        return {"urls": out, "next": nxt if len(out) >= limit else None}

    def domain_stats(self, domain_id: str, cap: int) -> dict[str, Any]:
        """Known pages of one domain: the sum over its shards, stopping once ``cap`` is reached (then ``at_least`` is true)."""
        d = _uuid(domain_id, "domain id")
        cap = max(1, min(cap, MAX_COUNT))
        total = 0
        for shard in range(URLS_BY_DOMAIN_SHARDS):
            rows = self._q(
                "SELECT COUNT(*) AS n FROM {ks}.urls_by_domain WHERE domain_id = ? AND shard = ?", d, shard
            )
            total += int(rows[0].n) if rows else 0
            if total >= cap:
                return {"domain_id": domain_id, "pages": cap, "at_least": True, "cap": cap}
        return {"domain_id": domain_id, "pages": total, "at_least": False, "cap": cap}

    def url_body(self, url_id: str, version_id: str, max_bytes: int) -> dict[str, Any]:
        """The stored text of one page version, read from object storage by its digest. Text only and size-capped; the caller shows it as source, never as a page."""
        if self._objects is None:
            raise OpsError(501, "not_implemented", "page bodies are not available: object storage is not configured for this service")
        u, vid = _uuid(url_id, "url id"), _uuid(version_id, "version id")
        max_bytes = max(1, min(max_bytes, MAX_BODY))
        now = datetime.now(UTC)
        y, m = now.year, now.month
        found = None
        for _ in range(MAX_MONTHS):
            rows = self._q(
                "SELECT page_version_id, body_digest, body_size, content_type FROM {ks}.page_versions_by_url WHERE url_id = ? AND month = ?",
                u,
                y * 100 + m,
            )
            found = next((r for r in rows if r.page_version_id == vid), None)
            if found:
                break
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        if found is None or not found.body_digest:
            raise OpsError(404, "not_found", "no such page version")
        base = {
            "url_id": url_id,
            "page_version_id": version_id,
            "body_digest": found.body_digest,
            "body_size": found.body_size,
            "content_type": found.content_type,
            "max_bytes": max_bytes,
        }
        ctype = (found.content_type or "").split(";")[0].strip().lower()
        if ctype and not (ctype.startswith("text/") or ctype.endswith(("json", "xml", "javascript"))):
            return {**base, "text": None, "reason": "not_text", "truncated": False}
        if found.body_size is not None and found.body_size > max_bytes:
            return {**base, "text": None, "reason": "too_large", "truncated": True}
        from antipiracy_contracts.digests import ContentDigest
        from antipiracy_contracts.models.blobs import BlobRef
        from crawler2.storage.objectstore.layout import raw_key, uri_of

        store = self._objects()
        try:
            digest = ContentDigest(found.body_digest if ":" in found.body_digest else "sha256:" + found.body_digest)
            ref = BlobRef(uri=uri_of(store.bucket, raw_key(digest)), digest=digest, size_bytes=found.body_size or 0)
            try:
                data = store.get(ref)
            except StorageUnavailableError:
                raise OpsError(503, "storage_unavailable", "object storage is currently unavailable") from None
            except Exception as exc:  # noqa: BLE001 - missing/mismatching object must not become a 500
                raise OpsError(404, "body_unavailable", f"the stored body could not be read ({type(exc).__name__})") from None
        finally:
            store.close()
        if b"\x00" in data[:4096]:
            return {**base, "text": None, "reason": "binary", "truncated": False}
        return {**base, "text": data.decode("utf-8", errors="replace"), "reason": None, "truncated": False}

    def url_get(self, url_id: str) -> dict[str, Any]:
        u = _uuid(url_id, "url id")
        st = self._q(
            "SELECT url, domain_id, first_seen, last_observed_at, last_status, last_page_version_id FROM {ks}.url_state WHERE url_id = ?",
            u,
        )
        if not st:
            raise OpsError(404, "not_found", "no such URL")
        s = st[0]
        lo = self._q(
            "SELECT observation_id, observed_at, http_status, page_version_id, content_type, etag, last_modified, snapshot_uri FROM {ks}.latest_observation_by_url WHERE url_id = ?",
            u,
        )
        cur = self._q(
            "SELECT field, value, observed_at, previous_value FROM {ks}.page_metadata_current WHERE url_id = ?",
            u,
        )
        latest = None
        if lo:
            o = lo[0]
            latest = {
                "observation_id": str(o.observation_id),
                "observed_at": _iso(o.observed_at),
                "http_status": o.http_status,
                "page_version_id": str(o.page_version_id) if o.page_version_id else None,
                "content_type": o.content_type,
                "etag": o.etag,
                "last_modified": o.last_modified,
                "snapshot_uri": o.snapshot_uri,
            }
        return {
            "url_id": url_id,
            "url": s.url,
            "domain_id": str(s.domain_id) if s.domain_id else None,
            "first_seen": _iso(s.first_seen),
            "last_observed_at": _iso(s.last_observed_at),
            "last_status": s.last_status,
            "last_page_version_id": str(s.last_page_version_id) if s.last_page_version_id else None,
            "latest_observation": latest,
            "metadata": [
                {
                    "field": c.field,
                    "value": c.value,
                    "observed_at": _iso(c.observed_at),
                    "previous_value": c.previous_value,
                }
                for c in cur
            ],
        }

    def url_versions(self, url_id: str, months: int) -> dict[str, Any]:
        u = _uuid(url_id, "url id")
        now = datetime.now(UTC)
        y, m = now.year, now.month
        out: list[dict[str, Any]] = []
        for _ in range(min(max(months, 1), MAX_MONTHS)):
            for r in self._q(
                "SELECT page_version_id, first_seen, last_seen, body_digest, body_size, content_type FROM {ks}.page_versions_by_url WHERE url_id = ? AND month = ?",
                u,
                y * 100 + m,
            ):
                out.append(
                    {
                        "page_version_id": str(r.page_version_id),
                        "month": y * 100 + m,
                        "first_seen": _iso(r.first_seen),
                        "last_seen": _iso(r.last_seen),
                        "body_digest": r.body_digest,
                        "body_size": r.body_size,
                        "content_type": r.content_type,
                    }
                )
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        out.sort(key=lambda v: v["first_seen"] or "", reverse=True)
        return {
            "url_id": url_id,
            "versions": out,
            "searched_months": min(max(months, 1), MAX_MONTHS),
            "note": "versions older than the searched window are not listed",
        }

    def url_changes(self, url_id: str, limit: int) -> dict[str, Any]:
        u = _uuid(url_id, "url id")
        fields = [
            r.field
            for r in self._q("SELECT field FROM {ks}.page_metadata_current WHERE url_id = ?", u)
        ]
        out: list[dict[str, Any]] = []
        for f in fields:
            for r in self._q(
                "SELECT observed_at, observation_id, old_value, new_value, page_version_id, previous_observation_id, extractor FROM {ks}.page_metadata_changes WHERE url_id = ? AND field = ? LIMIT "
                + str(limit),
                u,
                f,
            ):
                out.append(
                    {
                        "field": f,
                        "observed_at": _iso(r.observed_at),
                        "observation_id": str(r.observation_id),
                        "old_value": r.old_value,
                        "new_value": r.new_value,
                        "page_version_id": str(r.page_version_id) if r.page_version_id else None,
                        "extractor": r.extractor,
                    }
                )
        out.sort(key=lambda c: c["observed_at"] or "", reverse=True)
        return {"url_id": url_id, "changes": out[:limit]}

    def url_links(self, url_id: str, direction: str, limit: int) -> dict[str, Any]:
        u = _uuid(url_id, "url id")
        if direction == "in":
            rows: list[dict[str, Any]] = []
            for sh in range(INLINK_SHARDS):
                for r in self._q(
                    "SELECT source_url_id, source_url, first_seen, last_seen FROM {ks}.inlinks_by_url WHERE target_url_id = ? AND shard = ? LIMIT "
                    + str(limit),
                    u,
                    sh,
                ):
                    rows.append(
                        {
                            "source_url_id": str(r.source_url_id),
                            "source_url": r.source_url,
                            "first_seen": _iso(r.first_seen),
                            "last_seen": _iso(r.last_seen),
                        }
                    )
                if len(rows) >= limit:
                    break
            return {"url_id": url_id, "direction": "in", "links": rows[:limit]}
        st = self._q("SELECT last_page_version_id FROM {ks}.url_state WHERE url_id = ?", u)
        if not st or not st[0].last_page_version_id:
            return {"url_id": url_id, "direction": "out", "links": []}
        rows2 = self._q(
            "SELECT target_url_id, relation, target_url, anchor_text, nofollow FROM {ks}.links_by_page_version WHERE page_version_id = ? LIMIT "
            + str(limit),
            st[0].last_page_version_id,
        )
        return {
            "url_id": url_id,
            "direction": "out",
            "page_version_id": str(st[0].last_page_version_id),
            "links": [
                {
                    "target_url_id": str(r.target_url_id),
                    "relation": r.relation,
                    "target_url": r.target_url,
                    "anchor_text": r.anchor_text,
                    "nofollow": r.nofollow,
                }
                for r in rows2
            ],
        }

    def url_attempts(self, url_id: str, limit: int) -> dict[str, Any]:
        """Crawl jobs that touched this URL (with their correlation links via the job/trace endpoints)."""
        u = _uuid(url_id, "url id")
        rows = self._q(
            "SELECT * FROM {ks}.crawl_jobs_by_url WHERE url_id = ? LIMIT " + str(limit), u
        )
        jobs = [
            {
                k: (
                    _iso(v)
                    if isinstance(v, datetime)
                    else v
                    if isinstance(v, (str, int, float, bool, type(None)))
                    else str(v)
                )
                for k, v in r._asdict().items()
            }
            for r in rows
        ]
        return {"url_id": url_id, "jobs": jobs}
