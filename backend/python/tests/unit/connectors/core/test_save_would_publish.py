"""``save_would_publish`` answers what the pre-refactor ``_process_record`` did, on the golden table.

The expected answer comes from ``golden/process_record_golden.json`` (captured before the refactor), never from the function under
test or the refactored processor, so the check cannot agree with itself. The negative controls prove it notices a function that
drops the restore branch, one that keeps no stored state, and the status list a first design used (new, changed, NOT_STARTED/PAUSED).
"""

from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest

from app.config.constants.arangodb import DeleteSource, ProgressStatus
from app.connectors.core.base.content_cache.types import StoredRow
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as dsep,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    save_would_publish,
)
from app.utils.user_errors import INDEXING_STOPPED
from tests.support import process_record_matrix as matrix

WIDTH = len(matrix.COLUMNS)
OUT = {name: WIDTH + i for i, name in enumerate(matrix.OUTCOME)}


def _rows() -> list[list]:
    return json.loads(matrix.GOLDEN.read_text())["rows"]


def _incoming(row: list) -> object:
    kind, revision, file_type, status, placeholder, origin, *_ = row[:WIDTH]
    return matrix._incoming(kind, revision, file_type, status, placeholder, origin)


def _stored_row(row: list) -> StoredRow | None:
    kind, *_, stored_status, stored_placeholder, trash = row[:WIDTH]
    if stored_status is None:
        return None
    rec = matrix._stored(kind, stored_status, stored_placeholder, trash)
    return StoredRow(
        record_id=rec.id, path=b"x", sha=rec.external_revision_id, status=rec.indexing_status, placeholder=rec.is_placeholder,
        trashed=bool(rec.is_deleted), delete_source=getattr(rec.delete_source, "value", None), origin=rec.origin.value,
        revision=rec.external_revision_id, mime=rec.mime_type, name=rec.record_name,
    )


def _expected(row: list) -> bool:
    # a refused save (never written) publishes nothing; one that raised cannot be asked about
    assert row[OUT["written"]] != "raises"
    return bool(row[OUT["written"]] and row[OUT["event"]])


def _wrong_rows(answer) -> list[list]:
    return [
        row for row in _rows()
        if answer(_incoming(row), _stored_row(row), publishes_event=row[matrix.COLUMNS.index("publishes")]) != _expected(row)
    ]


def test_it_answers_every_golden_row() -> None:
    assert _wrong_rows(save_would_publish) == []


def test_it_covers_the_cases_the_status_list_missed() -> None:
    """Rows the golden table holds for the cases of review re-enabled indexing, a trashed restore, a file type change."""
    rows = _rows()
    c = matrix.COLUMNS.index
    reenabled = [
        r for r in rows
        if r[c("stored_status")] == ProgressStatus.AUTO_INDEX_OFF.value and r[c("trash")] == "none"
        and r[c("revision")] == "same" and r[c("file_type")] == "same" and r[c("incoming_status")] == ProgressStatus.QUEUED.value
        and not r[c("incoming_placeholder")] and r[c("origin")] == "CONNECTOR" and r[c("kind")] == "file"
        and not r[c("stored_placeholder")]
        and r[c("publishes")]  # a write that publishes no event keeps the stored state
    ]
    restores = [r for r in rows if r[c("trash")] == "CONNECTOR" and r[c("publishes")] and _expected(r)]
    retyped = [
        r for r in rows
        if r[c("file_type")] != "same" and r[c("revision")] == "same" and r[c("trash")] == "none"
        and r[c("stored_status")] == ProgressStatus.COMPLETED.value and not r[c("incoming_placeholder")] and _expected(r)
    ]
    assert reenabled and all(_expected(r) for r in reenabled)
    assert restores and retyped


def test_it_never_changes_the_incoming_record() -> None:
    for row in random.Random(20261127).sample(_rows(), 300):
        incoming = _incoming(row)
        before = incoming.model_dump()
        save_would_publish(incoming, _stored_row(row), publishes_event=row[matrix.COLUMNS.index("publishes")])
        assert incoming.model_dump() == before


@pytest.mark.parametrize("seed", [20261127, 7, 90210])
def test_it_matches_the_refactored_processor_on_random_pairs(seed: int) -> None:
    """The processor reads the typed stored ``Record``, the function a ``StoredRow``; they must agree at fresh seeds."""
    import asyncio

    rng = random.Random(seed)

    async def check() -> list[list]:
        bad = []
        for row in rng.sample(_rows(), 250):
            outcome = await matrix.outcome_of(tuple(row[:WIDTH]))
            published = bool(outcome[0] and outcome[2])
            got = save_would_publish(_incoming(row), _stored_row(row), publishes_event=row[matrix.COLUMNS.index("publishes")])
            if got != published:
                bad.append(row)
        return bad

    assert asyncio.run(check()) == []


def test_negative_control_a_function_without_the_restore_branch_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DataSourceEntitiesProcessor, "_trash_outcome", classmethod(lambda *_a, **_k: None))
    assert len(_wrong_rows(save_would_publish)) > 10


def test_negative_control_a_function_that_never_keeps_stored_state_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DataSourceEntitiesProcessor, "_keeps_stored_indexing", classmethod(lambda *_a, **_k: False))
    assert len(_wrong_rows(save_would_publish)) > 50


def test_negative_control_the_status_list_rule_fails_on_reenable_and_restore() -> None:
    """The first design: publish when new, changed, or stored NOT_STARTED/PAUSED. It misses re-enabled indexing and restores."""

    def status_list(incoming, stored, *, publishes_event) -> bool:
        if stored is None:
            return True
        return incoming.external_revision_id != stored.revision or stored.status in {
            ProgressStatus.NOT_STARTED.value, ProgressStatus.PAUSED.value,
        }

    wrong = _wrong_rows(status_list)
    c = matrix.COLUMNS.index
    assert any(r[c("stored_status")] == ProgressStatus.AUTO_INDEX_OFF.value and r[c("trash")] == "none" for r in wrong)
    assert any(r[c("trash")] == "CONNECTOR" for r in wrong)


def test_a_stored_row_with_an_unknown_delete_source_is_not_restored() -> None:
    row = next(r for r in _rows() if r[matrix.COLUMNS.index("trash")] == "CONNECTOR" and _expected(r))
    stored = _stored_row(row)
    assert save_would_publish(_incoming(row), stored) is True
    from dataclasses import replace

    for source in ("USER", "SYSTEM", "garbage", None):
        assert save_would_publish(_incoming(row), replace(stored, delete_source=source)) is False
    assert DeleteSource.CONNECTOR.value == "CONNECTOR" and dsep.save_would_publish is save_would_publish


def test_an_unchanged_file_stopped_by_hand_is_not_fetched_again() -> None:
    """The listing carries the reason through the index, so the answer is the one the save gives."""
    incoming, stopped = _stopped_pair(INDEXING_STOPPED)
    assert save_would_publish(incoming, stopped) is False
    assert save_would_publish(*_stopped_pair(None)) is True


def _stopped_pair(reason: str | None) -> tuple[object, StoredRow]:
    c = matrix.COLUMNS.index
    row = next(
        r for r in _rows()
        if r[c("stored_status")] == ProgressStatus.AUTO_INDEX_OFF.value and r[c("trash")] == "none" and r[c("revision")] == "same"
        and r[c("file_type")] == "same" and r[c("incoming_status")] == ProgressStatus.QUEUED.value and _expected(r)
    )
    return _incoming(row), replace(_stored_row(row), reason=reason)
