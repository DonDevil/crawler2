"""Page metadata change records (V016): a title-only edit is a metadata change, not a revision.

``observe`` compares a newly extracted field value with the last observed one for the URL. Equal:
nothing is written beyond the first-ever baseline. Different: the baseline moves by a conditional
write (``IF observation_id = <read>``; the loser re-reads and re-decides), then one immutable change
row (old, new, observed time, provenance, the content revision current at that time) is written.
The baseline stores the value it replaced, so replaying the observation that set it repairs a change
row lost to a crash between the two writes. The content-revision path is never touched.

Values are capped at ``MAX_VALUE_CHARS``; the extractor already bounds titles (``_TEXT_LIMIT``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from antipiracy_contracts.ids import ObservationId, PageRevisionId, PageVersionId, UrlId

from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
STRONG = Consistency.STRONG_READ
SERIAL = Consistency.SERIAL
MAX_VALUE_CHARS = 1000
_CAS_ATTEMPTS = 5

_CURRENT_GET = (
    "SELECT value, observed_at, observation_id, previous_value, previous_observation_id, "
    "page_version_id, revision_id FROM {ks}.page_metadata_current WHERE url_id = ? AND field = ?"
)
_CURRENT_FIRST = (
    "INSERT INTO {ks}.page_metadata_current (url_id, field, value, observed_at, observation_id, "
    "page_version_id, revision_id) VALUES (?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS"
)
_CURRENT_MOVE = (
    "UPDATE {ks}.page_metadata_current SET value = ?, observed_at = ?, observation_id = ?, "
    "page_version_id = ?, revision_id = ?, previous_value = ?, previous_observation_id = ? "
    "WHERE url_id = ? AND field = ? IF observation_id = ?"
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


def _cap(value: str | None) -> str | None:
    return value[:MAX_VALUE_CHARS] if value is not None else None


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
        """The change this observation reveals, or None (baseline, unchanged or stale)."""
        value = _cap(value)
        u = url_id.uuid

        def change(
            old: str | None, prev_obs: ObservationId | None, rev: PageRevisionId, pv: PageVersionId
        ) -> MetadataChange:
            return MetadataChange(
                url_id,
                field,
                observed_at,
                observation_id,
                old,
                value,
                rev,
                pv,
                prev_obs,
                extractor,
                normalization,
            )

        for _ in range(_CAS_ATTEMPTS):
            rows = self._s.execute(self._s.bind(_CURRENT_GET, SERIAL, (u, field)))
            if not rows:
                first = (
                    u,
                    field,
                    value,
                    observed_at,
                    observation_id.uuid,
                    page_version_id.uuid,
                    revision_id.uuid,
                )
                if self._s.execute(self._s.bind(_CURRENT_FIRST, SERIAL, first))[0].applied:
                    return None  # the baseline
                continue  # another observer set it first: decide against theirs
            cur = rows[0]
            if cur.observation_id == observation_id.uuid:  # replay of the observation that set it
                if cur.previous_observation_id is None:
                    return None
                ch = change(
                    cur.previous_value,
                    ObservationId.from_uuid(cur.previous_observation_id),
                    revision_id,
                    page_version_id,
                )
                self._write_change(ch)  # idempotent: the same key is rewritten
                return ch
            if utc(cur.observed_at) > observed_at or cur.value == value:
                return None  # stale, or a repeated identical observation
            move = (
                value,
                observed_at,
                observation_id.uuid,
                page_version_id.uuid,
                revision_id.uuid,
                cur.value,
                cur.observation_id,
                u,
                field,
                cur.observation_id,
            )
            if self._s.execute(self._s.bind(_CURRENT_MOVE, SERIAL, move))[0].applied:
                ch = change(
                    cur.value,
                    ObservationId.from_uuid(cur.observation_id),
                    revision_id,
                    page_version_id,
                )
                self._write_change(ch)
                return ch
        raise RuntimeError("page metadata baseline contended beyond the retry bound")

    def _write_change(self, c: MetadataChange) -> None:
        self._s.execute(
            self._s.bind(
                _CHANGE_SET,
                AUTH,
                (
                    c.url_id.uuid,
                    c.field,
                    c.observed_at,
                    c.observation_id.uuid,
                    c.old_value,
                    c.new_value,
                    c.revision_id.uuid,
                    c.page_version_id.uuid,
                    c.previous_observation_id.uuid if c.previous_observation_id else None,
                    c.extractor,
                    c.normalization,
                ),
            )
        )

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
