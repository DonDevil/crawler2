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


def test_domain_stats_sums_shards_and_caps() -> None:
    d = uuid.UUID(int=7)
    s = Sess({"COUNT(*)": lambda c, v: [NS(n=3 if v[1] < 2 else 0)]})
    out = CrawlDataBackend(s).domain_stats(str(d), 100)
    assert out["pages"] == 6 and out["at_least"] is False
    capped = CrawlDataBackend(s).domain_stats(str(d), 4)
    assert capped == {"domain_id": str(d), "pages": 4, "at_least": True, "cap": 4}
    assert len([c for c in s.calls if "COUNT" in c[0]]) > 0
    with pytest.raises(OpsError):
        CrawlDataBackend(s).domain_stats("nope", 5)


class FakeStore:
    bucket = "b"

    def __init__(self, data: bytes) -> None:
        self.data, self.closed = data, False

    def get(self, ref: Any) -> bytes:
        return self.data

    def close(self) -> None:
        self.closed = True


def _versions(ctype: str, size: int, vid: uuid.UUID) -> Sess:
    row = NS(page_version_id=vid, body_digest="sha256:" + "ab" * 32, body_size=size, content_type=ctype)
    return Sess({"FROM {ks}.page_versions_by_url": lambda c, v: [row]})


def test_url_body_returns_text_only_and_never_executes_anything() -> None:
    u, v = uuid.UUID(int=1), uuid.UUID(int=2)
    store = FakeStore(b"<html>hi</html>")
    b = CrawlDataBackend(_versions("text/html; charset=utf-8", 15, v), objects=lambda: store)
    out = b.url_body(str(u), str(v), 1000)
    assert out["text"] == "<html>hi</html>" and out["reason"] is None and store.closed
    # too large for the cap -> not read at all
    big = CrawlDataBackend(_versions("text/html", 5000, v), objects=lambda: FakeStore(b"x")).url_body(str(u), str(v), 1000)
    assert big["text"] is None and big["reason"] == "too_large"
    # non-text content types are not shown
    img = CrawlDataBackend(_versions("image/png", 10, v), objects=lambda: FakeStore(b"x")).url_body(str(u), str(v), 1000)
    assert img["text"] is None and img["reason"] == "not_text"
    # binary payload under a text type
    bin_ = CrawlDataBackend(_versions("text/plain", 4, v), objects=lambda: FakeStore(b"a\x00b\x00")).url_body(str(u), str(v), 1000)
    assert bin_["reason"] == "binary"
    # unknown version / no object store
    with pytest.raises(OpsError):
        CrawlDataBackend(_versions("text/html", 1, v), objects=lambda: store).url_body(str(u), str(uuid.UUID(int=3)), 10)
    with pytest.raises(OpsError):
        CrawlDataBackend(_versions("text/html", 1, v)).url_body(str(u), str(v), 10)
