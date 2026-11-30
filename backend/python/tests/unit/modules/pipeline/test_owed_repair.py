"""The repair of copies attached while the live schema could not take the owed markers (``modules/pipeline/owed_repair.py``)."""

from typing import Any

import pytest

from app.modules.pipeline.owed_repair import (
    RepairBudget,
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
    [{"extractionStatus": "QUEUED"}, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 7}, {"extractionStatus": "SKIPPED"},
     {"extractionStatus": "FAILED"}, {"indexingStatus": "IN_PROGRESS", "extractionStatus": "NOT_STARTED"},
     {"extractionStatus": "NOT_STARTED", "extractionDeferred": True}],
    ids=["queued", "finished", "skipped", "failed", "indexing", "deferred"],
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
     {"twin": {"extractionStatus": "COMPLETED"}}, {"twin": {"extractionStatus": "QUEUED", "classifyOwed": True}}],
    ids=["no-sibling", "other-revision", "other-org", "unstamped-completed-is-a-copy-too", "owing-sibling"],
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
async def test_the_pass_budget_is_shared_by_the_organisations_read_longest_ago_first_and_the_finished_ones_are_left_out() -> None:
    places = _Places()
    places.places = {"org-a": RepairPlace(walked_at=30), "org-b": RepairPlace(walked_at=10), "org-c": RepairPlace(done=True), "org-d": RepairPlace(walked_at=20)}
    budget = await RepairBudget.plan(places, ["org-a", "org-b", "org-c", "org-d"], total_seconds=9.0)  # type: ignore[arg-type]
    assert budget.queue == ["org-b", "org-d", "org-a"]
    assert budget.next_slice("org-c") is None
    first = budget.next_slice("org-b")
    assert first == pytest.approx(3.0)
    budget.spent(1.0)  # it spent a third of its slice: the rest goes to the others
    assert budget.next_slice("org-d") == pytest.approx(4.0)
    budget.spent(8.0)  # the share is spent
    assert budget.next_slice("org-a") is None, "an organisation that finds the share spent is left to the next pass, where it goes first"
    assert budget.queue == ["org-a"]


@pytest.mark.asyncio
async def test_the_first_organisation_always_gets_its_page_even_when_the_share_is_nothing() -> None:
    budget = RepairBudget(0.0, ["org-a", "org-b"])
    assert budget.next_slice("org-a") == 0.0, "a slice of no time still reads one page"
    budget.spent(0.2)
    assert budget.next_slice("org-b") is None


@pytest.mark.asyncio
async def test_the_places_of_organisations_that_are_gone_are_deleted_and_nothing_is_deleted_for_an_empty_list() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.pipeline.owed_repair import ConfigPlaceStore

    config = MagicMock()
    config.list_keys_in_directory = AsyncMock(return_value=[ConfigPlaceStore.PREFIX + "org-a", ConfigPlaceStore.PREFIX + "org-gone"])
    config.delete_config = AsyncMock(return_value=True)
    store = ConfigPlaceStore(config, MagicMock())
    assert await store.forget_organisations_not_in({"org-a"}) == 1
    config.delete_config.assert_awaited_once_with(ConfigPlaceStore.PREFIX + "org-gone")
    config.delete_config.reset_mock()
    assert await store.forget_organisations_not_in(set()) == 0
    config.delete_config.assert_not_awaited()
    config.list_keys_in_directory = AsyncMock(side_effect=ConnectionError("down"))
    assert await store.forget_organisations_not_in({"org-a"}) == 0


@pytest.mark.asyncio
async def test_a_pass_that_stops_mid_organisation_records_when_it_read() -> None:
    """The rotation of the pass budget orders the organisations by when they were last read, so a mid-pass save carries the time."""
    graph, places = _Graph(), _Places()
    graph.add("a-twin", extractionStatus="QUEUED")
    for index in range(4):
        graph.window_copy(f"copy-{index}")
    await repair_unmarked_copies(graph, ORG, places, entities_owed=False, now_ms=1_234, seconds=0.0, page=2)  # type: ignore[arg-type]
    saved = places.places[ORG]
    assert not saved.done and saved.walked_at == 1_234
    assert RepairPlace.from_json(saved.to_json()).walked_at == 1_234, "and it survives the store"

