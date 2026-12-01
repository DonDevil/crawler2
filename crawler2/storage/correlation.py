"""Correlation-id conversion for storage (V012).

Typed ids print as ``cor_<32 hex>`` (``str(CorrelationId)``) while the outbox and the V012 columns
hold the bare UUID (``CorrelationId.uuid``). V011's review-candidate columns are *text* and contain
the prefixed form, so looking one of those up in ``attempts_by_correlation`` (uuid) needs this
conversion.
"""

from __future__ import annotations

import re
import uuid

from antipiracy_contracts.ids import CorrelationId

from crawler2.storage.errors import InvalidRecordError

_PREFIXED = re.compile(r"^cor_([0-9a-fA-F]{32})$")


def correlation_uuid(value: str | uuid.UUID | CorrelationId) -> uuid.UUID:
    """UUID of a correlation id given as a typed id, a UUID, ``cor_<32 hex>`` or a UUID string."""
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, CorrelationId):
        return value.uuid
    match = _PREFIXED.match(value.strip())
    try:
        return uuid.UUID(match.group(1) if match else value.strip())
    except ValueError as exc:
        raise InvalidRecordError(f"not a correlation id: {value!r}") from exc
