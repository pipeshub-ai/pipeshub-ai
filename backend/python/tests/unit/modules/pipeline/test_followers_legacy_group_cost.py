"""A legacy duplicate group is read once per pass, not once per copy, while a sibling is still pending."""

import logging
from typing import Any

import pytest

from app.modules.pipeline.followers import (
    FollowerEnrichment,
    FollowerSweep,
    RepresentativePicker,
)
from app.services.graph_db.interface.graph_db_provider import OWED_FIELDS
from tests.unit.modules.pipeline.fakes import Clock, InMemoryStageStateStore

ORG, VRID, REV = "org-1", "vr-1", "rev-a"
LOG = logging.getLogger("legacy-group-cost")


class _Redriver:
    async def has_seen_revision(self, vrid: str, rev: str) -> bool:
        return False

    async def redrive_for_followers(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a revision the runtime never recorded has nothing to redrive")


class _Graph:
    """The records of one virtual record, counting what a pass reads."""

    def __init__(self, copies: int, twin: dict[str, Any]) -> None:
        self.rows: dict[str, dict[str, Any]] = {"twin": {"id": "twin", "orgId": ORG, "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED", **twin}}
        for index in range(copies):
            row: dict[str, Any] = {"id": f"copy-{index:04d}", "orgId": ORG, "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED", "extractionStatus": "NOT_STARTED"}
            for marker, due in OWED_FIELDS.values():
                row[marker], row[due] = True, 1
            self.rows[row["id"]] = row
        self.document_reads = 0
        self.key_reads = 0
        self.edge_reads = 0

    async def owed_copies_due(self, org_id: str, stage: str, due_ms: int, after: object, limit: int) -> list[dict[str, Any]]:
        marker, due = OWED_FIELDS[stage]
        return [dict(r) for k, r in sorted(self.rows.items()) if r.get(marker) and r.get(due, 10**15) <= due_ms][:limit]

    async def get_records_by_virtual_record_id(self, vrid: str, raise_on_error: bool = False) -> list[str]:
        self.key_reads += 1
        return [k for k, r in self.rows.items() if r.get("virtualRecordId") == vrid]

    async def get_document(self, key: str, collection: str, **_: object) -> dict[str, Any] | None:
        self.document_reads += 1
        row = self.rows.get(key)
        return dict(row) if row else None

    async def get_record_taxonomy_links(self, record_ids: list[str], **_: object) -> list[dict[str, Any]]:
        self.edge_reads += 1
        return []

    async def get_named_entities_for_record(self, record_id: str) -> list[dict[str, Any]]:
        self.edge_reads += 1
        return []

    async def set_owed_due_time(self, record_id: str, rev: str, stage: str, due: int | None, **_: object) -> bool:
        row = self.rows.get(record_id)
        if row is None:
            return False
        row[OWED_FIELDS[stage][1]] = due
        return True

    async def settle_owed_copy(self, record_id: str, rev: str, stage: str, fields: dict[str, Any], **_: object) -> bool:
        return True

    async def copy_document_relationships(self, *args: object, **kwargs: object) -> bool:
        return True


def _sweep(graph: _Graph) -> FollowerSweep:
    clock = Clock()
    states = InMemoryStageStateStore(clock)
    enrichment = FollowerEnrichment(graph, states, lambda _job: None, logger=LOG, clock_ms=lambda: 1_000)  # type: ignore[arg-type]
    return FollowerSweep(graph, states, enrichment, _Redriver(), RepresentativePicker(), logger=LOG, clock_ms=lambda: 1_000, page=10_000)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("copies", [40, 160])
async def test_a_pass_over_a_group_with_a_pending_sibling_reads_the_group_once_per_stage(copies: int) -> None:
    graph = _Graph(copies, {"extractionStatus": "QUEUED"})  # the twin's classification is still to run, so nothing settles
    visits = await _sweep(graph).run_org(ORG)
    assert visits == 2 * copies, "every copy is visited for each of its two stages"
    group = copies + 1
    assert graph.key_reads == 2, "the keys of the group are read once per stage"
    assert graph.document_reads == 2 * group, f"each document once per stage: {graph.document_reads} reads for {copies} copies"


@pytest.mark.asyncio
async def test_the_enrichment_edges_of_an_unstamped_sibling_are_asked_for_once_for_the_group() -> None:
    graph = _Graph(30, {"extractionStatus": "COMPLETED"})  # unstamped, COMPLETED: a source only if it holds edges
    await _sweep(graph).run_org(ORG)
    assert graph.edge_reads == 2 * 2, "the twin's taxonomy and mention edges are read once per stage, not once per copy"


@pytest.mark.asyncio
async def test_a_sibling_that_moves_after_the_group_read_does_not_finalise_the_copies_on_its_old_outcome() -> None:
    """A SKIPPED twin that is classified while a pass runs: the group snapshot still says SKIPPED, the copies must stay owed."""
    graph = _Graph(5, {"extractionStatus": "SKIPPED", "reason": "nothing_to_classify"})
    settled: list[str] = []

    async def settle_owed_copy(record_id: str, rev: str, stage: str, fields: dict[str, Any], **_: object) -> bool:
        settled.append(record_id)
        return True

    graph.settle_owed_copy = settle_owed_copy  # type: ignore[method-assign]
    sweep = _sweep(graph)
    real = sweep._enrichment.read_legacy_group

    async def read_then_move(vrid: str):  # noqa: ANN202
        group = await real(vrid)
        graph.rows["twin"].update({"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 9, "reason": None})
        return group

    sweep._enrichment.read_legacy_group = read_then_move  # type: ignore[method-assign]
    await sweep.run_org(ORG)
    assert settled == [], "copies were finalised SKIPPED from a snapshot the twin had moved past"
    assert all(r.get("classifyOwed") for k, r in graph.rows.items() if k != "twin")
