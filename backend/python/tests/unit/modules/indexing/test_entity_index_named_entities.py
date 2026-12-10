"""The entity index rebuild restores named-entity points, as it restores every
other projected entity, and sweeps the ones whose node is gone.

Without it a named entity's point returns after a "Clean up embeddings", a
model change or a collection dropped from outside only when a record that
mentions it is indexed again. The rebuild writes named-entity points only
while named-entity extraction is on, and turning it on runs the org pass
again so the points come back.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityType, EntityTypeCategory
from app.modules.indexing.entity_index_rebuild import (
    MAX_ATTEMPTS,
    ORG_PASS_VERSION,
    TAXONOMY_PAGE_SIZE,
    EntityIndexRebuilder,
    EntityIndexState,
    fingerprint_of,
)
from app.modules.indexing.entity_projection import project_taxonomy_nodes
from app.utils.logger import log_record_fields
from tests.support.entity_vector_db import recreate_lock_redis
from tests.support.log_capture import assert_text_free
from tests.unit.modules.indexing.test_entity_index_rebuild import (
    FP,
    NOW,
    ORG_MARKER,
    ORGS,
    FakeGraph,
    FakeLock,
    FakeStore,
    _done_org,
    _org,
    _point,
    _rebuilder,
    _run_until_idle,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

NAMED = CollectionNames.NAMED_ENTITIES.value
NAMED_MARKER = f"v{ORG_PASS_VERSION}n:{FP}"
PAGE = TAXONOMY_PAGE_SIZE * 2


@pytest.fixture(autouse=True)
def _recreate_lock() -> Iterator[None]:
    with recreate_lock_redis():
        yield


def _named_rebuilder(graph: FakeGraph, store: FakeStore, *, on: bool, page_size: int = PAGE) -> EntityIndexRebuilder:
    return _rebuilder(graph, store, page_size=page_size, named_entities_enabled=AsyncMock(return_value=on))


class _Graph(FakeGraph):
    """Records the refs of every membership read."""

    def __init__(self) -> None:
        super().__init__()
        self.membership_refs: list[dict[str, Any]] = []

    async def get_taxonomy_entity_membership(
        self, refs: list[dict[str, Any]], org_id: str, transaction: str | None = None,
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        self.membership_refs.extend(refs)
        return await super().get_taxonomy_entity_membership(refs, org_id, transaction)


def _named_world() -> _Graph:
    graph = _Graph()
    graph.sources[(NAMED, "org-1")] = [
        {"_key": "n-acme", "name": "Acme", "kind": "organization"},
        # Merged away: its mentions and its point belong to the survivor.
        {"_key": "n-old", "name": "Acme Holdings", "kind": "organization", "mergedInto": "n-acme"},
        # Personal data gets no point (VECTOR_KINDS).
        {"_key": "n-mail", "name": "ann@acme.example", "kind": "email"},
        {"_key": "n-ann", "name": "Ann Lee", "kind": "person"},
        # No live record mentions it any more.
        {"_key": "n-gone", "name": "Gone Ltd", "kind": "organization"},
    ]
    graph.membership[("named_entity", "n-acme")] = {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]}
    return graph


def _named(store: FakeStore) -> list:
    return [e for e in store.written() if e.entity_type is EntityType.NAMED_ENTITY]


def _named_pages(graph: FakeGraph) -> list[tuple]:
    return [call for call in graph.page_calls if call[0] == NAMED]


def _named_deletes(store: FakeStore) -> set[str]:
    return {i for org, kind, ids in store.deletes if kind == "named_entity" for i in ids}


async def test_the_org_pass_projects_named_entities_with_their_graph_membership() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True))

    # Named nodes are long-tailed, so their pages are full-size, not the taxonomy hub size.
    assert [call[3] for call in _named_pages(graph)] == [PAGE]
    (point,) = _named(store)
    assert (point.entity_id, point.name, point.kind, point.org_id) == ("n-acme", "Acme", "organization", "org-1")
    assert point.type_category is EntityTypeCategory.PREDEFINED
    assert point.connector_ids == ["c1", "c2"] and point.record_group_ids == ["g1"]
    # The graph is the source of membership: it replaces what the point holds.
    assert all(call["merge"] is False for call in store.upserts if any(
        e.entity_type is EntityType.NAMED_ENTITY for e in call["entities"]))
    assert ("org-1", "named_entity", ["n-gone"]) in store.deletes
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER


async def test_merged_and_personal_rows_lose_their_point_without_a_graph_read() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True))

    named_refs = {r["id"] for r in graph.membership_refs if r["type"] == "named_entity"}
    assert named_refs == {"n-acme", "n-gone"}
    assert ("org-1", "named_entity", ["n-ann", "n-mail", "n-old"]) in store.deletes


@pytest.mark.parametrize("dropped", [None, "n-old"], ids=["short-last-page", "full-last-page"])
async def test_the_named_phase_pages_on_and_ends_the_pass(dropped: str | None) -> None:
    """Five rows end on a short page; four end on a full one, then an empty one."""
    graph, store = _named_world(), FakeStore()
    graph.sources[(NAMED, "org-1")] = [r for r in graph.sources[(NAMED, "org-1")] if r["_key"] != dropped]
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True, page_size=2))

    assert [call[2] for call in _named_pages(graph)] == [None, "n-ann", "n-mail"]
    assert [e.entity_id for e in _named(store)] == ["n-acme"]
    assert _named_deletes(store) == {"n-ann", "n-gone", "n-mail", "n-old"} - {dropped}
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER


# A constant, so the traceback's source line names it and only the error's message carries its text.
_STORE_ERROR_TEXT = "vector store down: point acme-secret-name"


class _DeleteFails(FakeStore):
    async def delete_entities(self, org_id: str, entity_type: str, entity_ids: list[str]) -> None:
        if entity_type == "named_entity" and "n-old" in entity_ids:
            raise RuntimeError(_STORE_ERROR_TEXT)
        await super().delete_entities(org_id, entity_type, entity_ids)


async def test_a_page_whose_lease_lapsed_deletes_no_pointless_point() -> None:
    class _Lapsed(Exception):
        pass

    async def lapsed() -> None:
        raise _Lapsed

    graph, store = AsyncMock(), FakeStore()
    rows = [{"_key": "n-old", "name": "Acme Holdings", "kind": "organization", "mergedInto": "n-acme"}]

    with pytest.raises(_Lapsed):
        await project_taxonomy_nodes(
            graph=graph, store=store, org_id="org-1", collection=NAMED, rows=rows,
            logger=logging.getLogger("entity-index-test"), before_write=lapsed,
        )

    assert store.deletes == []
    graph.get_taxonomy_entity_membership.assert_not_awaited()


async def test_a_failed_delete_of_pointless_rows_is_a_failure_and_the_rest_is_still_projected(caplog) -> None:
    graph, store = _named_world(), _DeleteFails()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    with caplog.at_level(logging.DEBUG):
        await _run_until_idle(_named_rebuilder(graph, store, on=True))

    # One line per failed attempt, without the store's error text (it can echo payload values).
    failures = [r for r in caplog.records if r.getMessage() == "entity_projection.named_cleanup_failed"]
    fields = [log_record_fields(r) for r in failures]
    assert [(f.get("org_id"), f.get("count")) for f in fields] == [("org-1", 3)] * MAX_ATTEMPTS
    assert_text_free(failures, _STORE_ERROR_TEXT)

    assert {e.entity_id for e in _named(store)} == {"n-acme"}
    assert ("org-1", "named_entity", ["n-gone"]) in store.deletes
    org = graph.docs[ORGS]["org-1"]
    # Retried from the start, then recorded as done with the evidence kept.
    assert org[EntityIndexState.STATE] == NAMED_MARKER and org[EntityIndexState.EXHAUSTED] is True
    assert org[EntityIndexState.ATTEMPTS] == MAX_ATTEMPTS and org[EntityIndexState.FAILURES] == 3


async def test_turning_named_entities_on_runs_a_finished_org_pass_again_and_off_once_more() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()

    outcomes = await _run_until_idle(_named_rebuilder(graph, store, on=True))
    assert "taxonomy" in outcomes and _named_pages(graph)
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER
    assert await _named_rebuilder(graph, store, on=True).tick() == "idle"

    graph.page_calls.clear()
    outcomes = await _run_until_idle(_named_rebuilder(graph, store, on=False))
    assert "taxonomy" in outcomes and _named_pages(graph) == []
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER
    assert await _named_rebuilder(graph, store, on=False).tick() == "idle"


def _config(get_config: AsyncMock) -> AsyncMock:
    config = AsyncMock()
    config.get_config = get_config
    return config


def _default_reader_rebuilder(graph: FakeGraph, store: FakeStore, config: AsyncMock) -> EntityIndexRebuilder:
    """With no reader injected: the Labs flag, read through the config service."""
    return EntityIndexRebuilder(
        logger=logging.getLogger("entity-index-test"), graph_provider=graph, store=store, lock=FakeLock(),
        page_size=PAGE, config_service=config, now_ms=lambda: NOW, extra_swept_collections={},
    )


async def test_a_flag_read_that_fails_fails_the_tick_and_changes_no_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage of the settings store is not "off": reading it as off would
    change the marker and rerun every org pass."""
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()
    rebuilder = _default_reader_rebuilder(graph, store, _config(AsyncMock(side_effect=ConnectionError("kv down"))))

    with pytest.raises(ConnectionError):
        await rebuilder.tick()

    assert graph.updates == []
    assert graph.page_calls == []


async def test_by_default_the_labs_flag_turns_the_named_phase_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()
    flags = {"featureFlags": {"ENABLE_NAMED_ENTITY_EXTRACTION": True}}

    await _run_until_idle(_default_reader_rebuilder(graph, store, _config(AsyncMock(return_value=flags))))

    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER
    assert [e.entity_id for e in _named(store)] == ["n-acme"]


async def test_with_named_entities_off_the_rebuild_writes_no_named_entity_point() -> None:
    """Guard: holds on main too. A finished org stays finished and nothing reads the named-entity nodes."""
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=False, page_size=10))
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER
    assert await _named_rebuilder(graph, store, on=False, page_size=10).tick() == "idle"

    assert NAMED not in [call[0] for call in graph.page_calls]
    assert _named(store) == []


def test_the_named_marker_keeps_its_fingerprint() -> None:
    assert fingerprint_of(f"v{ORG_PASS_VERSION}n@s3fa9c21b7d0:{FP}") == FP
    assert fingerprint_of(NAMED_MARKER) == FP


async def test_the_sweep_removes_named_entity_points_whose_node_is_gone_merged_or_another_orgs() -> None:
    """Whatever the flag: removing a point never shows anyone anything."""
    graph, store = FakeGraph(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
    graph.nodes[NAMED] = {
        "n-live": {"orgId": "org-1"},
        "n-merged": {"orgId": "org-1", "mergedInto": "n-live"},
        "n-other": {"orgId": "org-2"},
    }
    store.points = [_point("named_entity", k) for k in ("n-live", "n-merged", "n-other", "n-gone")]

    assert await _named_rebuilder(graph, store, on=False).tick() == "sweep"

    assert "named_entity" in store.page_calls[0][1]
    assert store.deletes == [("org-1", "named_entity", ["n-gone", "n-merged", "n-other"])]
