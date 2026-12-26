"""The classify write reads everything first, locks the record, writes its edges into shared taxonomy nodes in one collection
order for every record (the node most records share, a language, at the end), and writes its status last.

On Neo4j, a MERGE that creates an edge (or a delete of one) holds an exclusive lock on both end nodes until the transaction ends. A
category, language or topic node is shared by many records, so every graph call the transaction makes after its first such write is
time other records' classify writes wait for that node (linux scale run: edge writes p95 7.4 s, max 53 s, with each call ~0.6 s on a
lagging loop).
"""

from functools import partial
from itertools import product
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store import graph_data_store as gds
from app.models.blocks import SemanticMetadata
from app.modules.entity_resolution.models import (
    CATEGORY,
    LANGUAGE,
    SUBCATEGORY_1,
    TOPIC,
    EntityResolution,
    ResolutionMode,
    ResolvedEntity,
    TaxonomyKind,
)
from app.modules.entity_resolution.normalizer import normalize_name
from app.modules.transformers import graphdb
from app.modules.transformers.graphdb import GraphDBTransformer

ORG = "org-1"
RECORD = "rec-1"
NOW = 1_700_000_000_000
RECORDS = CollectionNames.RECORDS.value
_EDGE_WRITES = {"batch_create_edges", "batch_delete_edges"}


def _metadata() -> SemanticMetadata:
    return SemanticMetadata(
        summary="s", categories=["Drivers"], sub_category_level_1="GPU", languages=["C"], topics=["Memory", "DRM"],
        departments=["Engineering"],
    )


def _resolved(kind: TaxonomyKind, name: str) -> ResolvedEntity:
    # the same node keys as the legacy lookup below, so records of both modes share their nodes
    return ResolvedEntity(kind=kind, key=f"k-{name}", name=name, normalized=normalize_name(name), is_new=False, decision="exact",
                          extracted_names=[name])


def _resolution() -> EntityResolution:
    resolution = EntityResolution(org_id=ORG, mode=ResolutionMode.APPLY)
    for kind, name in ((CATEGORY, "Drivers"), (SUBCATEGORY_1, "GPU"), (LANGUAGE, "C"), (TOPIC, "Memory"), (TOPIC, "DRM")):
        resolution.add(_resolved(kind, name))
    return resolution


class _World:
    """A transaction store that records each call, and each edge write with its collection and edges."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, hierarchy_exists: bool = False, edge_error: str | None = None) -> None:
        monkeypatch.setattr(graphdb, "get_epoch_timestamp_in_ms", lambda: NOW)
        monkeypatch.setattr(gds, "_retry_delay", lambda _attempt: 0)
        self.calls: list[str] = []
        self.writes: list[tuple[str, str, list[dict]]] = []
        self._edge_error = edge_error
        tx = MagicMock()
        tx.get_record_by_key = self._call("get_record_by_key", {"_key": RECORD, "orgId": ORG})
        tx.get_edges_from_node_with_target_name = self._call("get_edges_from_node_with_target_name", self._existing_edges)
        tx.get_nodes_by_filters = self._call("get_nodes_by_filters", self._nodes)
        tx.get_edge = self._call("get_edge", {"_key": "e-1"} if hierarchy_exists else None)
        tx.batch_upsert_nodes = self._call("batch_upsert_nodes")
        tx.lock_record_if_present = self._call("lock_record_if_present", True)
        tx.batch_update_nodes = self._call("batch_update_nodes", True)
        tx.batch_create_edges = self._call("batch_create_edges", self._edge_write("create"))
        tx.batch_delete_edges = self._call("batch_delete_edges", self._edge_write("delete"))

        transaction = AsyncMock()
        transaction.__aenter__ = AsyncMock(return_value=tx)
        transaction.__aexit__ = AsyncMock(return_value=False)
        provider = AsyncMock()
        provider.is_write_conflict = MagicMock(side_effect=lambda e: str(e) == "write conflict")
        store = MagicMock()
        store.graph_provider = provider
        store.logger = MagicMock()
        store.transaction = MagicMock(return_value=transaction)
        store.execute_idempotent_in_transaction = partial(gds.GraphDataStore.execute_idempotent_in_transaction, store)
        self.transformer = GraphDBTransformer(provider, MagicMock())
        self.transformer.graph_data_store = store

    def _call(self, name: str, answer: Any = None) -> AsyncMock:  # noqa: ANN401
        async def run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self.calls.append(name)
            return answer(*args, **kwargs) if callable(answer) else answer
        return AsyncMock(side_effect=run)

    @staticmethod
    def _existing_edges(_record_from: str, collection: str, **_: Any) -> list[dict]:  # noqa: ANN401
        # a topic the new classification drops: its delete locks that topic node too
        return [{"_to": "topics/t-old", "name": "Old"}] if collection == CollectionNames.BELONGS_TO_TOPIC.value else []

    @staticmethod
    def _nodes(_collection: str, filters: dict, **_: Any) -> list[dict]:  # noqa: ANN401
        name = filters.get("departmentName") or filters["name"]
        return [{"id": f"k-{name}", "name": name}]

    def _edge_write(self, op: str):  # noqa: ANN202
        def write(edges: list[dict], collection: str, *_: Any, **__: Any) -> Any:  # noqa: ANN401
            if self._edge_error:
                error, self._edge_error = self._edge_error, None
                raise RuntimeError(error)
            self.writes.append((op, collection, edges))
            return True if op == "create" else len(edges)
        return write

    async def classify(self, *, write_status: bool, resolution: EntityResolution | None) -> None:
        if write_status:
            await self.transformer.save_metadata_to_db(RECORD, _metadata(), "vr-1", resolution=resolution)
        else:
            await self.transformer.write_taxonomy(RECORD, _metadata(), resolution=resolution)


def _to_record(to: str, spelled: bool) -> dict:
    collection, key = to.split("/")
    edge = {"from_id": RECORD, "from_collection": RECORDS, "to_id": key, "to_collection": collection, "createdAtTimestamp": NOW}
    if spelled:
        name = key.split("-", 1)[1]
        edge.update(extractedName=name, extractedNames=[name])
    return edge


def _expected_writes(resolved: bool) -> list[tuple[str, str, list[dict]]]:
    """Every edge write of the fixed input, in the order the write makes them (hierarchy edge missing)."""
    inter_category = [] if resolved else [(
        "create", CollectionNames.INTER_CATEGORY_RELATIONS.value,
        [{"from_id": "k-GPU", "from_collection": CollectionNames.SUBCATEGORIES1.value, "to_id": "k-Drivers",
          "to_collection": CollectionNames.CATEGORIES.value, "createdAtTimestamp": NOW}],
    )]
    return [
        ("create", CollectionNames.BELONGS_TO_TOPIC.value, [_to_record("topics/k-DRM", resolved), _to_record("topics/k-Memory", resolved)]),
        ("delete", CollectionNames.BELONGS_TO_TOPIC.value,
         [{"from_id": RECORD, "from_collection": RECORDS, "to_id": "t-old", "to_collection": "topics"}]),
        *inter_category,
        ("create", CollectionNames.BELONGS_TO_CATEGORY.value,
         [_to_record("categories/k-Drivers", resolved), _to_record("subcategories1/k-GPU", resolved)]),
        ("create", CollectionNames.BELONGS_TO_DEPARTMENT.value, [_to_record("departments/k-Engineering", False)]),
        ("create", CollectionNames.BELONGS_TO_LANGUAGE.value, [_to_record("languages/k-C", resolved)]),
    ]


def _locked_nodes(writes: list[tuple[str, str, list[dict]]]) -> list[set[str]]:
    """Per edge write, the shared nodes it locks: both ends of an edge, except this record."""
    return [
        {f"{e[side + '_collection']}/{e[side + '_id']}" for e in edges for side in ("from", "to")} - {f"{RECORDS}/{RECORD}"}
        for _op, _collection, edges in writes
    ]


def _first_lock_before(locks: list[set[str]]) -> set[tuple[str, str]]:
    """(a, b) where the write first locks a in an earlier statement than b."""
    first: dict[str, int] = {}
    for i, nodes in enumerate(locks):
        for node in nodes:
            first.setdefault(node, i)
    return {(a, b) for a in first for b in first if first[a] < first[b]}


_MODES = pytest.mark.parametrize("resolved", [False, True], ids=["no_resolution", "resolution"])
_STATUS = pytest.mark.parametrize("write_status", [False, True], ids=["write_taxonomy", "save_metadata_to_db"])


@pytest.mark.asyncio
@_MODES
@_STATUS
async def test_no_read_follows_the_first_shared_edge_write(monkeypatch, resolved: bool, write_status: bool) -> None:
    world = _World(monkeypatch)
    await world.classify(write_status=write_status, resolution=_resolution() if resolved else None)

    first = min(i for i, name in enumerate(world.calls) if name in _EDGE_WRITES)
    after = world.calls[first:]
    if write_status:
        assert after.pop() == "batch_update_nodes", world.calls      # the status write is the last call
    assert set(after) <= _EDGE_WRITES, world.calls
    assert "lock_record_if_present" in world.calls[:first]
    assert world.calls.count("get_edges_from_node_with_target_name") == 4      # every collection is still reconciled


@pytest.mark.asyncio
@_MODES
async def test_edge_writes_go_hottest_node_last(monkeypatch, resolved: bool) -> None:
    world = _World(monkeypatch)
    await world.classify(write_status=True, resolution=_resolution() if resolved else None)
    assert world.writes == _expected_writes(resolved)


@pytest.mark.asyncio
@_MODES
async def test_the_edges_written_are_the_same_whatever_their_order(monkeypatch, resolved: bool) -> None:
    """A guard (passes on main too): the reorder changes when each edge is written, not which edges or with what."""
    world = _World(monkeypatch)
    await world.classify(write_status=True, resolution=_resolution() if resolved else None)
    assert sorted(map(repr, world.writes)) == sorted(map(repr, _expected_writes(resolved)))


@pytest.mark.asyncio
async def test_every_record_locks_shared_nodes_in_one_order(monkeypatch) -> None:
    """Two records never lock two shared nodes in opposite orders (each would wait for the other: a deadlock), whatever the
    resolution mode and whether the category hierarchy edge is there yet."""
    orders: dict[str, set[tuple[str, str]]] = {}
    for resolved, hierarchy_exists in product([False, True], [False, True]):
        world = _World(monkeypatch, hierarchy_exists=hierarchy_exists)
        await world.classify(write_status=True, resolution=_resolution() if resolved else None)
        orders[f"resolved={resolved},hierarchy_exists={hierarchy_exists}"] = _first_lock_before(_locked_nodes(world.writes))

    inverted = [
        (one, other, a, b)
        for one, other in product(orders, orders) for a, b in orders[one] if (b, a) in orders[other]
    ]
    assert not inverted, inverted


@pytest.mark.asyncio
async def test_a_write_conflict_on_the_first_edge_write_plans_again(monkeypatch) -> None:
    world = _World(monkeypatch, edge_error="write conflict")
    await world.classify(write_status=True, resolution=None)

    assert world.calls.count("get_record_by_key") == 2
    assert world.calls.count("get_edges_from_node_with_target_name") == 8      # the second attempt reads every collection again
    second = world.calls.index("get_record_by_key", 1)
    first_edge = second + min(i for i, name in enumerate(world.calls[second:]) if name in _EDGE_WRITES)
    assert set(world.calls[first_edge:-1]) <= _EDGE_WRITES, world.calls
    assert world.writes == _expected_writes(False)


@pytest.mark.asyncio
async def test_a_failed_edge_write_leaves_the_status_unwritten(monkeypatch) -> None:
    """Where each statement commits on its own (Neo4j with NEO4J_EXPLICIT_TRANSACTIONS=false) nothing rolls a status write back, so
    COMPLETED is written only once every edge write has succeeded."""
    world = _World(monkeypatch, edge_error="the server went away")
    with pytest.raises(RuntimeError):
        await world.classify(write_status=True, resolution=None)
    assert "batch_create_edges" in world.calls
    assert "batch_update_nodes" not in world.calls
