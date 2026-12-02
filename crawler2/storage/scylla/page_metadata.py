"""Page metadata change records (V016): a title-only edit is a metadata change, not a revision.

``observe`` compares a newly extracted field value with the last observed one for the URL. Equal:
nothing is written beyond the first-ever baseline. Different: one immutable change row (old, new,
observed time, observation/page-version provenance, the content revision current at that time) and
a new baseline. Replaying an observation rewrites the same rows. The content-revision path is never
touched, so a genuine content change keeps using it unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from antipiracy_contracts.ids import ObservationId, PageRevisionId, PageVersionId, UrlId

from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
STRONG = Consistency.STRONG_READ

_CURRENT_GET = (
    "SELECT value, observed_at, observation_id FROM {ks}.page_metadata_current "
    "WHERE url_id = ? AND field = ?"
)
_CURRENT_SET = (
    "INSERT INTO {ks}.page_metadata_current (url_id, field, value, observed_at, observation_id, "
    "page_version_id, revision_id) VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_CHANGE_SET = (
    "INSERT INTO {ks}.page_metadata_changes (url_id, field, observed_at, observation_id, "
    "old_value, new_value, revision_id, page_version_id, previous_observation_id, extractor, "
    "normalization) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_CHANGES = (
    "SELECT field, observed_at, observation_id, old_value, new_value, revision_id, "
    "page_version_id, previous_observation_id, extractor, normalization "
    "FROM {ks}.page_metadata_changes WHERE url_id = ? AND field = ? LIMIT ?"
)


@dataclass(frozen=True, slots=True)
class MetadataChange:
    url_id: UrlId
    field: str
    observed_at: datetime
    observation_id: ObservationId
    old_value: str | None
    new_value: str | None
    revision_id: PageRevisionId
    page_version_id: PageVersionId
    previous_observation_id: ObservationId | None
    extractor: str
    normalization: str


class ScyllaPageMetadataRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def current(self, url_id: UrlId, field: str = "title") -> tuple[bool, str | None]:
        """``(observed_before, value)``; value is None for an observed-absent field."""
        rows = self._s.execute(self._s.bind(_CURRENT_GET, STRONG, (url_id.uuid, field)))
        return (True, rows[0].value) if rows else (False, None)

    def observe(
        self,
        url_id: UrlId,
        value: str | None,
        *,
        observed_at: datetime,
        observation_id: ObservationId,
        page_version_id: PageVersionId,
        revision_id: PageRevisionId,
        extractor: str,
        normalization: str,
        field: str = "title",
    ) -> MetadataChange | None:
        """The change this observation reveals, or None (baseline, unchanged, stale or replayed)."""
        rows = self._s.execute(self._s.bind(_CURRENT_GET, STRONG, (url_id.uuid, field)))
        change: MetadataChange | None = None
        previous: ObservationId | None = None
        if rows:
            prev = rows[0]
            previous = ObservationId.from_uuid(prev.observation_id)
            if prev.observation_id == observation_id.uuid:
                return None  # this very observation was already applied
            if utc(prev.observed_at) > observed_at:
                return None  # an older observation never rewrites a newer baseline
            if prev.value == value:
                return None  # repeated identical observation: nothing to record
            change = MetadataChange(
                url_id,
                field,
                observed_at,
                observation_id,
                prev.value,
                value,
                revision_id,
                page_version_id,
                previous,
                extractor,
                normalization,
            )
            self._s.execute(
                self._s.bind(
                    _CHANGE_SET,
                    AUTH,
                    (
                        url_id.uuid,
                        field,
                        observed_at,
                        observation_id.uuid,
                        prev.value,
                        value,
                        revision_id.uuid,
                        page_version_id.uuid,
                        prev.observation_id,
                        extractor,
                        normalization,
                    ),
                )
            )
        self._s.execute(
            self._s.bind(
                _CURRENT_SET,
                AUTH,
                (
                    url_id.uuid,
                    field,
                    value,
                    observed_at,
                    observation_id.uuid,
                    page_version_id.uuid,
                    revision_id.uuid,
                ),
            )
        )
        return change

    def changes(
        self, url_id: UrlId, field: str = "title", limit: int = 100
    ) -> list[MetadataChange]:
        """Newest first."""
        rows = self._s.execute(
            self._s.bind(_CHANGES, STRONG, (url_id.uuid, field, max(1, min(limit, 1000))))
        )
        return [
            MetadataChange(
                url_id,
                r.field,
                utc(r.observed_at),
                ObservationId.from_uuid(r.observation_id),
                r.old_value,
                r.new_value,
                PageRevisionId.from_uuid(r.revision_id),
                PageVersionId.from_uuid(r.page_version_id),
                ObservationId.from_uuid(r.previous_observation_id)
                if r.previous_observation_id
                else None,
                r.extractor,
                r.normalization,
            )
            for r in rows
        ]
