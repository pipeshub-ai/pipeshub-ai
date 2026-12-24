"""The rule every record write applies to the version time: a time never moves to other content.

A write that brings a pair read for its own revision stores it. A write without one keeps the stored pair only
for the same non-empty revision; on any other revision (an empty one included) the time is dropped and a read is
owed. A connector that has never read a version time writes none of the keys.
"""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.version_time import (
    carry_version_time,
    mark_version_time_pending,
    rebind_version_time,
)
from app.models.entities import FileRecord, Record, RecordType
from app.models.source_dates import (
    SOURCE_VERSION_FIELDS,
    SOURCE_VERSION_PENDING_FIELD,
    VersionTimeState,
)

SAVED = 1_780_000_000_000
MODIFIED = 1_785_000_000_000


def _file(rev: str | None = "r2", **extra: object) -> Record:
    return FileRecord(
        id="r1", org_id="o1", record_name="a.pdf", record_type=RecordType.FILE, external_record_id="e1",
        external_revision_id=rev, version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE,
        connector_id="c1", is_file=True, source_updated_at=MODIFIED, **extra,
    )


def _written(record: Record) -> dict:
    doc = record.to_arango_base_record()
    return {k: doc[k] for k in SOURCE_VERSION_FIELDS if k in doc}


def test_a_connector_that_reads_no_version_times_writes_none_of_the_keys() -> None:
    for stored in (None, _file("r1")):
        record = _file("r2")
        carry_version_time(record, stored)
        assert _written(record) == {}


def test_a_fresh_pair_is_stored_and_clears_the_marker() -> None:
    record = _file("r2", source_version_at=SAVED, source_version_revision="r2")
    carry_version_time(record, _file("r1", source_version_pending_at=5))
    assert _written(record) == {"sourceVersionTimestamp": SAVED, "sourceVersionRevisionId": "r2", "sourceVersionPendingAt": None}
    assert record.version_time_state() is VersionTimeState.TIME


def test_a_fresh_none_is_final_for_its_revision() -> None:
    record = _file("r2", source_version_revision="r2")
    carry_version_time(record, None)
    assert record.version_time_state() is VersionTimeState.NONE
    assert _written(record)[SOURCE_VERSION_PENDING_FIELD] is None


def test_the_same_revision_keeps_the_stored_pair() -> None:
    stored = _file("r2", source_version_at=SAVED, source_version_revision="r2")
    record = _file("r2")
    carry_version_time(record, stored)
    assert (record.source_version_at, record.source_version_revision, record.source_version_pending_at) == (SAVED, "r2", None)
    # written explicitly: Neo4j's `SET n +=` would otherwise keep nothing it is not given
    assert _written(record)["sourceVersionTimestamp"] == SAVED


def test_a_new_revision_without_a_pair_drops_the_time_and_owes_a_read() -> None:
    stored = _file("r1", source_version_at=SAVED, source_version_revision="r1")
    record = _file("r2")
    carry_version_time(record, stored)
    assert _written(record) == {"sourceVersionTimestamp": None, "sourceVersionRevisionId": None, "sourceVersionPendingAt": MODIFIED}
    assert record.version_time_state() is VersionTimeState.PENDING


@pytest.mark.parametrize("empty", ["", None])
def test_empty_revision_never_carries(empty: str | None) -> None:
    """GCS and Azure Blob can give an empty revision: empty equals empty, so a carry on "unchanged revision" would put
    an old time on new content. Nor is a read owed: none could be bound to the revision, so no marker is set (a marker
    the connector set is dropped) and the runner never reads it."""
    stored = _file(empty, source_version_at=SAVED, source_version_revision=empty)
    record = _file(empty)
    mark_version_time_pending(record)
    carry_version_time(record, stored)
    assert record.source_version_at is None
    assert record.version_time_state() is VersionTimeState.PENDING
    assert record.source_version_pending_at is None


def test_a_pair_for_another_revision_from_the_connector_is_not_fresh() -> None:
    record = _file("r2", source_version_at=SAVED, source_version_revision="r1")
    carry_version_time(record, _file("r1", source_version_at=SAVED, source_version_revision="r1"))
    assert record.source_version_at is None
    assert record.version_time_state() is VersionTimeState.PENDING


def test_old_writer_revision_change_reads_pending() -> None:
    """An older image moved the revision without touching the pair; the next write by this one marks the read owed."""
    stored = _file("r3", source_version_at=SAVED, source_version_revision="r2")
    record = _file("r3")
    carry_version_time(record, stored)
    assert record.source_version_at is None or record.version_time_state() is VersionTimeState.PENDING
    assert record.source_version_pending_at is not None


def test_a_pending_marker_on_the_same_revision_is_kept() -> None:
    record = _file("r2")
    carry_version_time(record, _file("r2", source_version_pending_at=7))
    assert record.source_version_pending_at == 7


def test_a_connector_can_say_pending_for_a_record_it_did_not_read() -> None:
    record = _file("r2")
    mark_version_time_pending(record)
    carry_version_time(record, _file("r1", source_version_at=SAVED, source_version_revision="r1"))
    assert _written(record) == {"sourceVersionTimestamp": None, "sourceVersionRevisionId": None, "sourceVersionPendingAt": MODIFIED}


def test_a_new_record_written_pending_has_its_marker() -> None:
    record = _file("r1")
    mark_version_time_pending(record)
    carry_version_time(record, None)
    assert record.source_version_pending_at == MODIFIED


class TestRebind:
    """A revision id that also moves on metadata may take the stored pair only when the content is positively unchanged."""

    def test_unchanged_content_moves_the_pair_to_the_new_revision(self) -> None:
        stored = _file("etag-1", source_version_at=SAVED, source_version_revision="etag-1")
        record = _file("etag-2")
        rebind_version_time(record, stored, unchanged=True)
        carry_version_time(record, stored)
        assert (record.source_version_at, record.source_version_revision) == (SAVED, "etag-2")
        assert record.version_time_state() is VersionTimeState.TIME

    def test_unknown_or_changed_content_never_rebinds(self) -> None:
        for unchanged in (False, None):
            stored = _file("etag-1", source_version_at=SAVED, source_version_revision="etag-1")
            record = _file("etag-2")
            rebind_version_time(record, stored, unchanged=unchanged)  # type: ignore[arg-type]
            carry_version_time(record, stored)
            assert record.version_time_state() is VersionTimeState.PENDING

    def test_a_stale_stored_pair_is_never_rebound(self) -> None:
        stored = _file("etag-1", source_version_at=SAVED, source_version_revision="etag-0")
        record = _file("etag-2")
        rebind_version_time(record, stored, unchanged=True)
        carry_version_time(record, stored)
        assert record.version_time_state() is VersionTimeState.PENDING


@pytest.mark.parametrize("stored", [None, "same-rev"])
@pytest.mark.parametrize("at", [1_700_000_000, 99_999_999_999])
def test_a_connector_pair_in_seconds_is_never_stored(stored: str | None, at: int) -> None:
    """A pair whose time reads as seconds is no read, on a new record too: the time is dropped and a read is owed."""
    record = _file("r2", source_version_at=at, source_version_revision="r2")
    carry_version_time(record, None if stored is None else _file("r2"))
    assert record.source_version_at is None and record.source_version_revision is None
    assert record.source_version_pending_at == MODIFIED


def test_a_listing_at_the_same_revision_keeps_the_settled_time() -> None:
    """A full listing marks every record it writes without a read; at an unchanged revision the stored time is still the
    content's own, so it stays and no read is owed."""
    for stored in (_file("r2", source_version_at=SAVED, source_version_revision="r2"), _file("r2", source_version_revision="r2")):
        record = _file("r2")
        mark_version_time_pending(record)
        carry_version_time(record, stored)
        assert (record.source_version_at, record.source_version_revision, record.source_version_pending_at) == (
            stored.source_version_at, "r2", None)


def test_a_listing_at_a_new_revision_owes_a_read() -> None:
    record = _file("r3")
    mark_version_time_pending(record)
    carry_version_time(record, _file("r2", source_version_at=SAVED, source_version_revision="r2"))
    assert record.source_version_at is None and record.source_version_pending_at == MODIFIED
