"""The repair of copies attached while the live schema could not take the owed markers (``modules/pipeline/owed_repair.py``)."""

from typing import Any

import pytest

from app.modules.pipeline.owed_repair import (
    RepairPlace,
    has_the_shape_of_an_unmarked_copy,
    repair_unmarked_copies,
)

ORG = "org-1"
REV = "rev-1"
VRID = "vr-1"


class _Places:
    def __init__(self) -> None:
        self.places: dict[str, RepairPlace] = {}
        self.saves = 0

    async def load(self, org_id: str) -> RepairPlace:
        return self.places.get(org_id, RepairPlace())

    async def save(self, org_id: str, place: RepairPlace) -> None:
        self.saves += 1
        self.places[org_id] = place


class _Graph:
    def __init__(self, *, accepts: bool = True, gate: bool = True) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.accepts = accepts
        self.gate = gate
        self.pages = 0
        self.after_keys: list[str] = []
        self.taxonomy: set[str] = set()  # records holding a taxonomy edge
        self.mentions: set[str] = set()  # records holding a named-entity mention
        self.probes = 0

    def has_owed_copy_schema_gate(self) -> bool:
        return self.gate

    def add(self, key: str, **fields: Any) -> None:  # noqa: ANN401
        self.rows[key] = {"id": key, "_key": key, "orgId": ORG, "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED", **fields}

    def window_copy(self, key: str) -> None:
        """A copy attached while the schema lacked the markers: COMPLETED, nothing owed, never stamped."""
        self.add(key, extractionStatus="COMPLETED")

    async def accepts_owed_copy_fields(self) -> bool:
        return self.accepts

    async def get_documents_paginated(self, collection: str, limit: int, filters: dict, sort_field: str, raise_on_error: bool, after_key: str) -> list[dict]:
        self.pages += 1
        self.after_keys.append(after_key)
        rows = [r for k, r in sorted(self.rows.items()) if k > after_key and all(r.get(f) == v for f, v in filters.items())]
        return [dict(r) for r in rows[:limit]]

    async def get_records_by_virtual_record_id(self, vrid: str, raise_on_error: bool = False) -> list[str]:
        return [k for k, r in self.rows.items() if r.get("virtualRecordId") == vrid]

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False) -> dict | None:
        row = self.rows.get(key)
        return dict(row) if row else None

    async def get_record_taxonomy_links(self, record_ids: list[str], include_departments: bool = False) -> list[dict]:
        self.probes += 1
        return [{"recordId": key} for key in record_ids if key in self.taxonomy]

    async def get_named_entity_mentions_from_records(self, org_id: str, record_ids: list[str]) -> list[dict]:
        return [{"recordId": key} for key in record_ids if key in self.mentions and self.rows[key]["orgId"] == org_id]

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        row = self.rows.get(key)
        if row is None or any(row.get(f) != v for f, v in expected.items()):
            return False
        row.update(updates)
        return True


async def _repair(graph: _Graph, places: _Places, **kwargs: Any) -> Any:  # noqa: ANN401
    kwargs.setdefault("seconds", 20.0)
    return await repair_unmarked_copies(graph, ORG, places, entities_owed=True, now_ms=1_000, **kwargs)  # type: ignore[arg-type]


def test_the_shape_is_a_completed_unstamped_classification_with_a_revision_and_nothing_owed() -> None:
    base = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "contentRev": REV, "virtualRecordId": VRID}
    assert has_the_shape_of_an_unmarked_copy(base)
    for change in ({"lastExtractionTimestamp": 5}, {"classifyOwed": True}, {"entitiesOwed": True}, {"contentRev": None}, {"virtualRecordId": None},
                   {"extractionStatus": "NOT_STARTED"}, {"indexingStatus": "QUEUED"}, {"isDeleted": True}):
        assert not has_the_shape_of_an_unmarked_copy({**base, **change}), change


@pytest.mark.asyncio
async def test_a_copy_attached_in_the_window_is_marked_once_the_schema_takes_the_fields_and_not_before() -> None:
    graph, places = _Graph(accepts=False), _Places()
    graph.add("twin", extractionStatus="QUEUED")  # indexed, its classification still to run
    graph.window_copy("copy")
    waiting = await _repair(graph, places)
    assert waiting.waiting_for_schema and graph.pages == 0, "nothing is read while the schema lacks the fields"
    assert "classifyOwed" not in graph.rows["copy"]

    graph.accepts = True  # the upgrade finished
    outcome = await _repair(graph, places)
    assert outcome.marked == 1 and outcome.done
    copy = graph.rows["copy"]
    assert (copy["classifyOwed"], copy["entitiesOwed"], copy["extractionStatus"]) == (True, True, "NOT_STARTED")
    assert copy["classifyOwedDueAt"] == copy["entitiesOwedDueAt"] > 1_000
    assert copy["indexingStatus"] == "COMPLETED", "the copy stays searchable throughout"
    assert "classifyOwed" not in graph.rows["twin"], "the twin is not marked"


@pytest.mark.asyncio
async def test_a_second_pass_marks_nothing_and_reads_nothing() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    graph.window_copy("copy")
    assert (await _repair(graph, places)).marked == 1
    pages = graph.pages
    again = await _repair(graph, places)
    assert (again.marked, again.done, graph.pages) == (0, True, pages), "the pass is finished for good"
    places.places.clear()  # a lost place: it starts over, and a marked copy no longer has the shape
    assert (await _repair(graph, places)).marked == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "twin",
    [{"extractionStatus": "QUEUED"}, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 7},
     {"indexingStatus": "IN_PROGRESS", "extractionStatus": "NOT_STARTED"}, {"extractionStatus": "NOT_STARTED", "extractionDeferred": True}],
    ids=["queued", "finished", "indexing", "deferred"],
)
async def test_a_copy_is_marked_beside_a_sibling_that_has_an_enrichment_to_give(twin: dict[str, Any]) -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", **twin)
    graph.window_copy("copy")
    assert (await _repair(graph, places)).marked == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "others",
    [{}, {"twin": {"contentRev": "rev-other", "extractionStatus": "QUEUED"}}, {"twin": {"orgId": "other", "extractionStatus": "QUEUED"}},
     {"twin": {"extractionStatus": "COMPLETED"}}, {"twin": {"extractionStatus": "QUEUED", "classifyOwed": True}},
     {"twin": {"extractionStatus": "SKIPPED"}}, {"twin": {"extractionStatus": "FAILED"}}],
    ids=["no-sibling", "other-revision", "other-org", "unstamped-completed-is-a-copy-too", "owing-sibling", "skipped-sibling",
         "failed-sibling"],
)
async def test_a_record_with_nothing_to_take_from_is_left_alone(others: dict[str, dict[str, Any]]) -> None:
    graph, places = _Graph(), _Places()
    graph.window_copy("copy")
    for key, fields in others.items():
        graph.add(key, **fields)
    outcome = await _repair(graph, places)
    assert "classifyOwed" not in graph.rows["copy"], outcome
    assert graph.rows["copy"]["extractionStatus"] == "COMPLETED", "an original that finished without a stamp is never made to wait"


@pytest.mark.asyncio
async def test_copies_of_one_content_are_marked_together_so_none_settles_from_another() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="IN_PROGRESS", indexingStatus="COMPLETED")
    for key in ("copy-a", "copy-b", "copy-c"):
        graph.window_copy(key)
    outcome = await _repair(graph, places, page=1)
    assert sorted(k for k, r in graph.rows.items() if r.get("classifyOwed")) == ["copy-a", "copy-b", "copy-c"]
    assert outcome.marked == 3


@pytest.mark.asyncio
async def test_the_pass_is_resumable_and_bounded_by_its_time() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    for index in range(7):
        graph.window_copy(f"copy-{index}")
    ticks = iter(range(1000))
    passes = []
    for _ in range(20):
        outcome = await _repair(graph, places, page=2, seconds=0.0, monotonic=lambda: float(next(ticks)))
        passes.append(outcome)
        if outcome.done:
            break
    assert passes[-1].done and len(passes) > 1, "a pass with no time left reads one page and stops"
    assert all(p.scanned <= 4 for p in passes), "and no pass reads more than the page it started"
    assert sorted(k for k, r in graph.rows.items() if r.get("classifyOwed")) == [f"copy-{i}" for i in range(7)]
    assert places.places[ORG].done


@pytest.mark.asyncio
async def test_a_copy_that_changed_since_it_was_read_is_not_overwritten() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    graph.window_copy("copy")
    real = graph.update_node_fields_if_match

    async def raced(key: str, collection: str, updates: dict, expected: dict) -> bool:
        graph.rows[key]["lastExtractionTimestamp"] = 9  # its settle stamped it first
        return await real(key, collection, updates, expected)

    graph.update_node_fields_if_match = raced  # type: ignore[method-assign]
    assert (await _repair(graph, places)).marked == 0
    assert "classifyOwed" not in graph.rows["copy"]


@pytest.mark.asyncio
async def test_a_copy_of_a_twin_deferred_to_first_use_owes_no_classification_as_the_attach_would_write_it() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="NOT_STARTED", extractionDeferred=True)
    graph.window_copy("copy")
    assert (await _repair(graph, places)).marked == 1
    copy = graph.rows["copy"]
    assert "classifyOwed" not in copy and copy["extractionStatus"] == "NOT_STARTED", "its classification waits for first use, like the twin's"
    assert copy["entitiesOwed"] is True, "the entities it owes are still owed"


@pytest.mark.asyncio
async def test_a_store_whose_schema_cannot_refuse_the_fields_is_not_read() -> None:
    graph, places = _Graph(gate=False), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    graph.window_copy("copy")
    outcome = await _repair(graph, places)
    assert outcome.done and graph.pages == 0 and "classifyOwed" not in graph.rows["copy"] and places.saves == 0


@pytest.mark.asyncio
async def test_the_place_is_saved_after_each_page_and_the_next_pass_reads_from_it() -> None:
    graph, places = _Graph(), _Places()
    graph.add("a-twin", extractionStatus="QUEUED")
    for index in range(4):
        graph.window_copy(f"copy-{index}")
    await _repair(graph, places, page=2, seconds=0.0)
    saved = places.places[ORG]
    assert saved.after == "copy-1" and not saved.done, "the first page ended at the second key"
    await _repair(graph, places, page=2, seconds=0.0)
    assert graph.after_keys == ["", "copy-1"], "the next pass reads after the place the first one saved, not from the start"


@pytest.mark.asyncio
async def test_copies_of_one_content_that_look_alike_are_marked_in_one_step_whatever_page_they_are_on() -> None:
    """With a pass that reads one page and stops, the first look-alike's step marks the others too: none is left to settle from another."""
    graph, places = _Graph(), _Places()
    graph.add("z-twin", extractionStatus="IN_PROGRESS")
    for key in ("copy-a", "copy-b", "copy-c"):
        graph.window_copy(key)
    await _repair(graph, places, page=1, seconds=0.0)
    assert graph.pages == 1
    assert sorted(k for k, r in graph.rows.items() if r.get("classifyOwed")) == ["copy-a", "copy-b", "copy-c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", ["SKIPPED", "QUEUED", "FAILED"])
@pytest.mark.parametrize("edge", ["taxonomy", "mention"])
async def test_a_duplicate_promoted_by_an_earlier_release_that_holds_its_edges_is_left_untouched(sibling: str, edge: str) -> None:
    """Earlier releases promoted a duplicate COMPLETED without a stamp and copied the twin's edges onto it: it is classified, so the repair
    neither marks it (no status regression, no edge re-copy) nor lets a settle finalise it on a SKIPPED or FAILED sibling."""
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus=sibling)
    graph.window_copy("copy")
    (graph.taxonomy if edge == "taxonomy" else graph.mentions).add("copy")
    before = dict(graph.rows["copy"])
    outcome = await _repair(graph, places)
    assert outcome.marked == 0 and outcome.done
    assert graph.rows["copy"] == before


@pytest.mark.asyncio
async def test_a_look_alike_that_holds_its_edges_is_not_marked_with_the_copies_that_do_not() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    for key in ("copy-a", "copy-b", "copy-c"):
        graph.window_copy(key)
    graph.taxonomy.add("copy-b")
    outcome = await _repair(graph, places, page=1, seconds=0.0)
    assert sorted(k for k, r in graph.rows.items() if r.get("classifyOwed")) == ["copy-a", "copy-c"]
    assert outcome.marked == 2


@pytest.mark.asyncio
async def test_the_edges_of_a_page_are_probed_in_one_batch() -> None:
    graph, places = _Graph(), _Places()
    graph.add("twin", extractionStatus="QUEUED")
    for index in range(6):
        graph.window_copy(f"copy-{index}")
        graph.taxonomy.add(f"copy-{index}")
    await _repair(graph, places, page=10)
    assert graph.probes == 1, "one taxonomy read for the page's candidates, not one per row"
