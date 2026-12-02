"""Bounded V016 verification on the LIVE keyspace as crawler2_app (verified TLS; env as in job_url_live.sh).

Drives the real extractor and the real ScyllaPageMetadataRepository.observe() for synthetic pages on
`*.example` hosts only. It does NOT run the extraction worker/service: that would write page.changed rows
to the live outbox. Prints url ids and observation ids for an independent readback.
    python -I benchmarks/p5-live/title_metadata_live.py
"""

import uuid
from datetime import UTC, datetime, timedelta

from antipiracy_contracts.ids import ObservationId
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration import Settings
from crawler2.extraction.extract import extract
from crawler2.storage.scylla import ScyllaStorage

run = uuid.uuid4().hex[:8]
t0 = datetime.now(UTC).replace(microsecond=0)
storage = ScyllaStorage.open(Settings().scylla, instance="dev-1:extraction:1:" + "0" * 32)


def html(title: str, body: str) -> bytes:
    return (
        f"<html><head><title>{title}</title></head><body><main><h1>{body}</h1></main></body></html>"
    ).encode()


def step(page: UrlRef, title: str, body: str, minutes: int) -> None:
    ex = extract(html(title, body), page=page, content_type="text/html")
    obs = ObservationId.new()
    change = storage.page_metadata.observe(
        page.url_id, ex.metadata.title, observed_at=t0 + timedelta(minutes=minutes),
        observation_id=obs, page_version_id=ex.page_version_id, revision_id=ex.revision_id,
        extractor=ex.extractor, normalization=ex.normalization,
    )  # fmt: skip
    print(
        f"  obs={obs} revision={ex.revision_id} title={ex.metadata.title!r} -> "
        + (f"CHANGE {change.old_value!r}->{change.new_value!r}" if change else "no change")
    )


p1 = UrlRef.of(f"https://title-live-{run}.example/a")  # title-only edit, then a repeat
p2 = UrlRef.of(f"https://title-live-{run}.example/b")  # repeat only
p3 = UrlRef.of(f"https://title-live-{run}.example/c")  # title + content change
print(f"RUN={run}")
for name, page, steps in (
    (
        "p1 title-only then repeat",
        p1,
        [("Old", "same body", 0), ("New", "same body", 1), ("New", "same body", 2)],
    ),
    ("p2 repeat", p2, [("Same", "body b", 0), ("Same", "body b", 1)]),
    ("p3 title+content", p3, [("Ep 1", "Episode 1", 0), ("Ep 2", "Episode 2", 1)]),
):
    print(f"{name}: url_id={page.url_id}")
    for title, body, m in steps:
        step(page, title, body, m)
for page in (p1, p2, p3):
    print(
        page.url_id,
        "changes:",
        [(c.old_value, c.new_value) for c in storage.page_metadata.changes(page.url_id)],
    )
storage.close()
