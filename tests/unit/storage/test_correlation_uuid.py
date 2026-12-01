"""correlation_uuid: the typed id, its printed form and bare UUIDs all map to the same UUID."""

from __future__ import annotations

import uuid

import pytest
from antipiracy_contracts.ids import CorrelationId

from crawler2.storage.correlation import correlation_uuid
from crawler2.storage.errors import InvalidRecordError


def test_every_spelling_of_one_id_maps_to_one_uuid() -> None:
    corr = CorrelationId.new()
    assert correlation_uuid(corr) == corr.uuid
    assert correlation_uuid(corr.uuid) == corr.uuid
    assert correlation_uuid(str(corr)) == corr.uuid  # "cor_<32 hex>", what V011 stores
    assert correlation_uuid(str(corr.uuid)) == corr.uuid
    assert correlation_uuid(f"  {corr}  ") == corr.uuid
    assert correlation_uuid(str(corr).upper().replace("COR_", "cor_")) == corr.uuid


@pytest.mark.parametrize(
    "bad", ["", "cor_", "cor_xyz", "evt_" + "a" * 32, "not-a-uuid", "cor_" + "a" * 31]
)
def test_malformed_values_are_rejected(bad: str) -> None:
    with pytest.raises(InvalidRecordError):
        correlation_uuid(bad)


def test_distinct_ids_stay_distinct() -> None:
    assert correlation_uuid(CorrelationId.new()) != correlation_uuid(CorrelationId.new())
    assert isinstance(correlation_uuid(CorrelationId.new()), uuid.UUID)
