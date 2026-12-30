"""The entity index rebuild: projects the graph into the entities collection,
one page per tick, resumable, leader-only, and sweeps stale points.

Fakes stand in for the graph provider, the entity store and the leader lock,
so each test pins one rule of the loop. The provider queries themselves are
covered in ``tests/unit/services/graph_db/test_entity_index_queries.py`` and
against real servers in ``tests/integration/graph_db``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityType
from app.modules.indexing import entity_index_rebuild as mod
from app.modules.indexing.entity_facets import ENTITY_FACETS_MARKER, EntityFacetsState
from app.modules.indexing.entity_index_rebuild import (
    ENTITY_INDEX_TAXONOMY_SOURCES,
    ENTITY_INDEX_VERSION,
    MAX_ATTEMPTS,
    MAX_TICK_ERRORS,
    ORG_PASS_VERSION,
    TAXONOMY_PAGE_SIZE,
    EntityIndexRebuilder,
    EntityIndexState,
    entity_index_marker,
    fingerprint_of,
)
from app.modules.transformers.entity_vectorstore import (
    EntityPointRef,
    EntityWriteOutcome,
)
from app.services.model_identity.call_context import ModelCallContext, peek_call_context
from app.services.model_identity.principal import PrincipalKind
from app.services.model_identity.workload import Workload
from tests.support.entity_vector_db import recreate_lock_redis
from tests.support.graph_read_errors import CONTENT, GRAPH_KEY, HOST, unmarked
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

if TYPE_CHECKING:
    from collections.abc import Iterator

@pytest.fixture(autouse=True)
def _recreate_lock() -> Iterator[None]:
    with recreate_lock_redis():
        yield


APPS = CollectionNames.APPS.value
ORGS = CollectionNames.ORGS.value
RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
TOPICS = CollectionNames.TOPICS.value
CATEGORIES = CollectionNames.CATEGORIES.value
DEPARTMENTS = CollectionNames.DEPARTMENTS.value
SUB2 = CollectionNames.SUBCATEGORIES2.value
USERS = CollectionNames.USERS.value
PEOPLE = CollectionNames.PEOPLE.value

FP = "openai:text-embedding-3-small:1536"
MARKER = entity_index_marker(FP)
ORG_MARKER = entity_index_marker(FP, version=ORG_PASS_VERSION)
NOW = 1_800_000_000_000


class FakeGraph:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, dict[str, Any]]] = {APPS: {}, ORGS: {}}
        self.sources: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.membership: dict[tuple[str, str], dict[str, list[str]]] = {}
        self.nodes: dict[str, dict[str, dict[str, Any]]] = {}
        self.membership_error: Exception | None = None
        self.lookup_error: Exception | None = None
        self.page_calls: list[tuple[str, str, str | None, int]] = []
        self.updates: list[tuple[str, str, dict[str, Any]]] = []
        self.lookups: list[tuple[str, list[str]]] = []
        # Organisations not listed are CRM accounts a connector knows.
        self.org_reach: dict[str, dict[str, Any]] = {}

    async def get_all_orgs(
        self, *, active: bool = True, is_external: bool = False, transaction: str | None = None, raise_on_error: bool = False,
    ) -> list[dict]:
        return [
            dict(doc) for doc in self.docs[ORGS].values()
            if bool(doc.get("isExternal")) == is_external and (not active or doc.get("isActive"))
        ]

    async def get_org_apps(
        self, org_id: str, *, active_only: bool = True, app_type: str | None = None, raise_on_error: bool = False,
        app_ids: list[str] | None = None, transaction: str | None = None,
    ) -> list[dict]:
        return [
            dict(doc) for doc in self.docs[APPS].values()
            if doc.get("orgId", org_id) == org_id and (not active_only or doc.get("isActive"))
        ]

    async def get_entity_index_candidate(
        self, collection: str, marker: str, *, sweep_before: int | None = None,
        transaction: str | None = None, state_field: str = EntityIndexState.STATE,
    ) -> dict | None:
        for key in sorted(self.docs[collection]):
            doc = self.docs[collection][key]
            if collection == APPS and doc.get("status") == "DELETING":
                continue
            if doc.get(state_field) != marker:
                return dict(doc)
            if sweep_before is not None:
                swept = doc.get(EntityIndexState.SWEPT_AT)
                if swept is None or swept < sweep_before:
                    return dict(doc)
        return None

    async def page_entity_index_source(
        self, source: str, scope_id: str, after_key: str | None, limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        self.page_calls.append((source, scope_id, after_key, limit))
        rows = sorted(self.sources.get((source, scope_id), []), key=lambda r: r["_key"])
        if after_key:
            rows = [r for r in rows if r["_key"] > after_key]
        return [dict(r) for r in rows[:limit]]

    async def get_document(self, key: str, collection: str, transaction: str | None = None,
                           *, raise_on_error: bool = False) -> dict | None:
        doc = self.docs.get(collection, {}).get(key)
        return dict(doc, _key=key) if doc else None

    async def update_node(self, key: str, collection: str, updates: dict[str, Any]) -> bool:
        self.updates.append((key, collection, dict(updates)))
        self.docs[collection][key].update(updates)
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any],
    ) -> bool:
        doc = self.docs[collection].get(key)
        if doc is None or any(doc.get(name) != value for name, value in expected.items()):
            return False
        return await self.update_node(key, collection, updates)

    async def get_taxonomy_entity_membership(
        self, refs: list[dict[str, Any]], org_id: str, transaction: str | None = None,
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        if self.membership_error:
            raise self.membership_error
        return {
            (r["type"], r["id"]): self.membership.get(
                (r["type"], r["id"]), {"connectorIds": [], "recordGroupIds": []},
            )
            for r in refs
        }

    async def get_organization_record_reach(
        self, org_id: str, keys: list[str], transaction: str | None = None, *, record_cap: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        return {k: self.org_reach.get(k, {"records": 0, "inferred": True}) for k in keys}

    async def get_nodes_by_field_in(
        self, collection: str, field_name: str, field_values: list[Any],
        return_fields: list[str] | None = None, transaction: str | None = None,
        *, raise_on_error: bool = False,
    ) -> list[dict]:
        self.lookups.append((collection, list(return_fields or [])))
        if self.lookup_error:
            if raise_on_error:
                raise self.lookup_error
            return []
        nodes = dict(self.nodes.get(collection, {}))
        # A connector's records are graph nodes too, as the record sweep reads them.
        for (source, _), rows in self.sources.items():
            if source == collection == RECORDS:
                for row in rows:
                    nodes.setdefault(row["_key"], row)
        return [dict(nodes[v], id=v) for v in field_values if v in nodes]


class FakeStore:
    def __init__(self, fingerprint: str = FP) -> None:
        self.fingerprint = fingerprint
        self.upserts: list[dict[str, Any]] = []
        self.deletes: list[tuple[str, str, list[str]]] = []
        self.fail_ids: set[str] = set()
        self.points: list[EntityPointRef] = []
        self.page_calls: list[tuple[str, list[str], str | None, int]] = []
        self.version_reads = 0
        self.recreate_requests: list[bool] = []
        self.stamp = ""
        self.stamp_reads = 0
        self.stale_checks: list[str] = []
        self.facet_writes: list[tuple[str, str, dict[str, dict[str, str]]]] = []
        self.facet_error: Exception | None = None

    async def update_entity_facets(
        self, org_id: str, entity_type: str, facets_by_id: dict[str, dict[str, str]],
    ) -> int:
        if self.facet_error:
            raise self.facet_error
        self.facet_writes.append((org_id, entity_type, {k: dict(v) for k, v in facets_by_id.items()}))
        return len({tuple(sorted(v.items())) for v in facets_by_id.values()})

    async def recreate_stale_collection(self, org_id: str) -> None:
        self.stale_checks.append(org_id)

    async def embedding_fingerprint(self, *, recreate: bool = False) -> str:
        self.recreate_requests.append(recreate)
        return self.fingerprint

    async def collection_stamp(self) -> str:
        self.stamp_reads += 1
        return self.stamp

    async def embedding_config_version(self) -> str | None:
        self.version_reads += 1
        return self.fingerprint

    async def upsert_entities_batch(
        self, entities: list, batch_size: int = 64, *, merge_membership: bool = True,
    ) -> EntityWriteOutcome:
        self.upserts.append({"entities": list(entities), "merge": merge_membership})
        failed = sum(1 for e in entities if e.entity_id in self.fail_ids)
        return EntityWriteOutcome(written=len(entities) - failed, failed=failed)

    async def delete_entities(self, org_id: str, entity_type: str, entity_ids: list[str]) -> None:
        self.deletes.append((org_id, entity_type, sorted(entity_ids)))

    async def page_entity_points(
        self, org_id: str, entity_types: list[str], *, offset: str | None = None,
        limit: int = 500,
    ) -> tuple[list[EntityPointRef], str | None]:
        self.page_calls.append((org_id, list(entity_types), offset, limit))
        start = int(offset or 0)
        page = self.points[start:start + limit]
        nxt = start + limit
        return page, (str(nxt) if nxt < len(self.points) else None)

    def offset_after_delete(self, next_offset: str | None, deleted: int) -> str | None:
        return next_offset

    def written(self) -> list:
        return [e for call in self.upserts for e in call["entities"]]


class PositionalStore(FakeStore):
    """Pages by result position and really deletes, as Redis does."""

    async def delete_entities(self, org_id: str, entity_type: str, entity_ids: list[str]) -> None:
        await super().delete_entities(org_id, entity_type, entity_ids)
        gone = set(entity_ids)
        self.points = [
            p for p in self.points if not (p.entity_type == entity_type and p.entity_id in gone)
        ]

    def offset_after_delete(self, next_offset: str | None, deleted: int) -> str | None:
        return None if next_offset is None else str(max(0, int(next_offset) - deleted))


class FakeLock:
    def __init__(self, leader: bool = True, keep: bool = True) -> None:
        self.leader = leader
        self.keep = keep

    async def try_acquire(self) -> bool:
        return self.leader

    async def refresh(self) -> bool:
        return self.keep

    async def release(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _rebuilder(
    graph: FakeGraph, store: FakeStore, lock: FakeLock | None = None, *,
    page_size: int = 2, sweep_points_per_tick: int = 100,
    extra_swept_collections: dict[str, str] | None = None,
    named_entities_enabled: AsyncMock | None = None,
) -> EntityIndexRebuilder:
    return EntityIndexRebuilder(
        logger=logging.getLogger("entity-index-test"),
        graph_provider=graph,
        store=store,
        lock=lock or FakeLock(),
        page_size=page_size,
        sweep_points_per_tick=sweep_points_per_tick,
        now_ms=lambda: NOW,
        extra_swept_collections=extra_swept_collections or {},
        # Off unless a test turns it on: not whatever HIGH_ACCURACY_MODE or a .env says.
        named_entities_enabled=named_entities_enabled or AsyncMock(return_value=False),
    )


def _app(key: str = "app-1", /, **extra: object) -> dict[str, Any]:
    return {"_key": key, "name": key, **extra}


def _org(key: str = "org-1", /, **extra: object) -> dict[str, Any]:
    return {"_key": key, **extra}


def _done_org(key: str = "org-1", /, **extra: object) -> dict[str, Any]:
    return _org(key, **{EntityIndexState.STATE: ORG_MARKER, EntityIndexState.SWEPT_AT: NOW, **extra})


def _rec(key: str, *, name: str = "", org: str = "org-1", group: str | None = "g1",
         status: str = "COMPLETED", deleted: bool = False) -> dict[str, Any]:
    return {
        "_key": key, "name": name or f"doc {key}", "orgId": org, "recordGroupId": group,
        "indexingStatus": status, "isDeleted": deleted,
    }


async def _run_until_idle(rebuilder: EntityIndexRebuilder, limit: int = 50) -> list[str]:
    outcomes = []
    for _ in range(limit):
        outcome = await rebuilder.tick()
        outcomes.append(outcome)
        if outcome == "idle":
            return outcomes
    raise AssertionError(f"never went idle: {outcomes}")



# ---------------------------------------------------------------------------
# Marker
# ---------------------------------------------------------------------------


class TestMarker:
    def test_marker_carries_version_and_fingerprint(self) -> None:
        assert MARKER == f"v{ENTITY_INDEX_VERSION}:{FP}"
        assert fingerprint_of(MARKER) == FP

    def test_people_rerun_the_org_pass_only(self) -> None:
        """People joined the org pass: orgs already done project them, and no
        connector is re-scanned for it."""
        assert ORG_PASS_VERSION >= 4  # 2: the marker orgs carried before the split; 3: people; 4: organisations
        assert ENTITY_INDEX_VERSION == 2  # its own bump (unindexed and trashed records), not people

    async def test_an_org_done_before_people_reruns_and_projects_them(self) -> None:
        """An org whose pass completed under the shared v2 marker (before the
        org pass had its own version), and was swept just now, still re-runs."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{
            EntityIndexState.STATE: entity_index_marker(FP, version=2), EntityIndexState.SWEPT_AT: NOW,
        })
        graph.sources[(USERS, "org-1")] = [{"_key": "u1", "name": "Ann Lee"}]
        graph.membership[("person", "u1")] = {"connectorIds": ["c1"], "recordGroupIds": []}
        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert "taxonomy" in outcomes
        assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER
        assert [(e.entity_type, e.entity_id) for e in store.written()] == [(EntityType.PERSON, "u1")]

    def test_marker_changes_with_the_fingerprint(self) -> None:
        assert entity_index_marker("a:b:3") != entity_index_marker("a:b:4")

    @pytest.mark.parametrize("value", [None, "", "garbage", 7, "v:x", "v@s1:x", "v1@:x", "v1:"])
    def test_unreadable_marker_has_no_fingerprint(self, value: object) -> None:
        assert fingerprint_of(value) is None

    def test_marker_carries_the_page_order_only_when_a_store_sets_one(self) -> None:
        assert entity_index_marker(FP, "s1", order="") == entity_index_marker(FP, "s1")          # a store paging as before keeps its marker
        assert entity_index_marker(FP, "s1", order="c") == f"v{ENTITY_INDEX_VERSION}@s1.c:{FP}"
        assert fingerprint_of(entity_index_marker(FP, "s1", order="c")) == FP
        assert fingerprint_of(entity_index_marker(FP, order="c")) == FP

    def test_named_entities_add_a_token_only_while_on(self) -> None:
        """Off, the org marker is byte-identical to the one before named
        entities joined the pass, so no finished org runs again."""
        assert entity_index_marker(FP, "s1", version=ORG_PASS_VERSION) == f"v{ORG_PASS_VERSION}@s1:{FP}"
        assert entity_index_marker(FP, "s1", version=ORG_PASS_VERSION, named=True) == f"v{ORG_PASS_VERSION}n@s1:{FP}"
        assert fingerprint_of(entity_index_marker(FP, "s1", version=ORG_PASS_VERSION, named=True)) == FP

    def test_marker_carries_the_collection_stamp(self) -> None:
        assert entity_index_marker(FP, "s3fa9c21b7d0") == f"v{ENTITY_INDEX_VERSION}@s3fa9c21b7d0:{FP}"
        assert entity_index_marker(FP, "s1") != entity_index_marker(FP, "s2")
        assert fingerprint_of(entity_index_marker(FP, "s3fa9c21b7d0")) == FP


# ---------------------------------------------------------------------------
# Leadership and ordering
# ---------------------------------------------------------------------------


class TestLeadership:
    async def test_follower_does_nothing(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        assert await _rebuilder(graph, store, FakeLock(leader=False)).tick() == "not_leader"
        assert graph.page_calls == [] and store.upserts == [] and graph.updates == []

    async def test_nothing_to_do_is_idle(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _done_org()
        assert await _rebuilder(graph, store).tick() == "idle"

    async def test_connectors_go_before_orgs(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.docs[ORGS]["org-1"] = _org()
        assert await _rebuilder(graph, store).tick() == "connector"

    async def test_lost_leadership_writes_no_state(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        await _rebuilder(graph, store, FakeLock(keep=False)).tick()
        assert graph.updates == []


# ---------------------------------------------------------------------------
# Connector pass
# ---------------------------------------------------------------------------


class TestConnectorPass:
    async def test_full_pass_pages_groups_then_records_and_completes(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.docs[ORGS]["org-1"] = _done_org()
        graph.sources[(GROUPS, "app-1")] = [
            {"_key": "g1", "name": "Eng", "orgId": "org-1"},
            {"_key": "g2", "name": "Ops", "orgId": "org-1"},
        ]
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert outcomes.count("connector") == 4
        # The projection, then its facet backfill over the same pages.
        assert [c[:3] for c in graph.page_calls] == [
            (GROUPS, "app-1", None), (GROUPS, "app-1", "g2"),
            (RECORDS, "app-1", None), (RECORDS, "app-1", "r2"),
        ] * 2
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER
        assert app[EntityIndexState.PHASE] is None
        assert app[EntityIndexState.AFTER_KEY] is None
        assert app[EntityIndexState.ATTEMPTS] == 0
        assert app[EntityIndexState.EXHAUSTED] is False

    async def test_points_are_written_in_replace_mode_with_own_membership(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name="Q3 plan", group="g1")]
        await _run_until_idle(_rebuilder(graph, store))

        assert all(call["merge"] is False for call in store.upserts)
        by_type = {e.entity_type: e for e in store.written()}
        group = by_type[EntityType.RECORD_GROUP]
        assert (group.entity_id, group.name, group.org_id) == ("g1", "Eng", "org-1")
        assert group.connector_ids == ["app-1"] and group.record_group_ids == ["g1"]
        record = by_type[EntityType.RECORD]
        assert (record.entity_id, record.name) == ("r1", "Q3 plan")
        assert record.connector_ids == ["app-1"] and record.record_group_ids == ["g1"]

    async def test_record_without_group_has_no_group_membership(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", group=None)]
        await _run_until_idle(_rebuilder(graph, store))
        assert store.written()[0].record_group_ids == []

    async def test_deleted_unnamed_and_orgless_rows_are_skipped(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [
            _rec("r1", status="QUEUED"),
            _rec("r2", deleted=True),
            {**_rec("r3"), "name": "   "},
            _rec("r4", org=""),
            _rec("r5"),
        ]
        graph.sources[(GROUPS, "app-1")] = [
            {"_key": "g0", "name": "", "orgId": "org-1"},
            {"_key": "g1", "name": "Eng", "orgId": None},
        ]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [e.entity_id for e in store.written()] == ["r1", "r5"]
        assert graph.docs[APPS]["app-1"][EntityIndexState.STATE] == MARKER

    @pytest.mark.parametrize(
        "status", ["QUEUED", "NOT_STARTED", "AUTO_INDEX_OFF", "FAILED", "COMPLETED", "IN_PROGRESS", None],
    )
    async def test_records_get_a_point_whatever_their_indexing_status(self, status: str | None) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        row = _rec("r1")
        if status is None:
            del row["indexingStatus"]
        else:
            row["indexingStatus"] = status
        graph.sources[(RECORDS, "app-1")] = [row]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [e.entity_id for e in store.written()] == ["r1"]
        assert all(call["merge"] is False for call in store.upserts)

    async def test_points_of_trashed_records_are_removed_not_written(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [
            _rec("r1"), _rec("r2", deleted=True), _rec("r3", deleted=True),
            {**_rec("r4", deleted=True), "name": ""},
            _rec("r5", deleted=True, org="org-2"),
        ]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [e.entity_id for e in store.written()] == ["r1"]
        assert sorted(store.deletes) == [
            ("org-1", "record", ["r2", "r3", "r4"]),
            ("org-2", "record", ["r5"]),
        ]

    async def test_long_record_names_are_cut_like_the_live_title_path(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [{**_rec("r1"), "name": "x" * 600}]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [len(e.name) for e in store.written()] == [512]

    async def test_internal_records_and_stubs_get_no_point(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [
            _rec("r1"), {**_rec("r2"), "isInternal": True}, {**_rec("r3"), "isPlaceholder": True},
            {**_rec("r4"), "isInternal": False, "isPlaceholder": False},
        ]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [e.entity_id for e in store.written()] == ["r1", "r4"]

    async def test_folders_get_no_point(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [
            _rec("r1"), {**_rec("r2"), "mimeType": "text/directory"}, {**_rec("r3"), "mimeType": "text/plain"},
        ]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert [e.entity_id for e in store.written()] == ["r1", "r3"]

    async def test_no_delete_call_when_nothing_is_trashed(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2")]
        await _run_until_idle(_rebuilder(graph, store, page_size=10))
        assert store.deletes == []

    async def test_a_failed_removal_is_counted_and_does_not_stop_the_page(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2", deleted=True)]
        store.delete_entities = AsyncMock(side_effect=RuntimeError("vector db down"))
        rebuilder = _rebuilder(graph, store, page_size=10)
        await rebuilder.tick()  # groups (empty)
        await rebuilder.tick()  # records
        assert [e.entity_id for e in store.written()] == ["r1"]
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.ATTEMPTS] == 1

    async def test_resumes_from_the_saved_phase_and_cursor(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: MARKER, EntityIndexState.PHASE: RECORDS, EntityIndexState.AFTER_KEY: "r2",
        })
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        await _rebuilder(graph, store).tick()
        assert graph.page_calls[0][:3] == (RECORDS, "app-1", "r2")
        assert [e.entity_id for e in store.written()] == ["r3"]

    async def test_unknown_saved_phase_restarts_the_pass(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: MARKER, EntityIndexState.PHASE: "nonsense", EntityIndexState.AFTER_KEY: "zz",
        })
        await _rebuilder(graph, store).tick()
        assert graph.page_calls[0][:3] == (GROUPS, "app-1", None)

    async def test_write_failures_retry_the_pass_then_give_up(self, caplog) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2")]
        store.fail_ids = {"r2"}
        rebuilder = _rebuilder(graph, store, page_size=10)

        for attempt in range(1, MAX_ATTEMPTS):
            await rebuilder.tick()  # groups (empty)
            await rebuilder.tick()  # records: completes with a failure
            app = graph.docs[APPS]["app-1"]
            assert app[EntityIndexState.ATTEMPTS] == attempt
            assert app.get(EntityIndexState.STATE) != MARKER
            assert app[EntityIndexState.FAILURES] == 0
            assert app[EntityIndexState.PHASE] is None

        with caplog.at_level(logging.ERROR, logger="entity-index-test"):
            await rebuilder.tick()
            await rebuilder.tick()
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER
        assert app[EntityIndexState.EXHAUSTED] is True
        assert app[EntityIndexState.FAILURES] == 1
        assert any("app-1" in r.getMessage() for r in caplog.records)

    async def test_failures_on_an_earlier_page_are_carried_to_completion(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        store.fail_ids = {"r1"}
        rebuilder = _rebuilder(graph, store)
        await rebuilder.tick()  # groups
        await rebuilder.tick()  # r1, r2: full page with one failure
        assert graph.docs[APPS]["app-1"][EntityIndexState.FAILURES] == 1
        await rebuilder.tick()  # r3: completes
        assert graph.docs[APPS]["app-1"][EntityIndexState.ATTEMPTS] == 1

    async def test_page_query_error_is_charged_to_the_document(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.page_entity_index_source = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(RuntimeError):
            await _rebuilder(graph, store).tick()
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.ERRORS] == 1
        assert app.get(EntityIndexState.STATE) != MARKER

    async def test_a_document_that_always_errors_is_given_up(self, caplog) -> None:
        """Otherwise it stays first in key order and starves every other app and org."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.docs[APPS]["app-2"] = _app("app-2")
        real_page = graph.page_entity_index_source

        async def _page(source: str, scope_id: str, *args: object, **kwargs: object) -> list[dict]:
            if scope_id == "app-1":
                raise RuntimeError("poison")
            return await real_page(source, scope_id, *args, **kwargs)

        graph.page_entity_index_source = _page
        rebuilder = _rebuilder(graph, store)
        with caplog.at_level(logging.ERROR, logger="entity-index-test"):
            for _ in range(MAX_TICK_ERRORS):
                with pytest.raises(RuntimeError):
                    await rebuilder.tick()
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER and app[EntityIndexState.EXHAUSTED] is True
        assert any("consecutive errors" in r.getMessage() for r in caplog.records)
        assert await rebuilder.tick() == "connector"
        assert graph.page_calls[-1][1] == "app-2"

    async def test_a_clean_page_resets_the_error_count(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: MARKER, EntityIndexState.ERRORS: 4,
        })
        await _rebuilder(graph, store).tick()
        assert graph.docs[APPS]["app-1"][EntityIndexState.ERRORS] == 0


class TestMarkerChangeMidPass:
    """Progress is only valid for the marker it was built for (a model change
    mid-pass, e.g. on the first long pass after upgrade)."""

    async def test_cursor_from_another_marker_restarts_the_pass(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: entity_index_marker("old:model:768"),
            EntityIndexState.PHASE: RECORDS, EntityIndexState.AFTER_KEY: "r2",
            EntityIndexState.FAILURES: 5,
        })
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        await _rebuilder(graph, store, page_size=10).tick()
        assert graph.page_calls[0][:3] == (GROUPS, "app-1", None)
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.TARGET] == MARKER
        assert app[EntityIndexState.PHASE] == RECORDS and app[EntityIndexState.AFTER_KEY] is None
        assert app[EntityIndexState.FAILURES] == 0

    async def test_a_cursor_saved_before_the_store_changed_its_page_order_restarts_the_pass(self) -> None:
        """A store whose records now page in another order: a cursor saved under the old one could skip rows."""
        graph, store = FakeGraph(), FakeStore()
        graph.ENTITY_INDEX_PAGE_ORDER = "c"
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: MARKER, EntityIndexState.PHASE: RECORDS, EntityIndexState.AFTER_KEY: "r2",
        })
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        await _rebuilder(graph, store, page_size=10).tick()
        assert graph.page_calls[0][:3] == (GROUPS, "app-1", None)                                  # from the start, not after "r2"
        assert graph.docs[APPS]["app-1"][EntityIndexState.TARGET] == entity_index_marker(FP, order="c")

    async def test_a_store_that_kept_its_page_order_resumes_its_cursor(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: MARKER, EntityIndexState.PHASE: RECORDS, EntityIndexState.AFTER_KEY: "r2",
        })
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2"), _rec("r3")]
        await _rebuilder(graph, store, page_size=10).tick()
        assert graph.page_calls[0][:3] == (RECORDS, "app-1", "r2")

    async def test_exhausted_document_gets_full_attempts_under_a_new_marker(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        old = entity_index_marker("old:model:768")
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.STATE: old, EntityIndexState.TARGET: old,
            EntityIndexState.ATTEMPTS: MAX_ATTEMPTS, EntityIndexState.FAILURES: 7,
            EntityIndexState.EXHAUSTED: True,
        })
        graph.sources[(RECORDS, "app-1")] = [_rec("r1")]
        store.fail_ids = {"r1"}
        rebuilder = _rebuilder(graph, store)
        await rebuilder.tick()
        await rebuilder.tick()
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.ATTEMPTS] == 1
        assert app.get(EntityIndexState.STATE) == old
        assert app[EntityIndexState.EXHAUSTED] is False


# ---------------------------------------------------------------------------
# Org taxonomy pass
# ---------------------------------------------------------------------------


class TestTaxonomyPass:
    def test_sources_cover_every_taxonomy_collection_and_departments(self) -> None:
        assert set(ENTITY_INDEX_TAXONOMY_SOURCES) == {
            CATEGORIES, DEPARTMENTS, CollectionNames.LANGUAGES.value,
            CollectionNames.SUBCATEGORIES1.value, SUB2,
            CollectionNames.SUBCATEGORIES3.value, TOPICS, USERS, PEOPLE, ORGS,
        }

    async def test_walks_each_collection_once_and_completes(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})
        outcomes = await _run_until_idle(_rebuilder(graph, store))
        assert outcomes.count("taxonomy") == len(ENTITY_INDEX_TAXONOMY_SOURCES)
        assert [c[0] for c in graph.page_calls] == list(ENTITY_INDEX_TAXONOMY_SOURCES)
        assert all(c[1] == "org-1" for c in graph.page_calls)
        assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER

    async def test_reached_nodes_get_graph_membership_and_unreached_are_deleted(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{
            EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: TOPICS, EntityIndexState.SWEPT_AT: NOW,
        })
        graph.sources[(TOPICS, "org-1")] = [
            {"_key": "t1", "name": "Pricing", "aliases": ["pricing model"]},
            {"_key": "t2", "name": "Orphan", "aliases": []},
        ]
        graph.membership[("topic", "t1")] = {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]}
        await _rebuilder(graph, store, page_size=10).tick()

        (written,) = store.written()
        assert (written.entity_id, written.entity_type, written.name) == ("t1", EntityType.TOPIC, "Pricing")
        assert written.aliases == ["pricing model"]
        assert written.connector_ids == ["c1", "c2"] and written.record_group_ids == ["g1"]
        assert written.org_id == "org-1"
        assert store.upserts[0]["merge"] is False
        assert store.deletes == [("org-1", "topic", ["t2"])]

    async def test_subcategory_level_comes_from_its_collection(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: SUB2})
        graph.sources[(SUB2, "org-1")] = [{"_key": "s1", "name": "Pricing", "aliases": []}]
        graph.membership[("subcategory", "s1")] = {"connectorIds": ["c1"], "recordGroupIds": []}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert (written.entity_type, written.level) == (EntityType.SUBCATEGORY, "2")

    async def test_departments_are_projected_by_name(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: DEPARTMENTS})
        graph.sources[(DEPARTMENTS, "org-1")] = [{"_key": "d1", "name": "Finance"}]
        graph.membership[("department", "d1")] = {"connectorIds": ["c1"], "recordGroupIds": []}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert (written.entity_type, written.name) == (EntityType.DEPARTMENT, "Finance")

    async def test_people_are_projected_as_indexing_writes_them(self) -> None:
        """KG-13: members linked before people were indexed become
        searchable without a re-index; a member no record names is not."""
        from app.models.entities import EntityRecord

        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: USERS})
        graph.sources[(USERS, "org-1")] = [{"_key": "u1", "name": "Ann Lee"}, {"_key": "u2", "name": "Bob"}]
        graph.membership[("person", "u1")] = {"connectorIds": ["c1"], "recordGroupIds": ["g1"]}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert written == EntityRecord.for_person("u1", "Ann Lee", "org-1", "c1", "g1")
        assert store.deletes == [("org-1", "person", ["u2"])]

    async def test_outsiders_are_projected_as_people(self) -> None:
        """A non-member record_people named is found by name as a member is,
        through the records naming them; one no record names is not."""
        from app.models.entities import EntityRecord

        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: PEOPLE})
        graph.sources[(PEOPLE, "org-1")] = [{"_key": "p1", "name": "Olu Ade"}, {"_key": "p2", "name": "Nobody"}]
        graph.membership[("person", "p1")] = {"connectorIds": ["c1"], "recordGroupIds": ["g1"]}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert written == EntityRecord.for_person("p1", "Olu Ade", "org-1", "c1", "g1")
        assert store.deletes == [("org-1", "person", ["p2"])]

    def test_outsiders_rerun_the_org_pass(self) -> None:
        assert ORG_PASS_VERSION >= 5  # 4 was CRM accounts as organisations

    async def test_accounts_are_projected_as_indexing_writes_them(self) -> None:
        from app.models.entities import EntityRecord

        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: ORGS})
        graph.sources[(ORGS, "org-1")] = [{"_key": "acme", "name": "Acme"}, {"_key": "idle", "name": "Idle Co"}]
        graph.membership[("organization", "acme")] = {"connectorIds": ["sf"], "recordGroupIds": ["rg-acme"]}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert written == EntityRecord.for_linked(EntityType.ORGANIZATION, "acme", "Acme", "org-1", "sf", "rg-acme")
        assert store.deletes == [("org-1", "organization", ["idle"])]

    async def test_an_extracted_organisation_needs_two_records(self) -> None:
        """KG-13 3b: one mention is not enough to be searchable, though the
        mentioning record gives the organisation a connector."""
        from app.models.entities import EntityRecord

        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: ORGS})
        graph.sources[(ORGS, "org-1")] = [{"_key": "once", "name": "Once"}, {"_key": "twice", "name": "Twice"}]
        for key in ("once", "twice"):
            graph.membership[("organization", key)] = {"connectorIds": ["drive"], "recordGroupIds": []}
        graph.org_reach = {"once": {"records": 1, "inferred": False}, "twice": {"records": 2, "inferred": False}}
        await _rebuilder(graph, store).tick()
        (written,) = store.written()
        assert written == EntityRecord.for_linked(EntityType.ORGANIZATION, "twice", "Twice", "org-1", "drive", None)
        assert store.deletes == [("org-1", "organization", ["once"])]

    async def test_membership_lookup_failure_counts_the_page_and_deletes_nothing(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: TOPICS})
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": "A"}, {"_key": "t2", "name": "B"}]
        graph.membership_error = RuntimeError("db down")
        await _rebuilder(graph, store).tick()
        assert store.upserts == [] and store.deletes == []
        org = graph.docs[ORGS]["org-1"]
        assert org[EntityIndexState.FAILURES] == 2
        assert org[EntityIndexState.AFTER_KEY] == "t2"

    async def test_unnamed_node_is_skipped(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: TOPICS})
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": " "}]
        await _rebuilder(graph, store).tick()
        assert store.upserts == [] and store.deletes == []


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


def _point(entity_type: str, entity_id: str, level: str | None = None) -> EntityPointRef:
    return EntityPointRef(entity_type=entity_type, entity_id=entity_id, level=level)


class TestSweep:
    async def test_runs_after_the_pass_and_deletes_only_stale_points(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes = {
            TOPICS: {"t-live": {"orgId": "org-1"}, "t-legacy": {"orgId": None},
                     "t-other": {"orgId": "org-2"}},
            DEPARTMENTS: {"d-global": {"orgId": None}, "d-mine": {"orgId": "org-1"}},
            GROUPS: {"g-live": {"orgId": "org-1"}, "g-other": {"orgId": "org-2"}},
            SUB2: {"s-live": {"orgId": "org-1"}},
            USERS: {"u-live": {"orgId": "org-1"}, "u-other": {"orgId": "org-2"}},
            PEOPLE: {"p-live": {"orgId": "org-1"}, "p-other": {"orgId": "org-2"}},
            ORGS: {"o-live": {"parentOrgId": "org-1"}, "o-other": {"parentOrgId": "org-2"}},
        }
        store.points = [
            _point("topic", "t-live"), _point("topic", "t-legacy"), _point("topic", "t-other"),
            _point("topic", "t-gone"),
            _point("department", "d-global"), _point("department", "d-mine"),
            _point("department", "d-gone"),
            _point("record_group", "g-live"), _point("record_group", "g-other"),
            _point("record_group", "g-gone"),
            _point("subcategory", "s-live", "2"), _point("subcategory", "s-gone", "2"),
            _point("subcategory", "s-nolevel", None),
            _point("person", "u-live"), _point("person", "u-other"), _point("person", "u-gone"),
            _point("person", "p-live"), _point("person", "p-other"),
            _point("organization", "o-live"), _point("organization", "o-other"), _point("organization", "o-gone"),
        ]
        assert await _rebuilder(graph, store).tick() == "sweep"

        assert sorted(store.deletes) == [
            ("org-1", "department", ["d-gone"]),
            ("org-1", "organization", ["o-gone", "o-other"]),
            ("org-1", "person", ["p-other", "u-gone", "u-other"]),
            ("org-1", "record_group", ["g-gone", "g-other"]),
            ("org-1", "subcategory", ["s-gone"]),
            ("org-1", "topic", ["t-gone", "t-other"]),
        ]
        org = graph.docs[ORGS]["org-1"]
        assert org[EntityIndexState.SWEPT_AT] == NOW
        assert org[EntityIndexState.SWEEP_OFFSET] is None

    async def test_record_points_of_trashed_records_are_swept(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes[RECORDS] = {
            "a": {"orgId": "org-1", "isDeleted": False},
            "b": {"orgId": "org-1", "isDeleted": True},
            "d": {"orgId": "org-2", "isDeleted": False},
        }
        store.points = [_point("record", k) for k in ("a", "b", "c", "d")]
        assert await _rebuilder(graph, store).tick() == "sweep"
        (call,) = store.page_calls
        assert {"topic", "category", "subcategory", "language", "department", "record_group", "person",
                "organization", "record"} <= set(call[1])
        assert store.deletes == [("org-1", "record", ["b", "c", "d"])]

    async def test_record_without_org_is_kept(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes[RECORDS] = {"a": {"orgId": None}}
        store.points = [_point("record", "a")]
        await _rebuilder(graph, store).tick()
        assert store.deletes == []

    async def test_stale_asks_records_for_is_deleted(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes = {RECORDS: {"a": {"orgId": "org-1"}}, TOPICS: {"t": {"orgId": "org-1"}}}
        store.points = [_point("record", "a"), _point("topic", "t")]
        await _rebuilder(graph, store).tick()
        fields = dict(graph.lookups)
        assert "isDeleted" in fields[RECORDS]
        assert "isDeleted" not in fields[TOPICS]

    async def test_edition_types_are_swept_against_their_collection(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes["knowledge"] = {"k-live": {"orgId": "org-1"}, "k-other": {"orgId": "org-2"}}
        store.points = [_point("concept", "k-live"), _point("concept", "k-gone"), _point("concept", "k-other")]
        await _rebuilder(graph, store, extra_swept_collections={"concept": "knowledge"}).tick()
        (call,) = store.page_calls
        assert "concept" in call[1]
        assert store.deletes == [("org-1", "concept", ["k-gone", "k-other"])]

    async def test_edition_sweep_defaults_to_the_edition_services_seam(self) -> None:
        with patch("app.edition_services.entity_sweep_collections", return_value={"concept": "knowledge"}):
            rebuilder = EntityIndexRebuilder(
                logger=logging.getLogger("entity-index-test"), graph_provider=FakeGraph(),
                store=FakeStore(), lock=FakeLock(),
            )
        assert "concept" in rebuilder._swept_types
        assert rebuilder._swept_collections["concept"] == ("knowledge",)

    async def test_sweep_is_resumable_across_ticks(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        store.points = [_point("topic", f"t{i}") for i in range(5)]
        rebuilder = _rebuilder(graph, store, sweep_points_per_tick=2)
        await rebuilder.tick()
        org = graph.docs[ORGS]["org-1"]
        assert org[EntityIndexState.SWEEP_OFFSET] == "2"
        assert org.get(EntityIndexState.SWEPT_AT) is None
        await rebuilder.tick()
        await rebuilder.tick()
        assert [c[2] for c in store.page_calls] == [None, "2", "4"]
        assert org[EntityIndexState.SWEPT_AT] == NOW
        assert sorted(i for d in store.deletes for i in d[2]) == [f"t{i}" for i in range(5)]

    async def test_deletes_do_not_make_a_positional_sweep_skip_points(self) -> None:
        graph, store = FakeGraph(), PositionalStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.nodes[TOPICS] = {"t1": {"orgId": "org-1"}, "t4": {"orgId": "org-1"}}
        store.points = [_point("topic", f"t{i}") for i in range(6)]
        rebuilder = _rebuilder(graph, store, sweep_points_per_tick=2)
        for _ in range(4):
            await rebuilder.tick()
        assert graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] == NOW
        assert sorted(p.entity_id for p in store.points) == ["t1", "t4"]

    async def test_lookup_failure_deletes_nothing_then_gives_up(self, caplog) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        store.points = [_point("topic", "t1")]
        graph.lookup_error = RuntimeError("db down")
        rebuilder = _rebuilder(graph, store)
        for attempt in range(1, MAX_ATTEMPTS):
            with pytest.raises(RuntimeError):
                await rebuilder.tick()
            assert graph.docs[ORGS]["org-1"][EntityIndexState.SWEEP_FAILURES] == attempt
        with caplog.at_level(logging.ERROR, logger="entity-index-test"), pytest.raises(RuntimeError):
            await rebuilder.tick()
        assert store.deletes == []
        org = graph.docs[ORGS]["org-1"]
        assert org[EntityIndexState.SWEPT_AT] == NOW
        assert org[EntityIndexState.SWEEP_FAILURES] == 0
        assert any("org-1" in r.getMessage() for r in caplog.records)

    async def test_lost_leadership_deletes_nothing(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        store.points = [_point("topic", "t-gone")]
        await _rebuilder(graph, store, FakeLock(keep=False)).tick()
        assert store.deletes == [] and graph.updates == []

    async def test_recent_sweep_is_not_repeated(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _done_org()
        assert await _rebuilder(graph, store).tick() == "idle"
        assert store.page_calls == []


def _given_up(marker: str, /, **extra: object) -> dict[str, Any]:
    return {
        EntityIndexState.STATE: marker, EntityIndexState.TARGET: marker, EntityIndexState.EXHAUSTED: True,
        EntityIndexState.ATTEMPTS: MAX_ATTEMPTS, EntityIndexState.FAILURES: 1,
        EntityFacetsState.STATE: ENTITY_FACETS_MARKER, **extra,
    }


class TestTheSweepQueuesGivenUpPassesAgain:
    """An outage longer than a pass's retries must delay the pass, not lose it."""

    async def test_a_group_whose_writes_failed_through_every_attempt_is_written_after_the_next_sweep(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1")
        graph.docs[ORGS]["org-1"] = _done_org()
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        store.fail_ids = {"g1"}
        rebuilder = _rebuilder(graph, store)
        await _run_until_idle(rebuilder)
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER and app[EntityIndexState.EXHAUSTED] is True

        store.fail_ids = set()
        store.upserts.clear()
        assert await rebuilder.tick() == "idle"  # not before the sweep is due
        graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] = NOW - mod.SWEEP_INTERVAL_MS - 1
        outcomes = await _run_until_idle(rebuilder)

        assert outcomes[0] == "sweep" and "connector" in outcomes
        assert [e.entity_id for e in store.written()] == ["g1"]
        assert app[EntityIndexState.STATE] == MARKER
        assert app[EntityIndexState.EXHAUSTED] is False and app[EntityIndexState.FAILURES] == 0

    async def test_a_point_indexing_lost_is_written_after_the_next_sweep(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1")
        graph.docs[ORGS]["org-1"] = _done_org()
        rebuilder = _rebuilder(graph, store)
        await _run_until_idle(rebuilder)
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]

        assert await mod.mark_connector_for_repair(graph, "org-1", "app-1") is True
        assert await mod.mark_connector_for_repair(graph, "org-1", "app-1") is False  # already queued
        assert await rebuilder.tick() == "idle"  # not before the sweep is due
        graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] = NOW - mod.SWEEP_INTERVAL_MS - 1
        await _run_until_idle(rebuilder)

        assert [e.entity_id for e in store.written()] == ["g1"]
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER and app[EntityIndexState.EXHAUSTED] is False

    async def test_a_point_lost_while_a_pass_runs_is_not_forgotten_when_it_completes(self) -> None:
        """Its group may sort before the pass's cursor, so completing the pass does not mean it was written."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1")
        graph.docs[ORGS]["org-1"] = _done_org()
        rebuilder = _rebuilder(graph, store)
        assert await rebuilder.tick() == "connector"  # the groups' only page
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        assert await mod.mark_connector_for_repair(graph, "org-1", "app-1") is True
        await _run_until_idle(rebuilder)
        app = graph.docs[APPS]["app-1"]
        assert store.written() == []
        assert app[EntityIndexState.STATE] == MARKER and app[EntityIndexState.EXHAUSTED] is True

        graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] = NOW - mod.SWEEP_INTERVAL_MS - 1
        await _run_until_idle(rebuilder)
        assert [e.entity_id for e in store.written()] == ["g1"]
        assert app[EntityIndexState.EXHAUSTED] is False

    async def test_the_orgs_own_given_up_pass_runs_again(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**_given_up(ORG_MARKER))
        graph.sources[(USERS, "org-1")] = [{"_key": "u1", "name": "Ann Lee"}]
        graph.membership[("person", "u1")] = {"connectorIds": ["c1"], "recordGroupIds": []}
        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert outcomes[0] == "sweep" and "taxonomy" in outcomes and outcomes.count("sweep") == 1
        assert [e.entity_id for e in store.written()] == ["u1"]
        org = graph.docs[ORGS]["org-1"]
        assert org[EntityIndexState.STATE] == ORG_MARKER and org[EntityIndexState.EXHAUSTED] is False

    async def test_a_pass_that_still_fails_gets_one_attempt_per_sweep(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1", **_given_up(MARKER))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]
        store.fail_ids = {"g1"}
        await _run_until_idle(_rebuilder(graph, store))

        assert len(store.upserts) == 1
        app = graph.docs[APPS]["app-1"]
        assert app[EntityIndexState.STATE] == MARKER and app[EntityIndexState.EXHAUSTED] is True

    async def test_a_document_that_still_raises_is_given_up_at_its_first_error(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1", **_given_up(MARKER))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        rebuilder = _rebuilder(graph, store)
        assert await rebuilder.tick() == "sweep"
        graph.page_entity_index_source = AsyncMock(side_effect=RuntimeError("poison"))
        with pytest.raises(RuntimeError):
            await rebuilder.tick()
        assert await rebuilder.tick() == "idle"
        assert graph.docs[APPS]["app-1"][EntityIndexState.EXHAUSTED] is True

    async def test_only_the_swept_orgs_given_up_connectors_are_touched(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1", **_given_up(MARKER))
        graph.docs[APPS]["app-2"] = _app("app-2", orgId="org-2", **_given_up(MARKER))
        graph.docs[APPS]["app-3"] = _app("app-3", orgId="org-1", **_given_up(MARKER, **{EntityIndexState.EXHAUSTED: False}))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        # Even when the listing answers another org's app.
        graph.get_org_apps = AsyncMock(return_value=[dict(d) for d in graph.docs[APPS].values()])
        assert await _rebuilder(graph, store).tick() == "sweep"
        assert [key for key, collection, _ in graph.updates if collection == APPS] == ["app-1"]

    async def test_a_sweep_that_is_abandoned_queues_them_too(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1", **_given_up(MARKER))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        store.page_entity_points = AsyncMock(side_effect=RuntimeError("offset beyond 10000"))
        rebuilder = _rebuilder(graph, store)
        for _ in range(MAX_ATTEMPTS):
            assert graph.docs[APPS]["app-1"][EntityIndexState.STATE] == MARKER
            with pytest.raises(RuntimeError):
                await rebuilder.tick()
        assert await rebuilder.tick() == "connector"

    async def test_a_failed_listing_does_not_hold_the_sweep(self, caplog) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.get_org_apps = AsyncMock(side_effect=unmarked())
        rebuilder = _rebuilder(graph, store)
        with caplog.at_level(logging.WARNING, logger="entity-index-test"):
            assert await rebuilder.tick() == "sweep"
        failure_line(
            caplog.records, "entity_index_rebuild.requeue_failed", "unavailable", logging.WARNING, HOST, CONTENT, GRAPH_KEY,
            handler="_requeue_given_up_passes",
        )
        assert await rebuilder.tick() == "idle"

    async def test_one_connectors_failed_update_does_not_hold_back_the_others(self, caplog) -> None:
        graph, store = FakeGraph(), FakeStore()
        for key in ("app-1", "app-2"):
            graph.docs[APPS][key] = _app(key, orgId="org-1", **_given_up(MARKER))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        write = graph.update_node_fields_if_match

        async def refuses_app_1(key: str, *args: Any) -> bool:  # noqa: ANN401
            if key == "app-1":
                raise unmarked()
            return await write(key, *args)

        graph.update_node_fields_if_match = refuses_app_1
        with caplog.at_level(logging.INFO, logger="entity-index-test"):
            assert await _rebuilder(graph, store).tick() == "sweep"
        assert graph.docs[APPS]["app-1"][EntityIndexState.EXHAUSTED] is True
        assert graph.docs[APPS]["app-2"][EntityIndexState.EXHAUSTED] is False
        fields = failure_line(
            caplog.records, "entity_index_rebuild.requeue_failed", "unavailable", logging.WARNING, HOST, CONTENT, GRAPH_KEY,
            handler="_requeue_if_given_up",
        )
        assert fields["connector_id"] == "app-1"
        logged_line(caplog.records, logging.INFO, "1 given-up connector pass(es) queued again")

    @pytest.mark.parametrize("meanwhile", [
        {EntityIndexState.TARGET: "newer-marker", EntityIndexState.AFTER_KEY: "r5"},
        {EntityIndexState.EXHAUSTED: False},
        None,
    ], ids=["another pass started", "already done", "connector removed"])
    async def test_a_connector_that_changed_since_it_was_listed_is_left_alone(self, caplog, meanwhile) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(orgId="org-1", **_given_up(MARKER))
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        listed = dict(graph.docs[APPS]["app-1"])

        async def list_then_change(*_: object, **__: object) -> list[dict[str, Any]]:
            if meanwhile is None:
                graph.docs[APPS].clear()
            else:
                graph.docs[APPS]["app-1"].update(meanwhile)
            return [listed]

        graph.get_org_apps = list_then_change
        with caplog.at_level(logging.INFO, logger="entity-index-test"):
            assert await _rebuilder(graph, store).tick() == "sweep"
        assert [key for key, collection, _ in graph.updates if collection == APPS] == []
        assert_not_logged(caplog.records, "queued again")

    @pytest.mark.parametrize("abandoned", [False, True])
    async def test_an_org_pass_another_leader_started_meanwhile_is_left_alone(self, abandoned) -> None:
        graph, store = FakeGraph(), FakeStore()
        failures = {EntityIndexState.SWEEP_FAILURES: MAX_ATTEMPTS - 1}
        graph.docs[ORGS]["org-1"] = org = _org(**_given_up(ORG_MARKER, **failures))
        newer = {EntityIndexState.TARGET: "newer-marker", EntityIndexState.AFTER_KEY: "t5", EntityIndexState.ERRORS: 0}

        async def page_while_another_leads(*_: object, **__: object) -> tuple[list[EntityPointRef], None]:
            org.update(newer)
            if abandoned:
                raise RuntimeError("scan failed")
            return [], None

        store.page_entity_points = page_while_another_leads
        with pytest.raises(RuntimeError) if abandoned else contextlib.nullcontext():
            await _rebuilder(graph, store).tick()
        assert org[EntityIndexState.SWEPT_AT] == NOW
        assert org.items() >= newer.items()
        assert org[EntityIndexState.STATE] == ORG_MARKER and org[EntityIndexState.ATTEMPTS] == MAX_ATTEMPTS


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------


class TestLoop:
    async def test_tick_failure_backs_off_and_recovers(self) -> None:
        sleeps: list[float] = []

        async def _sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 4:
                raise asyncio.CancelledError

        outcomes = iter([RuntimeError("db down"), "idle", "connector"])

        async def _tick(self: EntityIndexRebuilder) -> str:
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        store = FakeStore()
        container.entity_vector_store = AsyncMock(return_value=store)
        with patch.object(mod.asyncio, "sleep", _sleep), \
             patch.object(mod, "MODEL_CHECK_SECONDS", float("inf")), \
             patch.object(EntityIndexRebuilder, "tick", _tick), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, FakeGraph())

        grace, failed, idle, busy = sleeps
        assert grace == mod.STARTUP_GRACE_SECONDS
        assert failed == mod.IDLE_INTERVAL_SECONDS * mod._BACKOFF_FACTOR
        assert idle == mod.IDLE_INTERVAL_SECONDS
        assert busy == mod.BUSY_INTERVAL_SECONDS
        assert busy < idle
        assert store.version_reads > 0

    @staticmethod
    async def _sleeps_of(graph: FakeGraph, store: FakeStore, count: int) -> list[float]:
        """The loop's first ``count`` waits after its startup grace, over real ticks."""
        sleeps: list[float] = []

        async def _sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > count:
                raise asyncio.CancelledError

        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        container.entity_vector_store = AsyncMock(return_value=store)
        container.config_service = MagicMock(return_value=None)
        with patch.object(mod.asyncio, "sleep", _sleep), \
             patch.object(mod, "MODEL_CHECK_SECONDS", float("inf")), \
             patch.object(mod, "VectorMembershipBackfillLeaderLock", lambda *_args, **_kwargs: FakeLock()), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, graph)
        return sleeps[1:]

    async def test_a_pass_with_failures_waits_longer_before_each_retry(self) -> None:
        """At the busy interval, one short outage of the embedding provider used up every attempt within seconds."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1")]
        store.fail_ids = {"r1"}

        # Each attempt is two ticks: the record groups (none), then the records.
        waits = await self._sleeps_of(graph, store, 6)

        busy, idle = mod.BUSY_INTERVAL_SECONDS, mod.IDLE_INTERVAL_SECONDS
        assert waits == [busy, idle * 2, busy, idle * 4, busy, busy]
        assert graph.docs[APPS]["app-1"][EntityIndexState.EXHAUSTED] is True

    async def test_a_model_changed_during_the_pause_after_a_tick_ends_the_retry_wait(self) -> None:
        """The sleep took the version it found as its start, so a change just before it cost the whole retry wait."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1")]
        store.fail_ids = {"r1"}
        version = "a"
        store.embedding_config_version = AsyncMock(side_effect=lambda: version)  # type: ignore[method-assign]
        sleeps: list[float] = []

        async def _sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 3:
                raise asyncio.CancelledError

        async def _pause(_self: object) -> None:
            nonlocal version
            if len(sleeps) == 2:  # after the tick that ended the pass with failures
                version = "b"

        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        container.entity_vector_store = AsyncMock(return_value=store)
        container.config_service = MagicMock(return_value=None)
        with patch.object(mod.asyncio, "sleep", _sleep), patch.object(mod.LoopShare, "pause", _pause), \
             patch.object(mod, "VectorMembershipBackfillLeaderLock", lambda *_args, **_kwargs: FakeLock()), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, graph)

        # One check of the model, then the next tick: not the rest of the retry wait.
        assert sleeps[1:] == [mod.BUSY_INTERVAL_SECONDS, mod.MODEL_CHECK_SECONDS, mod.BUSY_INTERVAL_SECONDS]

    async def test_a_clean_pass_keeps_the_busy_interval(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1")]
        assert await self._sleeps_of(graph, store, 2) == [mod.BUSY_INTERVAL_SECONDS] * 2

    def test_the_longest_retry_wait_stays_inside_the_leader_lease(self) -> None:
        """Past the lease another replica would take over and retry at once."""
        from app.modules.indexing.vector_membership_backfill import _LEADER_TTL_SECONDS

        assert mod.IDLE_INTERVAL_SECONDS * mod._BACKOFF_FACTOR ** (MAX_ATTEMPTS - 1) < _LEADER_TTL_SECONDS

    async def test_failed_ticks_leave_one_change_listener_and_none_once_the_loop_ends(self) -> None:
        """Failed ticks keep the one rebuilder, so listeners (and the rebuilders they would keep alive) do not pile up
        while the store keeps failing, and it stops following the change feed once the loop ends."""
        from tests.support.embedding_config import config_service

        config = config_service()
        before = len(config._change_listeners)
        listening: list[int] = []
        ticks = 0

        async def _tick(self: EntityIndexRebuilder) -> str:
            nonlocal ticks
            ticks += 1
            listening.append(len(config._change_listeners) - before)
            raise RuntimeError("db down")

        async def _sleep(_seconds: float) -> None:
            if ticks >= 6:
                raise asyncio.CancelledError

        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        container.entity_vector_store = AsyncMock(return_value=FakeStore())
        container.config_service = MagicMock(return_value=config)
        with patch.object(mod.asyncio, "sleep", _sleep), \
             patch.object(mod, "MODEL_CHECK_SECONDS", float("inf")), \
             patch.object(EntityIndexRebuilder, "tick", _tick), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, FakeGraph())

        assert listening == [1] * 6
        assert len(config._change_listeners) == before

    async def test_a_failed_tick_keeps_the_rebuilder_with_a_new_lock(self) -> None:
        """The rebuilder holds each org's setting and the changes announced for them: a new one would read every org's
        setting again, so a failed tick keeps it and hands it the new lock and the store as resolved now."""
        seen: list[tuple[EntityIndexRebuilder, object, object]] = []
        outcomes = iter([RuntimeError("db down"), "idle"])

        async def _tick(self: EntityIndexRebuilder) -> str:
            seen.append((self, self.lock, self.store))
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def _sleep(_seconds: float) -> None:
            if len(seen) >= 2:
                raise asyncio.CancelledError

        first, second = FakeStore(), FakeStore()
        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        container.entity_vector_store = AsyncMock(side_effect=[first, second])
        with patch.object(mod.asyncio, "sleep", _sleep), \
             patch.object(mod, "MODEL_CHECK_SECONDS", float("inf")), \
             patch.object(EntityIndexRebuilder, "tick", _tick), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, FakeGraph())

        (kept, lock_before, store_before), (again, lock_after, store_after) = seen
        assert again is kept
        assert lock_after is not lock_before
        assert (store_before, store_after) == (first, second)

    async def test_a_rebuilder_dropped_without_close_stops_listening_when_it_is_collected(self) -> None:
        import gc

        from tests.support.embedding_config import config_service

        config = config_service()
        before = len(config._change_listeners)
        for _ in range(5):
            EntityIndexRebuilder(
                logger=logging.getLogger("entity-index-test"), graph_provider=FakeGraph(), store=FakeStore(),
                lock=FakeLock(), config_service=config, extra_swept_collections={},
            )
        gc.collect()
        assert len(config._change_listeners) == before

    async def test_a_model_switch_ends_the_wait_early(self) -> None:
        """Recreating the collection promptly shortens the time every other
        store refuses entity calls after a switch."""
        store = FakeStore()
        store.embedding_config_version = AsyncMock(side_effect=["a", "a", "b"])  # type: ignore[method-assign]
        sleep = AsyncMock()
        with patch.object(mod.asyncio, "sleep", sleep):
            await mod._sleep_watching_model(store, mod.IDLE_INTERVAL_SECONDS)
        assert [c.args[0] for c in sleep.await_args_list] == [mod.MODEL_CHECK_SECONDS] * 2

    async def test_an_unreadable_config_does_not_end_the_wait(self) -> None:
        store = FakeStore()
        store.embedding_config_version = AsyncMock(side_effect=["a", None, None, None])  # type: ignore[method-assign]
        sleep = AsyncMock()
        with patch.object(mod.asyncio, "sleep", sleep):
            await mod._sleep_watching_model(store, 12.0)
        assert [c.args[0] for c in sleep.await_args_list] == [5.0, 5.0, 2.0]

    async def test_only_a_leader_tick_asks_to_recreate(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        assert await _rebuilder(graph, store, FakeLock(leader=False)).tick() == "not_leader"
        assert store.recreate_requests == []
        assert await _rebuilder(graph, store).tick() == "idle"
        assert store.recreate_requests == [True]

    async def test_the_shared_model_is_read_as_the_services_own_work_and_the_passes_are_not(self) -> None:
        """The fingerprint and the stamp have no org; unbound, they would read as a request that lost its org. The
        binding ends with them: a pass runs for the org it belongs to."""
        seen: dict[str, ModelCallContext | None] = {}

        class _Store(FakeStore):
            async def embedding_fingerprint(self, *, recreate: bool = False) -> str:
                seen["fingerprint"] = peek_call_context()
                return await super().embedding_fingerprint(recreate=recreate)

            async def collection_stamp(self) -> str:
                seen["stamp"] = peek_call_context()
                return await super().collection_stamp()

            async def recreate_stale_collection(self, org_id: str) -> None:
                seen["pass"] = peek_call_context()
                await super().recreate_stale_collection(org_id)

        graph = FakeGraph()
        graph.docs[ORGS]["org-1"] = _org()

        assert await _rebuilder(graph, _Store()).tick() == "taxonomy"

        for call in ("fingerprint", "stamp"):
            ctx = seen[call]
            assert ctx is not None, call
            assert (ctx.workload, ctx.principal.kind, ctx.principal.org_id) == (
                Workload.SYSTEM, PrincipalKind.SERVICE, "",
            )
        assert seen["pass"] is None

    async def test_store_unavailable_skips_the_tick(self) -> None:
        sleeps: list[float] = []

        async def _sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError

        tick = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("entity-index-test"))
        container.entity_vector_store = AsyncMock(side_effect=RuntimeError("no store"))
        with patch.object(mod.asyncio, "sleep", _sleep), \
             patch.object(EntityIndexRebuilder, "tick", tick), \
             patch.object(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=MagicMock())):
            with pytest.raises(asyncio.CancelledError):
                await mod.run_entity_index_rebuild_loop(container, FakeGraph())
        tick.assert_not_awaited()


class TestSameShapeAsIndexTime:
    """A projected point must equal what indexing writes, or the rebuild
    re-embeds every unchanged point instead of skipping it."""

    async def test_record_and_group_points_match_the_index_path_builders(self) -> None:
        from app.models.entities import EntityRecord

        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng ", "orgId": "org-1"}]
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name=" Q3 plan", group="g1")]
        await _run_until_idle(_rebuilder(graph, store))
        group, record = store.written()
        assert group == EntityRecord.for_record_group("g1", "Eng ", "org-1", "app-1")
        assert record == EntityRecord.for_record("r1", " Q3 plan", "org-1", "app-1", "g1")


class TestTaxonomyRaces:
    async def test_lost_lease_during_a_slow_membership_read_writes_nothing(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: TOPICS})
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": "A"}, {"_key": "t2", "name": "B"}]
        graph.membership[("topic", "t1")] = {"connectorIds": ["c1"], "recordGroupIds": []}
        assert await _rebuilder(graph, store, FakeLock(keep=False)).tick() == "taxonomy"
        assert store.upserts == [] and store.deletes == [] and graph.updates == []

    async def test_node_linked_between_reads_is_not_deleted(self) -> None:
        """Indexing wrote the point after the first read; deleting it would
        hide the entity until another of its records is indexed."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.TARGET: ORG_MARKER, EntityIndexState.PHASE: TOPICS})
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": "A"}, {"_key": "t2", "name": "B"}]
        reads = {"n": 0}
        real = graph.get_taxonomy_entity_membership

        async def _membership(refs: list[dict], org_id: str, transaction: str | None = None) -> dict:
            reads["n"] += 1
            if reads["n"] == 2:
                graph.membership[("topic", "t1")] = {"connectorIds": ["c9"], "recordGroupIds": []}
            return await real(refs, org_id)

        graph.get_taxonomy_entity_membership = _membership
        await _rebuilder(graph, store).tick()
        assert store.deletes == [("org-1", "topic", ["t2"])]

    async def test_taxonomy_pages_are_capped(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org()
        await _rebuilder(graph, store, page_size=1000).tick()
        assert graph.page_calls[0][3] == TAXONOMY_PAGE_SIZE


class TestSweepScanFailures:
    async def test_scroll_failure_is_counted_and_the_sweep_eventually_moves_on(self) -> None:
        """Redis refuses offsets past 10,000; an uncounted failure would keep
        this org first in line for ever."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.docs[ORGS]["org-2"] = _org("org-2", **{EntityIndexState.STATE: ORG_MARKER})
        store.page_entity_points = AsyncMock(side_effect=RuntimeError("offset beyond 10000"))
        rebuilder = _rebuilder(graph, store)
        for _ in range(MAX_ATTEMPTS):
            with pytest.raises(RuntimeError):
                await rebuilder.tick()
        assert graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] == NOW
        store.page_entity_points = AsyncMock(return_value=([], None))
        assert await rebuilder.tick() == "sweep"
        assert graph.docs[ORGS]["org-2"][EntityIndexState.SWEPT_AT] == NOW

    async def test_a_delete_failure_is_counted_and_the_sweep_eventually_moves_on(self) -> None:
        """A delete one backend always rejects must not keep this org first
        in line for ever, as a scan failure must not."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
        graph.docs[ORGS]["org-2"] = _org("org-2", **{EntityIndexState.STATE: ORG_MARKER})
        store.page_entity_points = AsyncMock(return_value=([_point("topic", "t-gone")], None))
        store.delete_entities = AsyncMock(side_effect=RuntimeError("delete-by-query rejected"))
        rebuilder = _rebuilder(graph, store)
        for attempt in range(1, MAX_ATTEMPTS):
            with pytest.raises(RuntimeError):
                await rebuilder.tick()
            assert graph.docs[ORGS]["org-1"][EntityIndexState.SWEEP_FAILURES] == attempt
        with pytest.raises(RuntimeError):
            await rebuilder.tick()
        assert graph.docs[ORGS]["org-1"][EntityIndexState.SWEPT_AT] == NOW
        store.page_entity_points = AsyncMock(return_value=([], None))
        assert await rebuilder.tick() == "sweep"
        assert graph.docs[ORGS]["org-2"][EntityIndexState.SWEPT_AT] == NOW


class TestAModelSwitchReRunsThePasses:
    """With the real store over the real config service: switching model in
    the admin UI changes the marker on the next tick, so every pass re-runs
    and rewrites the points with the new model. Before, the store kept the
    model it started with, so the marker never moved (nightly 37229085638)."""

    async def test_points_are_rewritten_with_the_new_model(self) -> None:
        from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
        from app.modules.transformers.entity_vectorstore import (
            EMBEDDING_MODEL_FIELD,
            EntityVectorStore,
        )
        from tests.support.embedding_config import (
            config_service,
            embedding_config,
            switch_embedding_model,
        )
        from tests.support.entity_vector_db import (
            FakeEmbeddingModel,
            FakeEntityVectorDB,
            embedding_models,
        )

        bge, small = FakeEmbeddingModel(1.0, 4), FakeEmbeddingModel(2.0, 6)
        db, config = FakeEntityVectorDB(), config_service()
        store = EntityVectorStore(
            logger=logging.getLogger("entity-index-test"), config_service=config,
            vector_db_service=db, recreate_on_dimension_mismatch=True,
        )
        graph = FakeGraph()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name="Q3 plan", group=None)]

        with embedding_models({"text-embedding-3-small": small}), \
                patch("app.utils.llm.get_default_embedding_model", return_value=bge):
            await _run_until_idle(_rebuilder(graph, store))
            first_stamp = db.stamp
            old = entity_index_marker(f"default:{DEFAULT_EMBEDDING_MODEL}:4", first_stamp)
            assert first_stamp and graph.docs[APPS]["app-1"][EntityIndexState.STATE] == old

            await switch_embedding_model(config, embedding_config("openAI", "text-embedding-3-small"))
            outcomes = await _run_until_idle(_rebuilder(graph, store))

        # Recreated for the new model, so stamped anew.
        assert db.stamp and db.stamp != first_stamp
        new = entity_index_marker("openAI:text-embedding-3-small:6", db.stamp)
        assert "connector" in outcomes
        assert graph.docs[APPS]["app-1"][EntityIndexState.STATE] == new
        (point,) = db.entity_points.values()
        assert point.payload["metadata"][EMBEDDING_MODEL_FIELD] == "openAI:text-embedding-3-small:6"
        assert point.dense_vector == small.embed_query("Q3 plan")

    async def test_a_stale_replica_cannot_overwrite_what_the_leader_refilled(self) -> None:
        """Two indexing replicas over one collection. The leader switches,
        recreates and refills; the other missed the notification and still
        embeds with the old model. Its write lands after the pass has moved
        past the row, so the pass would never repair it."""
        from app.models.entities import EntityRecord
        from app.modules.transformers.entity_vectorstore import (
            EMBEDDING_MODEL_FIELD,
            EntityVectorStore,
        )
        from tests.support.embedding_config import (
            another_process,
            config_service,
            embedding_config,
            switch_embedding_model,
        )
        from tests.support.entity_vector_db import (
            FakeEmbeddingModel,
            FakeEntityVectorDB,
            embedding_models,
        )

        small, ada = FakeEmbeddingModel(2.0, 6), FakeEmbeddingModel(3.0, 6)
        db, config_a = FakeEntityVectorDB(), config_service(embedding_config("openAI", "text-embedding-3-small"))
        config_b = another_process(config_a)

        def _replica(config: Any) -> EntityVectorStore:  # noqa: ANN401
            return EntityVectorStore(
                logger=logging.getLogger("entity-index-test"), config_service=config,
                vector_db_service=db, recreate_on_dimension_mismatch=True,
            )

        leader, other = _replica(config_a), _replica(config_b)
        graph = FakeGraph()
        graph.docs[APPS]["app-1"] = _app()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name="Q3 plan", group=None)]
        models = {"text-embedding-3-small": small, "text-embedding-ada-002": ada}
        with embedding_models(models), patch("app.utils.llm.get_default_embedding_model"):
            await _run_until_idle(_rebuilder(graph, leader))
            await other.embedding_fingerprint()

            await switch_embedding_model(config_a, embedding_config("openAI", "text-embedding-ada-002"))
            await _run_until_idle(_rebuilder(graph, leader))
            await other.upsert_entities_batch(
                [EntityRecord.for_record("r1", "Q3 plan", "org-1", "app-1", None)], merge_membership=False,
            )

        assert graph.docs[APPS]["app-1"][EntityIndexState.STATE] == entity_index_marker(
            "openAI:text-embedding-ada-002:6", db.stamp,
        )
        (point,) = db.entity_points.values()
        assert point.payload["metadata"][EMBEDDING_MODEL_FIELD] == "openAI:text-embedding-ada-002:6"
        assert point.dense_vector == ada.embed_query("Q3 plan")


class TestTheStampIsPartOfTheMarker:
    """A document is done only for the collection it was projected into. The
    store's stamp goes when that collection's points go, so documents done
    under another stamp, or under none, are due again."""

    @staticmethod
    def _done(graph: FakeGraph, marker: str) -> None:
        # The org pass has its own version, so its marker differs from the app's.
        org_marker = marker.replace(f"v{ENTITY_INDEX_VERSION}", f"v{ORG_PASS_VERSION}", 1)
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.STATE: marker, EntityIndexState.TARGET: marker, EntityFacetsState.STATE: ENTITY_FACETS_MARKER,
        })
        graph.docs[ORGS]["org-1"] = _org(**{
            EntityIndexState.STATE: org_marker, EntityIndexState.TARGET: org_marker, EntityIndexState.SWEPT_AT: NOW,
        })
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name="Q3 plan")]
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": "Billing"}]
        graph.membership[("topic", "t1")] = {"connectorIds": ["app-1"], "recordGroupIds": ["g1"]}

    async def test_documents_done_under_another_stamp_are_projected_again(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        self._done(graph, entity_index_marker(FP, "sold"))
        store.stamp = "snew"

        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert "connector" in outcomes and "taxonomy" in outcomes
        assert {(e.entity_type, e.entity_id) for e in store.written()} == {
            (EntityType.RECORD, "r1"), (EntityType.TOPIC, "t1"),
        }
        assert graph.docs[APPS]["app-1"][EntityIndexState.STATE] == entity_index_marker(FP, "snew")
        assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == entity_index_marker(
            FP, "snew", version=ORG_PASS_VERSION,
        )

    async def test_documents_done_before_there_were_stamps_are_projected_again(self) -> None:
        """Every deployment once, on upgrade: it cannot be known whether an
        earlier cleanup emptied its collection, since indexing has written
        points to it since."""
        graph, store = FakeGraph(), FakeStore()
        self._done(graph, MARKER)
        store.stamp = "sfirst"

        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert "connector" in outcomes and "taxonomy" in outcomes

    async def test_documents_done_under_the_same_stamp_are_left_alone(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        self._done(graph, entity_index_marker(FP, "s1"))
        store.stamp = "s1"
        rebuilder = _rebuilder(graph, store)

        assert [await rebuilder.tick() for _ in range(5)] == ["idle"] * 5

        assert store.stamp_reads == 5
        assert store.written() == [] and graph.updates == []

    async def test_a_pass_under_way_starts_over_under_a_new_stamp(self) -> None:
        """Its cursor counts rows projected into the collection that is gone."""
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app(**{
            EntityIndexState.TARGET: entity_index_marker(FP, "sold"),
            EntityIndexState.PHASE: RECORDS, EntityIndexState.AFTER_KEY: "r1",
        })
        graph.sources[(RECORDS, "app-1")] = [_rec("r1"), _rec("r2")]
        store.stamp = "snew"

        await _rebuilder(graph, store).tick()

        assert graph.page_calls[0][:3] == (GROUPS, "app-1", None)

    async def test_a_replica_that_is_not_leader_does_not_read_the_stamp(self) -> None:
        """Reading it writes one when there is none."""
        graph, store = FakeGraph(), FakeStore()
        self._done(graph, MARKER)

        assert await _rebuilder(graph, store, FakeLock(leader=False)).tick() == "not_leader"

        assert store.stamp_reads == 0

    async def test_a_stamp_that_cannot_be_read_fails_the_tick(self) -> None:
        """Without it there is no marker to compare the documents against."""
        graph, store = FakeGraph(), FakeStore()
        self._done(graph, MARKER)
        store.collection_stamp = AsyncMock(side_effect=RuntimeError("vector db down"))

        with pytest.raises(RuntimeError, match="vector db down"):
            await _rebuilder(graph, store).tick()

        assert graph.updates == [] and store.written() == []


class TestACollectionEmptiedFromOutside:
    """With the real store. "Delete all embeddings" dropped the entities
    collection with the records one on some deployments, and nothing rebuilt
    it: every document still said done, until the embedding model changed."""

    @staticmethod
    def _deployment() -> tuple[Any, Any, FakeGraph, EntityIndexRebuilder]:
        from app.modules.transformers.entity_vectorstore import EntityVectorStore
        from tests.support.embedding_config import config_service
        from tests.support.entity_vector_db import FakeEntityVectorDB

        db = FakeEntityVectorDB()
        store = EntityVectorStore(
            logger=logging.getLogger("entity-index-test"), config_service=config_service(),
            vector_db_service=db, recreate_on_dimension_mismatch=True,
        )
        graph = FakeGraph()
        graph.docs[APPS]["app-1"] = _app()
        graph.docs[ORGS]["org-1"] = _org()
        graph.sources[(RECORDS, "app-1")] = [_rec("r1", name="Q3 plan", group=None)]
        graph.sources[(TOPICS, "org-1")] = [{"_key": "t1", "name": "Billing"}]
        graph.membership[("topic", "t1")] = {"connectorIds": ["app-1"], "recordGroupIds": []}
        graph.nodes[TOPICS] = {"t1": {"orgId": "org-1"}}
        return db, store, graph, _rebuilder(graph, store)

    @staticmethod
    def _default_model() -> Any:  # noqa: ANN401
        from tests.support.entity_vector_db import FakeEmbeddingModel

        return patch("app.utils.llm.get_default_embedding_model", return_value=FakeEmbeddingModel(1.0, 4),
        )

    @staticmethod
    def _names(db: Any) -> set[str]:  # noqa: ANN401
        return {point.payload["metadata"]["name"] for point in db.entity_points.values()}

    async def test_a_collection_dropped_under_the_running_store_is_created_again_and_refilled(self) -> None:
        with self._default_model():
            db, _, _, rebuilder = self._deployment()
            await _run_until_idle(rebuilder)
            assert self._names(db) == {"Q3 plan", "Billing"}

            await db.delete_collection("entities")
            outcomes = await _run_until_idle(rebuilder)

        assert "connector" in outcomes and "taxonomy" in outcomes
        assert db.dimension == 4
        assert self._names(db) == {"Q3 plan", "Billing"}

    async def test_taxonomy_comes_back_when_reindexing_has_already_written_record_points(self) -> None:
        """What a deployment looks like after the old cleanup and the reindex
        that follows it: the collection recreated, the record points written
        again by indexing, every app and org still done, and no taxonomy. A
        count of its points says nothing is missing."""
        from app.models.entities import EntityRecord

        with self._default_model():
            db, store, _, rebuilder = self._deployment()
            await _run_until_idle(rebuilder)

            await db.delete_collection("entities")
            db.dimension = 4
            await store.upsert_entities_batch(
                [EntityRecord.for_record("r1", "Q3 plan", "org-1", "app-1", None)], merge_membership=False,
            )
            assert self._names(db) == {"Q3 plan"}
            outcomes = await _run_until_idle(rebuilder)

        assert "taxonomy" in outcomes
        assert self._names(db) == {"Q3 plan", "Billing"}

    async def test_a_deployment_from_before_stamps_is_projected_once_more_on_upgrade(self) -> None:
        from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL

        fingerprint = f"default:{DEFAULT_EMBEDDING_MODEL}:4"
        with self._default_model():
            db, _, graph, rebuilder = self._deployment()
            await _run_until_idle(rebuilder)
            db.points = dict(db.entity_points)
            for collection, key, version in ((APPS, "app-1", ENTITY_INDEX_VERSION), (ORGS, "org-1", ORG_PASS_VERSION)):
                legacy = entity_index_marker(fingerprint, version=version)
                graph.docs[collection][key][EntityIndexState.STATE] = legacy
                graph.docs[collection][key][EntityIndexState.TARGET] = legacy

            first = await _run_until_idle(rebuilder)
            second = await _run_until_idle(rebuilder)

        assert "connector" in first and "taxonomy" in first
        assert second == ["idle"]
        assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == entity_index_marker(
            fingerprint, db.stamp, version=ORG_PASS_VERSION,
        )

    async def test_a_deployment_with_nothing_to_index_is_stamped_once(self) -> None:
        """No point is ever written, and the collection must still not read
        as emptied on every later tick."""
        with self._default_model():
            db, _, graph, rebuilder = self._deployment()
            graph.sources.clear()
            await _run_until_idle(rebuilder)
            stamp, updates = db.stamp, len(graph.updates)

            outcomes = [await rebuilder.tick() for _ in range(30)]

        assert outcomes == ["idle"] * 30
        assert db.stamp == stamp and db.entity_points == {}
        assert len(graph.updates) == updates


class TestPerOrgCollections:
    """A store that keeps a collection per org recreates one another model
    wrote only when asked for that org; the rebuild asks for the org it is
    about to project or sweep, and no other."""

    async def test_a_connector_page_checks_the_org_of_its_rows(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[APPS]["app-1"] = _app()
        graph.docs[ORGS]["org-2"] = _done_org("org-2")
        graph.sources[(GROUPS, "app-1")] = [{"_key": "g1", "name": "Eng", "orgId": "org-1"}]

        await _rebuilder(graph, store).tick()

        assert store.stale_checks == ["org-1"]

    async def test_a_taxonomy_page_and_a_sweep_check_their_own_org(self) -> None:
        graph, store = FakeGraph(), FakeStore()
        graph.docs[ORGS]["org-1"] = _org()
        graph.docs[ORGS]["org-2"] = _done_org("org-2")

        outcomes = await _run_until_idle(_rebuilder(graph, store))

        assert "taxonomy" in outcomes and outcomes[-2] == "sweep"
        assert set(store.stale_checks) == {"org-1"}
