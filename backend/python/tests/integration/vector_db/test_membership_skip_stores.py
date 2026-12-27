"""The membership resync after a first-index write, on each vector store: nothing is rewritten when nothing changed, and a change made
while the record was being written still lands (``QA_STORES=memory,qdrant,redis,opensearch``).

The graph is a stand-in that serves one record and the refused mark; the token store is the in-memory one. The store under test is real."""
# ruff: noqa: ANN202, ANN401, F401, F811
from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.indexing.embed_resume import end_attempt, mark_fresh_vrid
from app.services.permissions.fakes import InMemoryStampGraph
from app.services.permissions.ports import StampApp, StampNode
from app.services.vector_db import membership_seq as seq
from tests.integration.vector_db.test_pointed_blocks_stores import (
    container,
    drop_col,
    make_col,
    points,
    store_of,
    store_svc,
)
from tests.support.bound_org import bind_test_org
from tests.support.index_world import ORG, RID, VRID, record_of
from tests.support.membership_seq import InMemoryMarkGraph, RecordingCounter

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(600)]
assert os.getenv("QA_STORES", "memory") is not None  # the store list is read by the module the fixtures come from


class _Graph:
    """One record of one connector, and the refused mark."""

    def __init__(self) -> None:
        self.connector = "c1"
        self.marks = InMemoryMarkGraph()

    def record(self) -> dict[str, Any]:
        return {"_key": RID, "orgId": ORG, "connectorId": self.connector, "connectorName": "GOOGLE_DRIVE", "recordGroupId": f"rg-{self.connector}"}

    async def get_document(self, key: str, collection: str, *a: Any, **k: Any) -> dict[str, Any] | None:
        if collection == "syncPoints":
            return await self.marks.get_document(key, collection)
        return self.record() if key == RID else None

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, *a: Any, **k: Any) -> bool:
        return await self.marks.batch_upsert_nodes(nodes, collection)

    async def get_records_by_virtual_record_id(self, *a: Any, **k: Any) -> list[str]:
        return [RID]

    async def get_edges_from_node(self, *a: Any, **k: Any) -> list:
        return []

    def permission_stamp_graph(self) -> InMemoryStampGraph:
        """Scope fields are stamped by default: the one record, in a connector whose membership admits it."""
        app, group = self.connector, f"rg-{self.connector}"
        nodes = {
            app: StampNode(app, "app", app),
            group: StampNode(group, "group", app, parents=(app,), belongs_app=True),
            RID: StampNode(RID, "record", app, parents=(group,), inherits=frozenset({group}), groups=(group,), vrid=VRID, belongs_app=True),
        }
        return InMemoryStampGraph(ORG, {app: StampApp("GOOGLE_DRIVE", True, False)}, nodes)


class _Locator:
    def __init__(self, collection: str) -> None:
        self._c = collection

    def collections_for_records(self, records: Any) -> list[str]:
        return [self._c]

    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return [self._c]


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    end_attempt()
    yield from bind_test_org(ORG)
    end_attempt()


def _writers_counted(svc: Any) -> list[str]:
    """Wrap every payload writer of the store; the list collects the names called."""
    calls: list[str] = []
    for name in ("set_payload", "update_payload_by_ids", "update_payloads_by_ids", "overwrite_payload"):
        real = getattr(svc, name, None)
        if real is None:
            continue

        def wrap(real: Any = real, name: str = name) -> Any:
            async def call(*a: Any, **k: Any) -> Any:
                calls.append(name)
                return await real(*a, **k)

            return call

        setattr(svc, name, wrap())
    return calls


async def _index_first(svc: Any, col: str, graph: _Graph, *, change_during_write: bool = False) -> list[str]:
    store = store_of(svc, col, "embed")
    store.graph_provider = graph
    seq.set_refused_mark_writer(graph)  # type: ignore[arg-type]  # after the store: building one registers its own graph
    store.collection_locator = _Locator(col)  # type: ignore[assignment]
    store._resync_membership_after_write = type(store)._resync_membership_after_write.__get__(store)  # type: ignore[method-assign]
    store._cleanup_orphaned_embeddings_if_needed = AsyncMock(return_value=False)  # the record is still there: nothing released
    mark = await seq.write_refused_mark()
    token = await seq.membership_seq().open_token(VRID)
    mark_fresh_vrid(VRID, token=token, mark=mark)
    if change_during_write:
        real_upsert = svc.upsert_points

        async def upsert(*a: Any, **k: Any) -> Any:
            graph.connector = "c2"
            async with seq.bump_before_write([VRID]):
                pass
            return await real_upsert(*a, **k)

        svc.upsert_points = upsert
    calls = _writers_counted(svc)
    await store.index_documents(container(), ORG, RID, VRID, record=record_of(container()))
    return calls


async def test_a_first_index_that_changed_nothing_rewrites_no_membership(store_svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes = RecordingCounter()
    monkeypatch.setattr(seq, "membership_resync", outcomes)
    svc, col = store_svc, await make_col(store_svc)
    try:
        calls = await _index_first(svc, col, _Graph())
        assert calls == [], f"payload writes after an unchanged first index: {calls}; outcomes {outcomes.incs}"
        assert outcomes.count("skipped") == 1
        held = await points(svc, col)
        assert held and all(p.payload.get("connectorIds") == ["c1"] for p in held)
    finally:
        await drop_col(svc, col)


@pytest.mark.parametrize("skip", ["on", "off"])
async def test_a_membership_change_made_during_the_write_still_lands(
    store_svc: Any, monkeypatch: pytest.MonkeyPatch, skip: str
) -> None:
    """With the skip off this is today's resync, so a store that fails it fails it with or without the token. On OpenSearch it needs the
    refresh before an update-by-query (a separate fix; this arm fails without it)."""
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, skip)
    svc, col = store_svc, await make_col(store_svc)
    try:
        calls = await _index_first(svc, col, _Graph(), change_during_write=True)
        assert calls, "the resync did not write"
        held = await points(svc, col)
        assert held and all(p.payload.get("connectorIds") == ["c2"] for p in held), [p.payload.get("connectorIds") for p in held]
    finally:
        await drop_col(svc, col)


async def test_with_the_skip_off_the_first_index_resyncs_as_before(store_svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "off")
    svc, col = store_svc, await make_col(store_svc)
    try:
        calls = await _index_first(svc, col, _Graph())
        assert calls, "with the skip off the resync must still write"
    finally:
        await drop_col(svc, col)
