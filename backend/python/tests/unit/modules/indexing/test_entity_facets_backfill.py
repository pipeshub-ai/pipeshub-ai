"""The entity index's facet backfill: once a connector's projection is done,
its record and record group points get their facets (``recordType``,
``itemType`` from the Ticket node, ``groupType``) by payload-only writes, page
by page and resumable, and the app is marked complete only at the end; until
then entity search does not filter on them. The projection itself writes the
facets too."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.indexing.entity_facets import (
    ENTITY_FACETS_MARKER,
    EntityFacetsState,
    facets_complete,
)
from app.modules.indexing.entity_index_rebuild import MAX_TICK_ERRORS, EntityIndexState
from tests.unit.modules.indexing.test_entity_index_rebuild import (
    APPS,
    GROUPS,
    MARKER,
    RECORDS,
    FakeGraph,
    FakeLock,
    FakeStore,
    _app,
    _done_org,
    _rebuilder,
    _rec,
    _run_until_idle,
)

if TYPE_CHECKING:
    from typing import Any

TICKETS = CollectionNames.TICKETS.value


def _projected_app(**extra: object) -> dict[str, Any]:
    return _app(**{EntityIndexState.STATE: MARKER, EntityIndexState.TARGET: MARKER, **extra})


def _world() -> FakeGraph:
    graph = FakeGraph()
    graph.docs["organizations"]["org-1"] = _done_org()
    graph.sources[(GROUPS, "app-1")] = [
        {"_key": "g1", "name": "KEEL", "orgId": "org-1", "groupType": "PROJECT"},
        {"_key": "g2", "name": "Drive", "orgId": "org-1", "groupType": "DRIVE"},
        {"_key": "g3", "name": "Untyped", "orgId": "org-1"},
    ]
    graph.sources[(RECORDS, "app-1")] = [
        {**_rec("r1"), "recordType": "PROJECT"},
        {**_rec("r2"), "recordType": "TICKET"},
        {**_rec("r3"), "recordType": "TICKET"},
        {**_rec("r4"), "recordType": "FILE"},
    ]
    graph.nodes[TICKETS] = {"r2": {"type": "Epic"}, "r3": {"type": "STORY"}}
    return graph


def _facets(store: FakeStore) -> dict[tuple[str, str], dict[str, str]]:
    return {(t, i): f for _, t, by_id in store.facet_writes for i, f in by_id.items()}


class TestBackfill:
    async def test_every_point_gets_its_facets_and_the_app_is_marked_complete(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app()

        outcomes = await _run_until_idle(_rebuilder(graph, store, page_size=2))

        assert "facets" in outcomes and "connector" not in outcomes
        assert _facets(store) == {
            ("record_group", "g1"): {"groupType": "PROJECT"},
            ("record_group", "g2"): {"groupType": "DRIVE"},
            ("record", "r1"): {"recordType": "PROJECT"},
            ("record", "r2"): {"recordType": "TICKET", "itemType": "EPIC"},
            ("record", "r3"): {"recordType": "TICKET", "itemType": "STORY"},
            ("record", "r4"): {"recordType": "FILE"},
        }
        assert store.upserts == []  # payload only: nothing embedded
        app = graph.docs[APPS]["app-1"]
        assert app[EntityFacetsState.STATE] == ENTITY_FACETS_MARKER
        assert facets_complete(app)

    async def test_it_waits_for_the_projection(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        rebuilder = _rebuilder(graph, store, page_size=10)

        assert await rebuilder.tick() == "connector"
        assert store.facet_writes == []

    async def test_it_resumes_from_its_cursor_and_is_incomplete_until_the_last_page(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app()
        rebuilder = _rebuilder(graph, store, page_size=2)

        for _ in range(3):  # groups g1-g2, groups g3, records r1-r2
            assert await rebuilder.tick() == "facets"
        app = graph.docs[APPS]["app-1"]
        assert (app[EntityFacetsState.PHASE], app[EntityFacetsState.AFTER_KEY]) == (RECORDS, "r2")
        assert not facets_complete(app)

        # Another leader picks the pass up where the cursor stands.
        await _rebuilder(graph, store, page_size=2).tick()
        assert graph.page_calls[-1][:3] == (RECORDS, "app-1", "r2")
        await _rebuilder(graph, store, page_size=2).tick()
        assert facets_complete(graph.docs[APPS]["app-1"])
        assert [c[2] for c in graph.page_calls if c[0] == RECORDS] == [None, "r2", "r4"]

    async def test_a_failed_page_keeps_the_cursor_and_is_retried(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app()
        store.facet_error = RuntimeError("vector db down")

        with pytest.raises(RuntimeError):
            await _rebuilder(graph, store).tick()
        app = graph.docs[APPS]["app-1"]
        assert app[EntityFacetsState.ERRORS] == 1 and not facets_complete(app)
        assert app.get(EntityFacetsState.AFTER_KEY) is None

        store.facet_error = None
        await _run_until_idle(_rebuilder(graph, store))
        assert facets_complete(graph.docs[APPS]["app-1"])

    async def test_an_app_that_keeps_failing_is_given_up_and_never_counts_complete(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app(**{EntityFacetsState.ERRORS: MAX_TICK_ERRORS - 1})
        store.facet_error = RuntimeError("vector db down")

        with pytest.raises(RuntimeError):
            await _rebuilder(graph, store).tick()

        app = graph.docs[APPS]["app-1"]
        assert app[EntityFacetsState.EXHAUSTED] is True
        assert not facets_complete(app)
        assert await _rebuilder(graph, store).tick() != "facets"  # no longer picked

    async def test_a_lost_lease_records_nothing(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app()

        await _rebuilder(graph, store, FakeLock(keep=False)).tick()

        assert graph.updates == []

    async def test_an_unreadable_ticket_fails_the_page_rather_than_dropping_its_type(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _projected_app(**{EntityFacetsState.PHASE: RECORDS})
        graph.lookup_error = RuntimeError("graph down")

        with pytest.raises(RuntimeError):
            await _rebuilder(graph, store).tick()
        assert store.facet_writes == []


class TestProjectionWritesFacets:
    async def test_the_projection_writes_record_item_and_group_types(self) -> None:
        graph, store = _world(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()

        await _run_until_idle(_rebuilder(graph, store, page_size=10))

        written = {e.entity_id: e.facets for e in store.written()}
        assert written["g1"] == {"groupType": "PROJECT"}
        assert written["r2"] == {"recordType": "TICKET", "itemType": "EPIC"}
        assert written["r4"] == {"recordType": "FILE"}
        assert "g3" in written and written["g3"] == {}


class TestCompletion:
    @pytest.mark.parametrize(("doc", "done"), [
        (None, False),
        ({}, False),
        ({EntityFacetsState.STATE: "f0"}, False),
        ({EntityFacetsState.STATE: ENTITY_FACETS_MARKER}, True),
        ({EntityFacetsState.STATE: ENTITY_FACETS_MARKER, EntityFacetsState.EXHAUSTED: True}, False),
    ])
    def test_only_a_finished_backfill_counts(self, doc: dict | None, done: bool) -> None:
        assert facets_complete(doc) is done
