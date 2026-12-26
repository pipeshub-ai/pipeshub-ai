"""The seeded schedules every store's writer runs (``tests.integration.record_index.random_schedules``) pass a writer that
keeps the contract and catch one that does not."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.modules.record_index.memory_writer import InMemoryIndexWriter
from tests.integration.record_index import random_schedules
from tests.integration.record_index.random_schedules import run_random_schedules

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.services.vector_db.record_index import (
        FencedWriteOutcome,
        IndexDocumentV2,
        InsertScope,
    )

SEEDS = range(20)


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random_schedules, "RETRY_PAUSE_S", 0)


async def _write_scope(writer: InMemoryIndexWriter, org_id: str, record_ids: Sequence[str], payload: Mapping[str, Any]) -> None:
    writer.write_scope(org_id, record_ids, payload)


class _SkipsAWrite(InMemoryIndexWriter):
    """Leaves out the first ``skips`` writes of each record at a high revision, and answers them as ``says`` (or not at all)."""

    def __init__(self, says: str | None, *, skips: int) -> None:
        super().__init__()
        self.says, self.skips = says, skips
        self.skipped: dict[tuple[str, str], int] = {}

    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], *, insert_scope: InsertScope,
                                       repair: bool = False) -> FencedWriteOutcome:
        left_out: set[str] = set()
        for d in docs:
            key = (d.org_id, d.record_id)
            if d.attributes["attrRev"] >= 25 and self.skipped.get(key, 0) < self.skips:
                self.skipped[key] = self.skipped.get(key, 0) + 1
                left_out.add(d.record_id)
        out = await super().upsert_attributes_fenced([d for d in docs if d.record_id not in left_out],
                                                     insert_scope=insert_scope, repair=repair)
        if self.says is not None:
            getattr(out, self.says).update(left_out)
        return out


@pytest.mark.parametrize("tries", [1, 3])
async def test_a_writer_that_keeps_the_contract_passes(tries: int) -> None:
    assert await run_random_schedules(InMemoryIndexWriter(), _write_scope, seeds=SEEDS, tries=tries) == []


@pytest.mark.parametrize("says", ["written", "superseded"])
async def test_a_writer_that_loses_a_write_is_caught_however_often_a_schedule_may_try(says: str) -> None:
    found = await run_random_schedules(_SkipsAWrite(says, skips=1), _write_scope, seeds=SEEDS, tries=20)
    assert any("at rev" in v for v in found)
    assert any("a replay wrote" in v for v in found)
    assert not any("unproven" in v for v in found)


async def test_a_write_answered_unproven_is_written_again() -> None:
    writer = _SkipsAWrite("unproven", skips=2)
    assert await run_random_schedules(writer, _write_scope, seeds=SEEDS, tries=3) == []
    assert writer.skipped


@pytest.mark.parametrize("tries", [1, 2])
async def test_a_write_still_unproven_after_the_last_try_is_a_violation(tries: int) -> None:
    found = await run_random_schedules(_SkipsAWrite("unproven", skips=2), _write_scope, seeds=SEEDS, tries=tries)
    assert any(f"unproven ids after try {tries}" in v for v in found)


async def test_an_id_no_outcome_names_is_a_violation() -> None:
    found = await run_random_schedules(_SkipsAWrite(None, skips=1), _write_scope, seeds=SEEDS, tries=20)
    assert any("not a partition" in v for v in found)
