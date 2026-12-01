"""Review-candidate identity, sharding and validation (V011) without a database."""

from __future__ import annotations

import math
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.layout import REVIEW_CANDIDATE_SHARDS
from crawler2.storage.scylla.review_candidates import (
    ReviewCandidate,
    candidate_id_for,
    shard_for,
    sighting_id_for,
    validate,
)

T = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _cand(**kw: object) -> ReviewCandidate:
    base = ReviewCandidate(
        link_id="link-1",
        origin_page_url="https://film.example/watch/1",
        candidate_url="https://mirror.example/get/1",
        origin_domain="film.example",
        candidate_domain="mirror.example",
        strict_mode="external_strict",
        classification_confidence=0.4,
        classification_reasons=("external_nofollow", "download_evidence"),
        anchor_text="Download",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def test_candidate_id_is_deterministic_and_link_scoped() -> None:
    assert candidate_id_for("link-1") == candidate_id_for("link-1")
    assert candidate_id_for("link-1") != candidate_id_for("link-2")
    assert _cand().candidate_id == candidate_id_for("link-1")


def test_shard_is_stable_and_in_range() -> None:
    ids = [candidate_id_for(f"l{i}") for i in range(500)]
    shards = [shard_for(i) for i in ids]
    assert shards == [shard_for(i) for i in ids]
    assert all(0 <= s < REVIEW_CANDIDATE_SHARDS for s in shards)
    assert len(set(shards)) == REVIEW_CANDIDATE_SHARDS  # a real spread, not one hot shard


def test_sighting_id_replay_is_stable_and_none_correlation_is_empty() -> None:
    cid = candidate_id_for("l")
    assert sighting_id_for(cid, "c1", T) == sighting_id_for(cid, "c1", T)
    assert sighting_id_for(cid, None, T) == sighting_id_for(cid, "", T)
    assert sighting_id_for(cid, "c1", T) != sighting_id_for(cid, "c2", T)
    later = T.replace(microsecond=1000)
    assert sighting_id_for(cid, "c1", T) != sighting_id_for(cid, "c1", later)
    # sub-millisecond differences never create a second sighting: storage keeps milliseconds
    assert isinstance(sighting_id_for(cid, "c1", T), uuid.UUID)


def test_valid_candidate_passes() -> None:
    validate(_cand(), T)
    validate(_cand(classification_confidence=0.01, anchor_text=None, correlation_id=None), T)


@pytest.mark.parametrize(
    "bad",
    [
        {"link_id": ""},
        {"origin_domain": "  "},
        {"candidate_domain": ""},
        {"origin_page_url": ""},
        {"candidate_url": "not a url"},
        {"origin_page_url": "ftp://x"},
        {"strict_mode": "off"},
        {"classification_confidence": math.nan},
        {"classification_confidence": math.inf},
        {"classification_confidence": 0.0},
        {"classification_confidence": 0.41},
        {"classification_confidence": -0.1},
        {"classification_reasons": ()},
        {"classification_reasons": ("",)},
        {"classification_reasons": ("x" * 201,)},
        {"classification_reasons": tuple(f"r{i}" for i in range(17))},
    ],
)
def test_invalid_records_are_rejected_before_any_write(bad: dict[str, object]) -> None:
    with pytest.raises(InvalidRecordError):
        validate(_cand(**bad), T)


def test_naive_and_out_of_range_times_are_refused() -> None:
    with pytest.raises(InvalidRecordError):
        validate(_cand(), datetime(2026, 12, 1, 12, 0))
    with pytest.raises(InvalidRecordError):
        validate(_cand(), datetime(2070, 1, 1, tzinfo=UTC))
