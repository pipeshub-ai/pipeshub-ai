"""What a first index costs the vector store in membership writes.

A first index binds the record's membership (connectorIds, recordGroupIds, rootRecordGroupIds) before it embeds, and every
point is upserted with it. The resync after the write recomputes the membership from the graph. When the write covered the
whole record (``WriteCoverage.full``) and the graph still says what the points were written with, the filtered
``set_payload`` rewrites every point with what it already holds. When the graph changed in between, the rewrite is what
corrects the points, and it must stay.

The real ``index_documents``, ``_bind_membership`` and ``_resync_membership_after_write`` run over the in-memory vector
service; the graph is a dict.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core import org_context
from app.modules.indexing.embed_resume import end_attempt, mark_fresh_vrid
from app.modules.transformers.vectorstore import VectorStore, WriteCoverage
from app.services.vector_db.collection_locator import StaticCollectionLocator
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.membership import (
    mark_scope_stale,
    reset_membership_context,
    set_membership_context,
    sync_vector_membership,
    vector_point_payload,
)
from tests.unit.modules.transformers.test_vectorstore_resume import (
    COLL,
    ORG,
    RECORD,
    VRID,
    Chain,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

_WRITES = ("upsert_points", "set_payload", "overwrite_payload", "delete_points", "update_payload_by_ids", "update_payloads_by_ids")


class MembershipGraph:
    """One record of one connector in one group; ``move`` changes its group, as a move between folders does."""

    def __init__(self) -> None:
        self.node: dict[str, Any] = {
            "_key": RECORD, "id": RECORD, "orgId": ORG, "virtualRecordId": VRID,
            "connectorId": "conn-1", "recordGroupId": "rg-1", "rootRecordGroupId": "rg-root",
        }
        self.writes: list[dict[str, Any]] = []
        #: Run before the n-th ``upsert_points`` call (1-based) reaches the store: what happens while the record embeds.
        self.before_upsert: dict[int, Callable[[], Awaitable[None]]] = {}

    def move(self, group: str) -> None:
        self.node["recordGroupId"] = group

    async def get_document(self, key: str, collection: str, **_kw: Any) -> dict[str, Any] | None:  # noqa: ANN401
        return dict(self.node) if key == RECORD else None

    async def update_node(self, key: str, collection: str, fields: dict[str, Any], transaction: Any = None) -> bool:  # noqa: ANN401
        self.writes.append(dict(fields))
        self.node.update(fields)
        return True

    async def get_records_by_virtual_record_id(self, vrid: str, **_kw: Any) -> list[str]:  # noqa: ANN401
        return [RECORD] if vrid == VRID else []

    async def get_edges_from_node(self, node_id: str, edge: str, **_kw: Any) -> list[dict[str, str]]:  # noqa: ANN401
        if node_id == f"{CollectionNames.RECORDS.value}/{RECORD}":
            return [{"_to": f"{CollectionNames.RECORD_GROUPS.value}/{self.node['recordGroupId']}"}]
        return []


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    end_attempt()
    with org_context.for_org(ORG, job="test"):
        yield
    end_attempt()
    mark_fresh_vrid(None)


async def _chain(graph: MembershipGraph) -> tuple[Chain, Counter[str]]:
    """The resume tests' chain with the real membership bind and resync, and every write to the store counted."""
    chain = Chain(items=30)
    chain.graph = graph  # type: ignore[assignment]
    await chain.start()
    store = chain.store
    store._bind_membership = VectorStore._bind_membership.__get__(store)  # type: ignore[method-assign]
    store._resync_membership_after_write = VectorStore._resync_membership_after_write.__get__(store)  # type: ignore[method-assign]
    store.collection_locator = StaticCollectionLocator([COLL])
    calls: Counter[str] = Counter()
    db = chain.db
    for name in _WRITES:
        real = getattr(db, name)

        async def counted(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:  # noqa: ANN401
            calls[_name] += 1
            hook = graph.before_upsert.get(calls[_name]) if _name == "upsert_points" else None
            if hook is not None:
                await hook()
            return await _real(*args, **kwargs)

        setattr(db, name, counted)
    return chain, calls


async def _first_index(chain: Chain) -> None:
    container = await chain.parse()
    chain.store_blob(container, "rev1")
    mark_fresh_vrid(VRID)
    assert await chain.store.index_documents(container, ORG, RECORD, VRID) is True


def _memberships(chain: Chain) -> set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]]:
    return {
        (tuple(p.payload[CONNECTOR_IDS_FIELD]), tuple(p.payload[RECORD_GROUP_IDS_FIELD]), tuple(p.payload[ROOT_RECORD_GROUP_IDS_FIELD]))
        for p in chain.db.collections[COLL].values()
    }


@pytest.mark.asyncio
async def test_a_first_full_index_with_unchanged_membership_rewrites_no_payload() -> None:
    # Fails on main: the resync set_payloads every point of the record with the arrays the upsert just wrote.
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    await _first_index(chain)
    assert calls["upsert_points"] >= 2  # one call per embedding batch: 30 rows in batches of 20
    assert _memberships(chain) == {(("conn-1",), ("rg-1",), ("rg-root",))}
    assert calls["set_payload"] == 0, f"redundant membership rewrite: {dict(calls)}"


@pytest.mark.asyncio
async def test_a_move_while_embedding_is_still_written_after_the_upsert() -> None:
    # Guard (passes on main and must keep passing): the record moves to another group after its membership was bound and
    # before its points land. The upsert writes the old group; the resync must write the new one.
    graph = MembershipGraph()
    chain, calls = await _chain(graph)

    async def move() -> None:
        graph.move("rg-2")

    graph.before_upsert[1] = move
    await _first_index(chain)
    assert calls["set_payload"] == 1
    assert _memberships(chain) == {(("conn-1",), ("rg-2",), ("rg-root",))}


def _move_with_its_sync(chain: Chain, graph: MembershipGraph, *groups: str) -> Callable[[], Awaitable[None]]:
    """Moves the record through ``groups``, each move followed by the sync its event runs (here, while the record embeds)."""

    async def run() -> None:
        for group in groups:
            graph.move(group)
            await sync_vector_membership(chain.db, chain.store.collection_locator, graph, VRID, None)

    return run


@pytest.mark.asyncio
async def test_a_move_and_its_sync_between_two_batches_leave_every_point_in_the_new_group() -> None:
    # Guard: the move's sync rewrites the first batch; the second batch still lands with the group bound before the move,
    # so the resync sees the graph differ from what was upserted and writes the new group over every point.
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    graph.before_upsert[2] = _move_with_its_sync(chain, graph, "rg-2")
    await _first_index(chain)
    assert calls["set_payload"] == 2  # the move's sync, then the resync
    assert _memberships(chain) == {(("conn-1",), ("rg-2",), ("rg-root",))}


@pytest.mark.asyncio
async def test_a_move_and_a_move_back_between_batches_end_in_the_first_group_without_a_resync_write() -> None:
    # Fails on main (3 writes): both moves' syncs ran, the graph is back to what was upserted, so the resync has nothing to write.
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    graph.before_upsert[2] = _move_with_its_sync(chain, graph, "rg-2", "rg-1")
    await _first_index(chain)
    assert calls["set_payload"] == 2  # the two moves' syncs only
    assert _memberships(chain) == {(("conn-1",), ("rg-1",), ("rg-root",))}


@pytest.mark.asyncio
async def test_a_move_back_whose_sync_is_still_queued_leaves_the_points_split_until_that_sync_runs() -> None:
    # Known limitation, pinned: the move's sync rewrote the first batch to rg-2 before the second batch landed; the move back
    # happened, but its sync event is still queued when the resync reads the graph. The graph again says what was upserted, so
    # the resync writes nothing and the first batch keeps rg-2 until the queued sync runs (main's resync rewrote it at once).
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    move = _move_with_its_sync(chain, graph, "rg-2")

    async def move_then_back_with_its_sync_queued() -> None:
        await move()
        graph.move("rg-1")

    graph.before_upsert[2] = move_then_back_with_its_sync_queued
    await _first_index(chain)
    assert calls["set_payload"] == 1  # the first move's sync only
    assert _memberships(chain) == {(("conn-1",), ("rg-2",), ("rg-root",)), (("conn-1",), ("rg-1",), ("rg-root",))}
    await sync_vector_membership(chain.db, chain.store.collection_locator, graph, VRID, None)  # the queued sync
    assert _memberships(chain) == {(("conn-1",), ("rg-1",), ("rg-root",))}


@pytest.mark.asyncio
async def test_a_first_index_with_an_exact_scope_stamp_writes_no_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails on main: with scope fields on, the resync wrote the stamp and the membership again over what the upsert stamped.
    from app.modules.transformers import vectorstore
    from app.services.permissions.scope_fields import ScopeFields
    from app.services.vector_db import membership

    monkeypatch.setenv("ACL_SCOPE_FIELDS", "on")
    fields = AsyncMock(return_value=ScopeFields.container())
    monkeypatch.setattr(vectorstore, "scope_fields_for_state", fields)
    monkeypatch.setattr(membership, "scope_fields_for_state", fields)
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    await _first_index(chain)
    assert calls["set_payload"] == 0, dict(calls)
    assert {ScopeFields.from_payload(p.payload) for p in chain.db.collections[COLL].values()} == {ScopeFields.container()}
    assert _memberships(chain) == {(("conn-1",), ("rg-1",), ("rg-root",))}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coverage",
    [None, WriteCoverage(vrid="vr-other", collection=COLL, full=True), WriteCoverage(vrid=VRID, collection=COLL, full=False)],
    ids=["no coverage", "another virtual record's coverage", "a partial write"],
)
async def test_a_resync_without_full_coverage_of_this_record_writes_even_when_nothing_changed(coverage: WriteCoverage | None) -> None:
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    tokens = set_membership_context(["conn-1"], ["rg-1"], ["rg-root"])
    try:
        written = vector_point_payload({}, "")
    finally:
        reset_membership_context(tokens)
    await chain.store._resync_membership_after_write(VRID, RECORD, coverage=coverage, written=written)
    assert calls["set_payload"] == 1


@pytest.mark.asyncio
async def test_a_stale_marker_set_between_the_upsert_and_the_resync_stays_until_the_next_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    # Documents a known limitation (fails on main, which rewrites the stamp): a sync that marked the points' scope stale after
    # the upsert is not repaired by the resync when the graph still resolves what was upserted. The marker stays until the next
    # sync of this VRID; meanwhile the points are read through the legacy filter, so results stay correct.
    from app.modules.transformers import vectorstore
    from app.services.permissions.scope_fields import ScopeFields
    from app.services.vector_db import membership

    monkeypatch.setenv("ACL_SCOPE_FIELDS", "on")
    fields = AsyncMock(return_value=ScopeFields.container())
    monkeypatch.setattr(vectorstore, "scope_fields_for_state", fields)
    monkeypatch.setattr(membership, "scope_fields_for_state", fields)
    graph = MembershipGraph()
    chain, _calls = await _chain(graph)
    cleanup = chain.store._cleanup_orphaned_embeddings_if_needed

    async def cleanup_then_mark_stale(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        await cleanup(*args, **kwargs)
        await mark_scope_stale(chain.db, chain.store.collection_locator, VRID, None)

    chain.store._cleanup_orphaned_embeddings_if_needed = cleanup_then_mark_stale  # type: ignore[method-assign]
    await _first_index(chain)
    stamps = {ScopeFields.from_payload(p.payload) for p in chain.db.collections[COLL].values()}
    assert stamps == {ScopeFields.stale()}


@pytest.mark.asyncio
async def test_a_full_replace_still_rewrites() -> None:
    # Guard: no coverage (not a first index), so the resync writes as before.
    graph = MembershipGraph()
    chain, calls = await _chain(graph)
    container = await chain.parse()
    chain.store_blob(container, "rev1")
    mark_fresh_vrid(None)
    assert await chain.store.index_documents(container, ORG, RECORD, VRID) is True
    assert calls["set_payload"] == 1
    assert _memberships(chain) == {(("conn-1",), ("rg-1",), ("rg-root",))}
