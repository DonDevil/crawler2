# ruff: noqa: E501, PT018
"""Crawl-data read API: cursor logic and bounds against a scripted session (the CQL itself is exercised by the live check in the report)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from crawler2.ops_api.crawldata_backend import CrawlDataBackend
from crawler2.ops_api.server import OpsError

NS = SimpleNamespace
T = datetime(2026, 12, 1, tzinfo=UTC)


class Sess:
    """Returns canned rows by matching the statement text; records every (cql, values)."""

    def __init__(self, table: dict[str, Any]) -> None:
        self.t, self.calls = table, []

    def bind(self, cql: str, cons: Any, vals: Any) -> tuple[str, Any]:
        return cql, vals

    def execute(self, stmt: tuple[str, Any]) -> list[Any]:
        cql, vals = stmt
        self.calls.append((cql, vals))
        for key, fn in self.t.items():
            if key in cql:
                return fn(cql, vals)
        return []


def ids(n: int) -> list[uuid.UUID]:
    return [uuid.UUID(int=i + 1) for i in range(n)]


def test_domains_pages_by_token_and_search_scans_in_bounds() -> None:
    d = ids(5)
    rows = [NS(domain_id=x, host=f"h{i}.example", first_seen=T) for i, x in enumerate(d)]
    s = Sess(
        {
            "FROM {ks}.domains": lambda c, v: (
                rows[: int(c.rsplit("LIMIT ", 1)[1])] if "token" not in c else rows[3:]
            )
        }
    )
    b = CrawlDataBackend(s)
    out = b.domains(2, None, None)
    assert [x["host"] for x in out["domains"]] == ["h0.example", "h1.example"] and out[
        "next"
    ] == str(d[1])
    assert b.domains(2, str(d[2]), None)["domains"][0]["host"] == "h3.example"
    hit = b.domains(10, None, "H4")
    assert [x["host"] for x in hit["domains"]] == ["h4.example"]
    with pytest.raises(OpsError):
        b.domains(2, "not-a-uuid", None)


def test_domain_urls_walks_shards_and_returns_a_cursor() -> None:
    d, u = uuid.UUID(int=99), ids(3)

    def rows(cql: str, v: tuple[Any, ...]) -> list[Any]:
        shard = v[1]
        if shard == 0:
            return [
                NS(
                    url_id=u[0],
                    url="https://a/1",
                    first_seen=T,
                    last_observed_at=T,
                    last_status=200,
                )
            ]
        if shard == 1:
            return [
                NS(
                    url_id=u[1],
                    url="https://a/2",
                    first_seen=T,
                    last_observed_at=T,
                    last_status=404,
                ),
                NS(
                    url_id=u[2],
                    url="https://a/3",
                    first_seen=T,
                    last_observed_at=None,
                    last_status=None,
                ),
            ]
        return []

    b = CrawlDataBackend(Sess({"FROM {ks}.urls_by_domain": rows}))
    out = b.domain_urls(str(d), 3, None)
    assert [x["url"] for x in out["urls"]] == ["https://a/1", "https://a/2", "https://a/3"] and out[
        "next"
    ]
    last = b.domain_urls(str(d), 100, out["next"])
    assert last["urls"] == [] or all(x["url"] != "https://a/1" for x in last["urls"])
    assert last["next"] is None


def test_url_get_404_and_versions_window_is_bounded() -> None:
    u = uuid.UUID(int=5)
    with pytest.raises(OpsError) as e:
        CrawlDataBackend(Sess({})).url_get(str(u))
    assert e.value.status == 404
    s = Sess(
        {
            "page_versions_by_url": lambda c, v: (
                [
                    NS(
                        page_version_id=uuid.UUID(int=v[1] % 1000 + 1),
                        first_seen=T,
                        last_seen=T,
                        body_digest="sha256:x",
                        body_size=10,
                        content_type="text/html",
                    )
                ]
                if v[1] % 2 == 0
                else []
            )
        }
    )
    out = CrawlDataBackend(s).url_versions(str(u), 1000)
    assert out["searched_months"] == 36 and len(s.calls) == 36
    assert all(isinstance(r["month"], int) for r in out["versions"])


def test_changes_collect_every_field_newest_first() -> None:
    u = uuid.UUID(int=5)
    s = Sess(
        {
            "FROM {ks}.page_metadata_current": lambda c, v: [NS(field="title"), NS(field="etag")],
            "FROM {ks}.page_metadata_changes": lambda c, v: [
                NS(
                    observed_at=T if v[1] == "title" else datetime(2026, 12, 5, tzinfo=UTC),
                    observation_id=uuid.UUID(int=1),
                    old_value="a",
                    new_value="b",
                    page_version_id=None,
                    previous_observation_id=None,
                    extractor="x",
                )
            ],
        }
    )
    out = CrawlDataBackend(s).url_changes(str(u), 10)
    assert [c["field"] for c in out["changes"]] == ["etag", "title"]
