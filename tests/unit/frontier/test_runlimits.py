"""Run limits (pages / time / indefinite) against an in-memory Redis stand-in."""

from __future__ import annotations

from typing import Any

import pytest

from crawler2.frontier.runlimits import PAUSE_PREFIX, RunLimits, validate


class FakeRedis:
    def __init__(self) -> None:
        self.h: dict[str, dict[str, str]] = {}
        self.now = 1000.0

    def time(self) -> tuple[int, int]:
        return int(self.now), int((self.now % 1) * 1e6)

    def delete(self, key: str) -> None:
        self.h.pop(key, None)

    def hset(
        self, key: str, field: str | None = None, value: str | None = None, mapping: Any = None
    ) -> None:
        d = self.h.setdefault(key, {})
        if mapping:
            d.update(mapping)
        if field is not None:
            d[field] = str(value)

    def hget(self, key: str, field: str) -> str | None:
        return self.h.get(key, {}).get(field)

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.h.get(key, {}))

    def hincrby(self, key: str, field: str, n: int) -> None:
        d = self.h.setdefault(key, {})
        d[field] = str(int(d.get(field, 0)) + n)


class FakeFrontier:
    def __init__(self) -> None:
        self.p: dict[str, str] = {}

    def pause(self, queue: object = None, *, reason: str = "") -> None:
        self.p["*"] = reason

    def resume(self, queue: object = None) -> None:
        self.p.pop("*", None)

    def paused(self) -> dict[str, str]:
        return dict(self.p)


def make() -> tuple[RunLimits, FakeRedis, FakeFrontier]:
    r, f = FakeRedis(), FakeFrontier()
    return RunLimits(r, f, namespace="ns"), r, f  # type: ignore[arg-type]


def test_no_run_means_no_stop() -> None:
    lim, _, f = make()
    assert lim.status().state == "none"
    assert lim.active() is False
    assert lim.check() is None
    assert f.p == {}


def test_page_cap_stops_and_pauses() -> None:
    lim, _, f = make()
    lim.start(max_pages=3, runtime_minutes=None)
    assert lim.active()
    lim.count(2)
    assert lim.check() is None
    lim.count()
    assert lim.check() == "max_pages"
    st = lim.status()
    assert (st.state, st.stopped_reason, st.pages) == ("stopped", "max_pages", 3)
    assert f.p["*"] == PAUSE_PREFIX + "max_pages"
    assert lim.active() is False  # counting stops with the run


def test_time_limit_uses_redis_clock() -> None:
    lim, r, f = make()
    lim.start(max_pages=None, runtime_minutes=2)
    r.now += 119
    assert lim.check() is None
    assert 0 < (lim.status().seconds_left or 0) <= 1.5
    r.now += 2
    assert lim.check() == "time_limit"
    assert f.p["*"] == PAUSE_PREFIX + "time_limit"


def test_whichever_comes_first_and_first_reason_kept() -> None:
    lim, r, _ = make()
    lim.start(max_pages=5, runtime_minutes=1)
    lim.count(5)
    r.now += 100  # both limits are now past
    assert lim.check() == "max_pages"
    assert lim.check() is None  # already stopped
    assert lim.status().stopped_reason == "max_pages"


def test_indefinite_run_never_stops() -> None:
    lim, r, f = make()
    lim.start(max_pages=None, runtime_minutes=None)
    lim.count(10**6)
    r.now += 10**7
    assert lim.check() is None
    assert f.p == {}
    assert lim.status().state == "running"


def test_start_lifts_only_its_own_pause() -> None:
    lim, _, f = make()
    f.pause(reason="operator: maintenance")
    lim.start(max_pages=1, runtime_minutes=None)
    assert f.p["*"] == "operator: maintenance"
    lim.count()
    lim.check()
    lim.start(max_pages=10, runtime_minutes=None)  # a new run continues the same frontier
    assert f.p == {}
    assert lim.status().pages == 0


def test_clear_forgets_run() -> None:
    lim, _, f = make()
    lim.start(max_pages=1, runtime_minutes=None)
    lim.count()
    lim.check()
    assert lim.clear().state == "none"
    assert f.p == {}


def test_exhaustion_is_reported_not_stored() -> None:
    lim, _, _ = make()
    lim.start(max_pages=100, runtime_minutes=None)
    st = lim.status()
    assert st.as_dict(frontier_idle=False)["state"] == "running"
    out = st.as_dict(frontier_idle=True)
    assert (out["state"], out["stopped_reason"]) == ("exhausted", "url_exhaustion")


@pytest.mark.parametrize(
    ("pages", "minutes"), [(0, None), (-1, None), (None, 0), (True, None), (1.5, None)]
)
def test_rejects_bad_limits(pages: Any, minutes: Any) -> None:
    with pytest.raises(ValueError, match="must be"):
        validate(pages, minutes)
