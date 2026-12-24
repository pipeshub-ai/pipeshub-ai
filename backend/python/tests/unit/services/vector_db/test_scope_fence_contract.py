"""The fence is a store-level conditional write and nothing else: not a scope field. Every writer of a stamp computed from the graph sets it
(the sync, the scope rewrite, the back-fill); only the stale marker and the first index of new points are written without one."""
from __future__ import annotations

import ast
import inspect
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core import org_context as oc
from app.services.permissions.scope_fields import (
    SCOPE_FENCE_FIELD,
    SCOPE_FIELDS_VERSION,
    SCOPE_KEYS,
    ScopeFields,
    checked_fence,
)
from app.services.vector_db import membership
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import VectorPoint
from tests.support.in_memory_vector_db import InMemoryVectorDBService

APP = Path(__file__).resolve().parents[4] / "app"
ORG = "o" * 24


def test_the_fence_is_not_a_scope_field() -> None:
    assert SCOPE_FENCE_FIELD == "scopeFence" and SCOPE_FENCE_FIELD not in SCOPE_KEYS


def test_only_the_stores_and_the_field_list_name_the_fence() -> None:
    users = {p.relative_to(APP).as_posix() for p in APP.rglob("*.py") if "SCOPE_FENCE_FIELD" in p.read_text() or '"scopeFence"' in p.read_text()}
    assert users == {
        "services/permissions/scope_fields.py", "services/vector_db/filters.py", "services/vector_db/qdrant/qdrant.py",
        "services/vector_db/opensearch/opensearch.py", "services/vector_db/redis/redis_vector.py", "services/vector_db/redis/utils.py",
        "services/vector_db/scope_rewrite.py",      # reads a stored fence to tell a right point that still has to take its writer's fence
        "services/vector_db/qdrant/record_index.py",      # the record index store: its inserts and scope writes are fenced
    }


def test_only_the_stores_with_a_conditional_write_say_so() -> None:
    from app.services.vector_db.opensearch.opensearch import OpenSearchService
    from app.services.vector_db.qdrant.qdrant import QdrantService
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    assert IVectorDBService.generation_fence is False and InMemoryVectorDBService.generation_fence is False
    assert all(s.generation_fence for s in (QdrantService, OpenSearchService, RedisVectorService))
    try:
        from app.services.vector_db.pgvector.pgvector import PgVectorService
    except ImportError:
        pytest.skip("pgvector provider not importable here")
    assert PgVectorService.generation_fence is False   # it fences by computed_at, on the group row


@pytest.mark.asyncio
async def test_the_default_groups_points_that_share_a_payload_and_passes_the_extra() -> None:
    calls: list[tuple] = []

    class Spy(InMemoryVectorDBService):
        async def update_payload_by_ids(self, collection_name, point_ids, payload, *, org_id, **extra) -> None:  # type: ignore[override]
            calls.append((sorted(point_ids), payload, org_id, extra))

    await Spy().update_payloads_by_ids("c", {"a": {"k": 1}, "b": {"k": 2}, "c": {"k": 1}}, org_id=ORG, computed_at="t")
    assert sorted(calls) == [(["a", "c"], {"k": 1}, ORG, {"computed_at": "t"}), (["b"], {"k": 2}, ORG, {"computed_at": "t"})]


@pytest.mark.asyncio
async def test_the_in_memory_store_models_the_fence() -> None:
    store = InMemoryVectorDBService()
    await store.create_collection("c")
    await store.upsert_points("c", [VectorPoint(id="p", dense_vector=[1.0] * 1024, payload={"metadata": {"orgId": ORG}})])
    write = lambda value, fence: store.update_payload_by_ids("c", ["p"], {"v": value}, org_id=ORG, fence=fence)  # noqa: E731
    for value, fence, expected in (("a", 5, "a"), ("old", 4, "a"), ("same", 5, "same"), ("new", 6, "new")):
        await write(value, fence)
        assert (await store.retrieve_points("c", ["p"]))[0].payload["v"] == expected
    assert (await store.retrieve_points("c", ["p"]))[0].payload[SCOPE_FENCE_FIELD] == 6


@pytest.mark.parametrize("bad", [True, False, -1, 2**53, 1.0, 1.5, "7", None])
def test_a_fence_is_a_non_negative_int_below_2_to_the_53rd(bad: object) -> None:
    with pytest.raises(ValueError):
        checked_fence(bad)


@pytest.mark.parametrize("good", [0, 1_780_000_000_000_000, 2**53 - 1])
def test_a_good_fence_is_returned_as_it_is(good: int) -> None:
    assert checked_fence(good) == good


#: Every place under ``services/vector_db`` (outside the store packages) that builds a stamp payload, and why it may write it: a new one fails
#: here until it is listed with how it is ordered against a concurrent rewrite.
STAMP_WRITERS = {
    ("membership.py", "vector_point_payload"): "the first index of new points: no fence is stored yet",
    ("membership.py", "write_scope_fields"): "write_stamped, fenced when the caller passes the fence of its graph read",
    ("membership.py", "write_membership_batch_locked"): "the stale marker only",
    ("membership.py", "_resolve_and_write_membership"): "the sync: write_stamped with the fence taken before its graph read",
    ("scope_rewrite.py", "_membership_of"): "the legacy plan of a record with no graph, written by _put under the rewrite's fence",
    ("scope_rewrite.py", "_with_fields"): "written by _put under the rewrite's fence",
    ("scope_rewrite.py", "_mark_stale"): "the stale marker only",
    ("scope_backfill.py", "_stamp"): "write_payload: _put under the back-fill's fence",
}


def _stamp_payload_sites() -> set[tuple[str, str]]:
    """(file, innermost function) of every ``.to_payload()`` call."""
    sites: set[tuple[str, str]] = set()

    def visit(node: ast.AST, path: str, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "to_payload":
                sites.add((path, fn))
            visit(child, path, inner)

    for path in sorted((APP / "services" / "vector_db").glob("*.py")):
        visit(ast.parse(path.read_text()), path.name, "<module>")
    return sites


def test_every_place_that_builds_a_stamp_payload_is_listed() -> None:
    assert _stamp_payload_sites() == set(STAMP_WRITERS)


def test_membership_writes_a_payload_only_through_the_fenced_entry_or_the_marker() -> None:
    tree = ast.parse((APP / "services" / "vector_db" / "membership.py").read_text())
    writers = {fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
               for node in ast.walk(fn) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr in {"set_payload", "update_payload_by_ids", "update_payloads_by_ids", "overwrite_payload"}}
    assert writers == {"write_stamped", "write_membership_batch_locked"}


class _Writes(InMemoryVectorDBService):
    """Records the keywords of every payload write."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def set_payload(self, collection_name, payload, filter, refresh=False, **extra) -> None:  # type: ignore[override]  # noqa: A002
        self.writes.append((dict(payload), dict(extra)))
        await super().set_payload(collection_name, payload, filter, refresh, fence=extra.get("fence"))


class _GenerationStore(_Writes):
    generation_fence = True


class _TimeStore(_Writes):
    """A store whose fence is the time on its group row, as pgvector's (`computed_at` on its writes, `fence_time` its clock)."""

    async def update_payload_by_ids(self, collection_name, point_ids, payload, *, org_id, computed_at=None) -> None:  # type: ignore[override]
        await super().update_payload_by_ids(collection_name, point_ids, payload, org_id=org_id)

    async def fence_time(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


def _exact(payload: dict[str, Any]) -> bool:
    fields = ScopeFields.from_payload(payload)
    return fields is not None and fields.version > 0


@pytest.mark.parametrize(("store", "keyword"), [(_GenerationStore, "fence"), (_TimeStore, "computed_at")])
async def test_every_sync_write_of_a_stamp_carries_the_fence_of_its_graph_read(monkeypatch, store, keyword) -> None:
    from tests.permissions.stamp_world import ORG
    from tests.permissions.store_harness import load
    from tests.permissions.test_scope_projector import CASES

    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    vdb = store()
    loaded = await load(vdb, "c", {"w": CASES["stamped:SLK-C-01"]})
    read: list[str] = []
    real_state, real_fence = membership.resolve_virtual_record_state, membership.stamp_fence

    async def fence(v):  # noqa: ANN202
        read.append("fence")
        return await real_fence(v)

    async def state(*a, **k):  # noqa: ANN202
        read.append("graph")
        return await real_state(*a, **k)

    monkeypatch.setattr(membership, "stamp_fence", fence)
    monkeypatch.setattr(membership, "resolve_virtual_record_state", state)
    with oc.for_org(ORG, job="fence-contract"):
        for v in loaded.records:
            await membership.sync_vector_membership(vdb, loaded.locator, loaded.graph, v, logging.getLogger("t"))
    stamps = [extra for payload, extra in vdb.writes if _exact(payload)]
    assert stamps and all(keyword in extra for extra in stamps), vdb.writes[:2]
    assert read and all(read[i:i + 2] == ["fence", "graph"] for i in range(0, len(read), 2)), read      # the fence is taken before the graph is read


@pytest.mark.parametrize(("store", "keyword"), [(_GenerationStore, "fence"), (_TimeStore, "computed_at")])
async def test_a_stamp_written_on_its_own_carries_the_fence_too(store, keyword) -> None:
    """The sync's path for a stamp whose org is not the filter's: `write_scope_fields` with the sync's fence."""
    from tests.permissions.stamp_world import ORG
    from tests.permissions.store_harness import load
    from tests.permissions.test_scope_projector import CASES

    vdb = store()
    loaded = await load(vdb, "c", {"w": CASES["stamped:SLK-C-01"]})
    fields = ScopeFields.from_payload({"scopeStamp": "container", "pathIds": [], "aclScope": [], "scopeFieldsVersion": SCOPE_FIELDS_VERSION, "scopeGeneration": 0})
    with oc.for_org(ORG, job="fence-contract"):
        await membership.write_scope_fields(vdb, ["c"], sorted(loaded.records)[:1], fields, ORG, await membership.stamp_fence(vdb))
    assert vdb.writes and all(keyword in extra for _, extra in vdb.writes), vdb.writes[:2]


def test_a_store_that_serves_the_scope_filter_can_refuse_an_older_stamp() -> None:
    from app.services.vector_db.opensearch.opensearch import OpenSearchService
    from app.services.vector_db.qdrant.qdrant import QdrantService
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    stores: list[type] = [QdrantService, OpenSearchService, RedisVectorService]
    try:
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        stores.append(PgVectorService)
    except ImportError:
        pass
    for cls in stores:
        if cls.supports_scope_filter:
            assert cls.generation_fence or "computed_at" in inspect.signature(cls.set_payload).parameters, cls.__name__
        if cls.generation_fence:
            assert "fence" in inspect.signature(cls.set_payload).parameters, cls.__name__
