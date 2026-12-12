"""Scylla access to the P8-owned tables (migration V005; design §8).

Only P8 reads or writes them. Every LWT here is single-partition
(``Consistency.SERIAL``: Paxos at ``LOCAL_SERIAL``); reads that must observe
completed LWTs are issued at ``LOCAL_SERIAL`` too. A timed-out CAS has an
unknown outcome: every CAS here is safe to repeat, and the callers reconcile
against the stored row (P2 evidence "pattern B").
"""

from __future__ import annotations

import random
import time
import uuid
from datetime import datetime
from typing import Any

from antipiracy_contracts.ids import ContentId, EventId, MediaId, ObservationId
from cassandra import ConsistencyLevel
from cassandra.query import BoundStatement

from crawler2.media.model import (
    ClaimResult,
    EncodeClaim,
    EncodeClaimResult,
    GapRecord,
    HashRecord,
    MediaLatest,
    ProbeRecord,
    ReaderMode,
    ReaderState,
    StoredClaim,
)
from crawler2.storage.errors import StorageUnavailableError
from crawler2.storage.layout import (
    CONTENT_SHARDS,
    day_bucket,
    earliest_wins,
    latest_wins,
    month_bucket,
    months_back,
    shard_of,
)

# The exact M5/M6 statements of P2's derived path (scylla/media.py), so that the
# observation path and the hash path write the same cells with the same timestamp
# rules and therefore commute (design §6.3). Table schemas are unchanged.
from crawler2.storage.scylla.media import _BY_CONTENT, _VERSION_FIRST, _VERSION_LAST
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

DERIVED = Consistency.DERIVED_WRITE
SERIAL = Consistency.SERIAL
STRONG = Consistency.STRONG_READ
AUTH = Consistency.AUTHORITATIVE_WRITE
_CAS_ATTEMPTS = 5

_STATE_COLS = (
    "reader, epoch, owner, lease_until, next_bucket, state, gap_from, gap_to, gaps, started_bucket"
)
_STATE_GET = f"SELECT {_STATE_COLS} FROM {{ks}}.media_reader_state WHERE reader = ?"
_STATE_CREATE = (
    f"INSERT INTO {{ks}}.media_reader_state ({_STATE_COLS}, updated_at, updated_by) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS"
)
_ACQUIRE = (
    "UPDATE {ks}.media_reader_state SET epoch = ?, owner = ?, lease_until = ?, updated_at = ?, "
    "updated_by = ? WHERE reader = ? IF epoch = ? AND lease_until <= ?"
)
_RENEW = (
    "UPDATE {ks}.media_reader_state SET lease_until = ?, updated_at = ?, updated_by = ? "
    "WHERE reader = ? IF epoch = ? AND owner = ?"
)
_ADVANCE = (
    "UPDATE {ks}.media_reader_state SET next_bucket = ?, lease_until = ?, updated_at = ?, "
    "updated_by = ? WHERE reader = ? IF epoch = ? AND next_bucket = ? AND state = ?"
)
_ENTER_GAP = (
    "UPDATE {ks}.media_reader_state SET state = ?, gap_from = ?, gap_to = ?, gaps = ?, "
    "updated_at = ?, updated_by = ? WHERE reader = ? IF epoch = ? AND next_bucket = ? "
    "AND state = ?"
)
_ACCEPT_GAP = (
    "UPDATE {ks}.media_reader_state SET state = ?, next_bucket = ?, epoch = ?, owner = ?, "
    "lease_until = ?, updated_at = ?, updated_by = ? WHERE reader = ? "
    "IF epoch = ? AND state = ? AND next_bucket = ?"
)
_GAP_DETECTED = (
    "UPDATE {ks}.media_reader_gaps SET gap_to = ?, detected_at = ?, detected_by = ? "
    "WHERE reader = ? AND gap_from = ?"
)
_GAP_ACCEPTED = (
    "UPDATE {ks}.media_reader_gaps SET gap_to = ?, accepted_at = ?, accepted_by = ?, note = ? "
    "WHERE reader = ? AND gap_from = ?"
)
_GAPS = (
    "SELECT reader, gap_from, gap_to, detected_at, detected_by, accepted_at, accepted_by, note "
    "FROM {ks}.media_reader_gaps WHERE reader = ?"
)
_CLAIM = (
    "INSERT INTO {ks}.media_observation_claims (page_observation_id, media_id, event_id, "
    "envelope, claimed_at, claimed_epoch, claimed_by) VALUES (?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS"
)
_CLAIM_COLS = "event_id, envelope, claimed_epoch, claimed_by, committed_at"
_CLAIM_GET = (
    f"SELECT {_CLAIM_COLS} FROM {{ks}}.media_observation_claims "
    "WHERE page_observation_id = ? AND media_id = ?"
)
_CLAIMS_ON = (
    f"SELECT media_id, {_CLAIM_COLS} FROM {{ks}}.media_observation_claims "
    "WHERE page_observation_id = ?"
)
_COMMITTED = (
    "UPDATE {ks}.media_observation_claims SET committed_at = ? "
    "WHERE page_observation_id = ? AND media_id = ? IF committed_at = null"
)
_PROBE_INSERT = (
    "INSERT INTO {ks}.media_probes (media_id, month, probed_at, probe_id, doc) "
    "VALUES (?, ?, ?, ?, ?)"
)
_PROBES = "SELECT doc FROM {ks}.media_probes WHERE media_id = ? AND month = ?"
_HASH_INSERT = (
    "INSERT INTO {ks}.media_hashes (media_id, month, hashed_at, hash_id, outcome, content_id, "
    "doc) VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_HASHES = "SELECT doc FROM {ks}.media_hashes WHERE media_id = ? AND month = ?"
_LATEST_PROBE = (
    "UPDATE {ks}.media_probe_latest USING TIMESTAMP ? SET probe_doc = ? WHERE media_id = ?"
)
_LATEST_HASH = (
    "UPDATE {ks}.media_probe_latest USING TIMESTAMP ? SET hash_doc = ? WHERE media_id = ?"
)
_LATEST_OK = (
    "UPDATE {ks}.media_probe_latest USING TIMESTAMP ? SET ok_hash_doc = ? WHERE media_id = ?"
)
_ENC_CLAIM = (
    "INSERT INTO {ks}.encode_claims (content_id, spec_key, event_id, envelope, claimed_at, "
    "claimed_by, source_media_id, referer) VALUES (?, ?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS"
)
_ENC_COLS = (
    "content_id, spec_key, event_id, envelope, claimed_at, claimed_by, source_media_id, emitted_at"
)
_ENC_GET = f"SELECT {_ENC_COLS} FROM {{ks}}.encode_claims WHERE content_id = ? AND spec_key = ?"
_ENC_EMITTED = (
    "UPDATE {ks}.encode_claims SET emitted_at = ? WHERE content_id = ? AND spec_key = ? "
    "IF emitted_at = null"
)
_ENC_REISSUE = (
    "UPDATE {ks}.encode_claims SET event_id = ?, envelope = ?, claimed_at = ?, claimed_by = ?, "
    "emitted_at = null WHERE content_id = ? AND spec_key = ? IF event_id = ?"
)
_ENC_INDEX = (
    "INSERT INTO {ks}.encode_claims_by_day (day, shard, content_id, spec_key, claimed_at) "
    "VALUES (?, ?, ?, ?, ?)"
)
_ENC_DAY = "SELECT content_id, spec_key FROM {ks}.encode_claims_by_day WHERE day = ? AND shard = ?"
ENCODE_DAY_SHARDS = 8
"""encode_claims_by_day partitions per day."""
_LATEST_GET = (
    "SELECT probe_doc, hash_doc, ok_hash_doc FROM {ks}.media_probe_latest WHERE media_id = ?"
)


def _reader_state(row: Any) -> ReaderState:
    return ReaderState(
        reader=row.reader,
        epoch=row.epoch,
        owner=row.owner,
        lease_until=utc(row.lease_until),
        next_bucket=row.next_bucket,
        state=ReaderMode(row.state),
        gap_from=row.gap_from,
        gap_to=row.gap_to,
        gaps=row.gaps or 0,
        started_bucket=row.started_bucket,
    )


def _encode_claim(row: Any) -> EncodeClaim:
    return EncodeClaim(
        content_id=str(ContentId.from_uuid(row.content_id)),
        spec_key=row.spec_key,
        event_id=str(EventId.from_uuid(row.event_id)),
        envelope=row.envelope,
        claimed_at=utc(row.claimed_at),
        claimed_by=row.claimed_by,
        source_media_id=(
            str(MediaId.from_uuid(row.source_media_id)) if row.source_media_id else None
        ),
        emitted=row.emitted_at is not None,
    )


def _claim(row: Any) -> StoredClaim:
    return StoredClaim(
        event_id=str(EventId.from_uuid(row.event_id)),
        envelope=row.envelope,
        claimed_epoch=row.claimed_epoch,
        claimed_by=row.claimed_by,
        committed=row.committed_at is not None,
    )


class ScyllaRegistryStore:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    # --- helpers --------------------------------------------------------------

    def _serial_read(self, cql: str, values: tuple[Any, ...]) -> list[Any]:
        """A read that completes in-flight Paxos rounds (sees every applied LWT)."""
        statement: BoundStatement = self._s.bind(cql, STRONG, values)
        statement.consistency_level = ConsistencyLevel.LOCAL_SERIAL
        return self._cas_rows(statement)

    def _cas_rows(self, statement: Any) -> list[Any]:
        for attempt in range(_CAS_ATTEMPTS):
            try:
                return self._s.execute(statement)
            except StorageUnavailableError:
                if attempt == _CAS_ATTEMPTS - 1:
                    raise
                time.sleep(random.uniform(0.05, 0.2) * 2**attempt)  # noqa: S311 -- jitter
        raise AssertionError("unreachable")  # pragma: no cover

    def _cas(self, cql: str, values: tuple[Any, ...]) -> bool:
        return bool(self._cas_rows(self._s.bind(cql, SERIAL, values))[0].applied)

    # --- reader state (ADR-024 rule 3) -----------------------------------------------

    def state(self, reader: str) -> ReaderState | None:
        rows = self._serial_read(_STATE_GET, (reader,))
        return _reader_state(rows[0]) if rows else None

    def create_state(self, state: ReaderState, *, at: datetime, by: str) -> bool:
        return self._cas(
            _STATE_CREATE,
            (
                state.reader,
                state.epoch,
                state.owner,
                state.lease_until,
                state.next_bucket,
                state.state.value,
                state.gap_from,
                state.gap_to,
                state.gaps,
                state.started_bucket,
                at,
                by,
            ),
        )

    def acquire(
        self, reader: str, *, expected_epoch: int, owner: str, lease_until: datetime, now: datetime
    ) -> bool:
        """Take an expired lease: epoch + 1. Fails while any lease is still valid."""
        return self._cas(
            _ACQUIRE,
            (expected_epoch + 1, owner, lease_until, now, owner, reader, expected_epoch, now),
        )

    def renew(
        self, reader: str, *, epoch: int, owner: str, lease_until: datetime, now: datetime
    ) -> bool:
        return self._cas(_RENEW, (lease_until, now, owner, reader, epoch, owner))

    def advance(
        self,
        reader: str,
        *,
        epoch: int,
        from_bucket: int,
        lease_until: datetime,
        now: datetime,
        by: str,
    ) -> bool:
        """``next_bucket`` b → b + 1, only for the epoch's owner and only from b."""
        return self._cas(
            _ADVANCE,
            (
                from_bucket + 1,
                lease_until,
                now,
                by,
                reader,
                epoch,
                from_bucket,
                ReaderMode.RUNNING.value,
            ),
        )

    def enter_gap(
        self, state: ReaderState, *, epoch: int, gap_to: int, now: datetime, by: str
    ) -> bool:
        """Record the gap, then halt the reader (``state = gap``)."""
        self._s.execute(
            self._s.bind(_GAP_DETECTED, AUTH, (gap_to, now, by, state.reader, state.next_bucket))
        )
        return self._cas(
            _ENTER_GAP,
            (
                ReaderMode.GAP.value,
                state.next_bucket,
                gap_to,
                state.gaps + 1,
                now,
                by,
                state.reader,
                epoch,
                state.next_bucket,
                ReaderMode.RUNNING.value,
            ),
        )

    def accept_gap(
        self, state: ReaderState, *, resume_at: int, now: datetime, by: str, note: str
    ) -> bool:
        """Operator: record the accepted loss first, then resume at ``resume_at``.

        The epoch is bumped, so the halted owner must acquire again.
        """
        if state.state is not ReaderMode.GAP or state.gap_from is None:
            raise ValueError("the reader is not in a gap")
        self._s.execute(
            self._s.bind(
                _GAP_ACCEPTED, AUTH, (resume_at, now, by, note, state.reader, state.gap_from)
            )
        )
        return self._cas(
            _ACCEPT_GAP,
            (
                ReaderMode.RUNNING.value,
                resume_at,
                state.epoch + 1,
                None,
                now,
                now,
                by,
                state.reader,
                state.epoch,
                ReaderMode.GAP.value,
                state.next_bucket,
            ),
        )

    def gaps(self, reader: str) -> list[GapRecord]:
        rows = self._s.execute(self._s.bind(_GAPS, STRONG, (reader,)))
        return [
            GapRecord(
                reader=r.reader,
                gap_from=r.gap_from,
                gap_to=r.gap_to,
                detected_at=utc(r.detected_at) if r.detected_at else None,
                detected_by=r.detected_by,
                accepted_at=utc(r.accepted_at) if r.accepted_at else None,
                accepted_by=r.accepted_by,
                note=r.note,
            )
            for r in rows
        ]

    # --- observation claims (design §4.4) ----------------------------------------------

    def claim_observation(
        self,
        page_observation_id: ObservationId,
        media_id: MediaId,
        *,
        event_id: EventId,
        envelope: str,
        at: datetime,
        epoch: int,
        by: str,
    ) -> ClaimResult:
        """Write-once decision. On loss, the stored claim is returned and must be used."""
        rows = self._cas_rows(
            self._s.bind(
                _CLAIM,
                SERIAL,
                (page_observation_id.uuid, media_id.uuid, event_id.uuid, envelope, at, epoch, by),
            )
        )
        if rows[0].applied:
            return ClaimResult(
                won=True,
                claim=StoredClaim(str(event_id), envelope, epoch, by, committed=False),
            )
        stored = _claim(rows[0])
        # A repeated (timed-out) CAS finds our own earlier write: still ours.
        return ClaimResult(won=stored.event_id == str(event_id), claim=stored)

    def claim(self, page_observation_id: ObservationId, media_id: MediaId) -> StoredClaim | None:
        rows = self._serial_read(_CLAIM_GET, (page_observation_id.uuid, media_id.uuid))
        return _claim(rows[0]) if rows else None

    def claims_on(self, page_observation_id: ObservationId) -> dict[str, StoredClaim]:
        rows = self._serial_read(_CLAIMS_ON, (page_observation_id.uuid,))
        return {str(MediaId.from_uuid(r.media_id)): _claim(r) for r in rows}

    def mark_committed(
        self, page_observation_id: ObservationId, media_id: MediaId, *, at: datetime
    ) -> None:
        """Idempotent: a second call finds ``committed_at`` set and changes nothing."""
        self._cas(_COMMITTED, (at, page_observation_id.uuid, media_id.uuid))

    # --- probe/hash view (design §6.2) ---------------------------------------------------

    def latest(self, media_id: MediaId) -> MediaLatest | None:
        rows = self._s.execute(self._s.bind(_LATEST_GET, STRONG, (media_id.uuid,)))
        if not rows:
            return None
        r = rows[0]
        return MediaLatest(
            media_id=media_id,
            probe=ProbeRecord.from_json(r.probe_doc) if r.probe_doc else None,
            hash=HashRecord.from_json(r.hash_doc) if r.hash_doc else None,
            ok_hash=HashRecord.from_json(r.ok_hash_doc) if r.ok_hash_doc else None,
        )

    # --- probe and hash facts (design §5.4, §6.3) ---------------------------------------

    def record_probe(self, probe: ProbeRecord) -> None:
        """Authoritative probe row, then the derived latest view (latest-wins)."""
        media = MediaId(probe.media_id)
        self._s.execute(
            self._s.bind(
                _PROBE_INSERT,
                AUTH,
                (
                    media.uuid,
                    month_bucket(probe.probed_at),
                    probe.probed_at,
                    uuid.UUID(probe.probe_id),
                    probe.to_json(),
                ),
            )
        )
        self._s.execute_all(self._probe_derived(probe))

    def record_hash(self, record: HashRecord) -> None:
        """Authoritative hash row, then latest view and (ok only) M5/M6."""
        media = MediaId(record.media_id)
        content = record.content_id
        self._s.execute(
            self._s.bind(
                _HASH_INSERT,
                AUTH,
                (
                    media.uuid,
                    month_bucket(record.hashed_at),
                    record.hashed_at,
                    uuid.UUID(record.hash_id),
                    record.outcome.value,
                    content.uuid if content is not None else None,
                    record.to_json(),
                ),
            )
        )
        self._s.execute_all(self._hash_derived(record))

    def _probe_derived(self, probe: ProbeRecord) -> list[BoundStatement]:
        media = MediaId(probe.media_id)
        return [
            self._s.bind(
                _LATEST_PROBE,
                DERIVED,
                (latest_wins(probe.probed_at), probe.to_json(), media.uuid),
            )
        ]

    def _hash_derived(self, record: HashRecord) -> list[BoundStatement]:
        s = self._s
        media = MediaId(record.media_id)
        latest = latest_wins(record.hashed_at)
        statements = [s.bind(_LATEST_HASH, DERIVED, (latest, record.to_json(), media.uuid))]
        key = record.content
        if key is None:
            return statements
        earliest = earliest_wins(record.hashed_at)
        version = (media.uuid, month_bucket(record.hashed_at), key.content_id.uuid)
        statements += [
            s.bind(_LATEST_OK, DERIVED, (latest, record.to_json(), media.uuid)),
            s.bind(
                _BY_CONTENT,
                DERIVED,
                (
                    earliest,
                    record.locator_url,
                    record.hashed_at,
                    key.content_id.uuid,
                    shard_of(media, CONTENT_SHARDS),
                    media.uuid,
                ),
            ),
            s.partition_batch(
                [
                    s.bind(
                        _VERSION_FIRST,
                        DERIVED,
                        (earliest, key.scheme, str(key.digest), record.hashed_at, *version),
                    ),
                    s.bind(_VERSION_LAST, DERIVED, (latest, record.hashed_at, *version)),
                ],
                DERIVED,
            ),
        ]
        return statements

    def probes(self, media_id: MediaId, *, since: datetime, until: datetime) -> list[ProbeRecord]:
        results = self._s.execute_many(
            self._s.bind(_PROBES, STRONG, (media_id.uuid, month))
            for month in months_back(until, since)
        )
        found = [ProbeRecord.from_json(r.doc) for rows in results for r in rows]
        found = [p for p in found if since <= p.probed_at <= until]
        return sorted(found, key=lambda p: p.probed_at, reverse=True)

    def hashes(self, media_id: MediaId, *, since: datetime, until: datetime) -> list[HashRecord]:
        results = self._s.execute_many(
            self._s.bind(_HASHES, STRONG, (media_id.uuid, month))
            for month in months_back(until, since)
        )
        found = [HashRecord.from_json(r.doc) for rows in results for r in rows]
        found = [h for h in found if since <= h.hashed_at <= until]
        return sorted(found, key=lambda h: h.hashed_at, reverse=True)

    def rebuild(self, media_id: MediaId, *, since: datetime, until: datetime) -> tuple[int, int]:
        """Re-derive ``media_probe_latest`` and the hash side of M5/M6 from the
        authoritative probe/hash rows (B.5 #3). Returns (probes, hashes) replayed."""
        probes = self.probes(media_id, since=since, until=until)
        hashes = self.hashes(media_id, since=since, until=until)
        for probe in probes:
            self._s.execute_all(self._probe_derived(probe))
        for record in hashes:
            self._s.execute_all(self._hash_derived(record))
        return len(probes), len(hashes)

    # --- encode claims (design §7.1) -------------------------------------------------------

    def index_encode_claim(self, content_id: ContentId, spec_key: str, *, at: datetime) -> None:
        """The sweeper's index row, written *before* the claim (idempotent)."""
        self._s.execute(
            self._s.bind(
                _ENC_INDEX,
                AUTH,
                (
                    day_bucket(at),
                    shard_of(content_id, ENCODE_DAY_SHARDS),
                    content_id.uuid,
                    spec_key,
                    at,
                ),
            )
        )

    def claim_encode(
        self,
        content_id: ContentId,
        spec_key: str,
        *,
        event_id: EventId,
        envelope: str,
        at: datetime,
        by: str,
        source_media_id: MediaId,
        referer: str | None,
    ) -> EncodeClaimResult:
        """Write-once: at most one logical encode request per (content, spec)."""
        rows = self._cas_rows(
            self._s.bind(
                _ENC_CLAIM,
                SERIAL,
                (
                    content_id.uuid,
                    spec_key,
                    event_id.uuid,
                    envelope,
                    at,
                    by,
                    source_media_id.uuid,
                    referer,
                ),
            )
        )
        if rows[0].applied:
            claim = EncodeClaim(
                str(content_id),
                spec_key,
                str(event_id),
                envelope,
                at,
                by,
                str(source_media_id),
                emitted=False,
            )
            return EncodeClaimResult(won=True, claim=claim)
        stored = _encode_claim(rows[0])
        return EncodeClaimResult(won=stored.event_id == str(event_id), claim=stored)

    def reissue_encode(
        self,
        content_id: ContentId,
        spec_key: str,
        *,
        old_event_id: EventId,
        event_id: EventId,
        envelope: str,
        at: datetime,
        by: str,
    ) -> bool:
        """Replace the claim's request with a newer one (a fresh source link), exactly once.

        Conditional on the stored ``event_id``: of two hosts reissuing from the same claim only
        one wins. ``emitted_at`` is cleared so the sweeper emits the new envelope if this
        process dies before it does. Nothing else of the claim, its day index or the source media
        changes.
        """
        return self._cas(
            _ENC_REISSUE,
            (
                event_id.uuid,
                envelope,
                at,
                by,
                content_id.uuid,
                spec_key,
                old_event_id.uuid,
            ),
        )

    def encode_claim(self, content_id: ContentId, spec_key: str) -> EncodeClaim | None:
        rows = self._serial_read(_ENC_GET, (content_id.uuid, spec_key))
        return _encode_claim(rows[0]) if rows else None

    def mark_emitted(self, content_id: ContentId, spec_key: str, *, at: datetime) -> None:
        self._cas(_ENC_EMITTED, (at, content_id.uuid, spec_key))

    def encode_claims_on(self, day: datetime) -> list[tuple[ContentId, str]]:
        results = self._s.execute_many(
            self._s.bind(_ENC_DAY, STRONG, (day_bucket(day), shard))
            for shard in range(ENCODE_DAY_SHARDS)
        )
        return [(ContentId.from_uuid(r.content_id), r.spec_key) for rows in results for r in rows]
