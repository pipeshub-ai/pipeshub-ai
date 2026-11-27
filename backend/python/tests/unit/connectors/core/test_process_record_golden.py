"""TG-5: ``_process_record`` reproduces the golden table captured from the processor before its refactor.

The table is ``golden/process_record_golden.json``; ``tests/support/process_record_matrix.py`` builds the cases and the outcomes
(and regenerates the file, for a behaviour change that is meant). The negative controls prove the table notices a refactor that
drops a branch.
"""

from __future__ import annotations

import json

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from tests.support import process_record_matrix as matrix

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]


def _saved() -> dict:
    return json.loads(matrix.GOLDEN.read_text())


def test_the_table_covers_the_matrix_and_the_columns_are_the_ones_the_generator_writes() -> None:
    saved = _saved()
    assert saved["columns"] == [*matrix.COLUMNS, *matrix.OUTCOME]
    assert [tuple(row[: len(matrix.COLUMNS)]) for row in saved["rows"]] == matrix.cases()
    assert saved["meta"]["captured_from"]


async def _differing_rows() -> list[list]:
    saved = _saved()
    width = len(matrix.COLUMNS)
    fresh = [await matrix.outcome_of(tuple(row[:width])) for row in saved["rows"]]
    return [row for row, outcome in zip(saved["rows"], fresh, strict=True) if row[width:] != outcome]


async def test_process_record_reproduces_the_golden_table() -> None:
    assert await _differing_rows() == []


async def test_negative_control_a_save_that_never_keeps_the_stored_indexing_state_differs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DataSourceEntitiesProcessor, "_keeps_stored_indexing", classmethod(lambda *_a, **_k: False))
    assert len(await _differing_rows()) > 100


async def test_negative_control_a_restore_that_never_reindexes_differs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DataSourceEntitiesProcessor, "_reindexes_on_restore", staticmethod(lambda *_a, **_k: False))
    assert len(await _differing_rows()) > 10
