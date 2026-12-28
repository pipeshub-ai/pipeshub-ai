"""The pgvector provider's lifecycle, catalog and collection methods (points are covered with the changes that add them)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import org_context
from app.core.db import CapabilityError, shared
from app.services.vector_db.collection_registry import _is_collection_missing
from app.services.vector_db.models import FilterMode, HealthStatus, VectorPoint
from app.services.vector_db.pgvector.catalog import CollectionRow, OrgSpace
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.errors import (
    CollectionAlreadyExistsError,
    CollectionNotFoundError,
    OrgRequired,
    PgVectorError,
    PgVectorUnsupportedError,
)
from app.services.vector_db.pgvector.pgvector import UNKNOWN_MODEL, PgVectorService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from contextlib import AbstractContextManager

ORG = "a" * 24
ROW = CollectionRow(7, "records", True, True, "v", "ready")


class FakeDB:
    """Stands in for KernelDB: counts starts and closes, reports the capabilities of a chosen server, answers ``run``."""

    instances: list[FakeDB] = []
    vector_version: str | None = "0.8.4"
    start_error: Exception | None = None

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.started = self.closed = 0
        self.count = 0
        self.held = False
        self.capabilities = SimpleNamespace(pg_major=17, versions={"vector": self.vector_version} if self.vector_version else {})
        FakeDB.instances.append(self)

    async def start(self) -> None:
        await asyncio.sleep(0)                  # a real start yields: two connects at once interleave here
        if self.start_error:
            raise self.start_error
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

    async def run(self, fn, **opts) -> object:
        outer = self

        class Tx:
            async def fetchval(self, sql, *args) -> object:
                return outer.held if "org_holds_points" in sql else outer.count

        return await fn(Tx())


@pytest.fixture(autouse=True)
def _fake_runtime(monkeypatch) -> Iterator[None]:
    shared._entries.clear()
    FakeDB.instances = []
    FakeDB.vector_version, FakeDB.start_error = "0.8.4", None
    monkeypatch.setattr(shared, "KernelDB", FakeDB)
    yield
    shared._entries.clear()


@pytest.fixture
def config_service() -> MagicMock:
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value={"dsn": "postgresql://pipeshub_indexing_login@localhost:1/db"})
    return cs


@pytest.fixture
async def svc(config_service) -> PgVectorService:
    s = await PgVectorService.create(config_service)
    s._catalog = MagicMock()
    return s


def in_org(org: str = ORG) -> AbstractContextManager[object]:
    return org_context.bind(org_context.OrgContext(org, None, "service", "test", "-"))


# ---- lifecycle ------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_one_database_runtime_for_100_providers_on_one_config(config_service) -> None:
    """chat_helpers builds a provider per call: they share one runtime."""
    providers = await asyncio.gather(*[PgVectorService.create(config_service) for _ in range(100)])
    assert len(FakeDB.instances) == 1 and FakeDB.instances[0].started == 1
    assert FakeDB.instances[0].cfg.statement_cache_size == 0          # PgBouncer transaction mode
    assert FakeDB.instances[0].cfg.role == "pipeshub_indexing"        # the role of the login in the DSN
    assert len({id(p.get_service_client()) for p in providers}) == 1


@pytest.mark.asyncio
async def test_two_connects_at_once_acquire_the_runtime_once(config_service) -> None:
    s = PgVectorService(PgVectorConfig(dsn="postgresql://pipeshub_indexing_login@h/db"))
    await asyncio.gather(*[s.connect() for _ in range(10)])
    assert len(FakeDB.instances) == 1 and FakeDB.instances[0].started == 1
    await s.disconnect()
    assert FakeDB.instances[0].closed == 1                                       # released exactly what was acquired


@pytest.mark.asyncio
async def test_a_reconnect_gets_a_placement_policy_on_the_new_runtime(config_service) -> None:
    s = PgVectorService(PgVectorConfig(dsn="postgresql://pipeshub_indexing_login@h/db"))
    await s.connect()
    first = s.placement
    assert first is not None
    await s.disconnect()
    assert s.placement is None                                                   # the policy held the released runtime
    await s.connect()
    assert s.placement is not None and s.placement is not first and s.placement._db is s._db
    own = PgVectorService(PgVectorConfig(dsn="postgresql://pipeshub_indexing_login@h/db"))
    mine = own.placement = SimpleNamespace(before_first_write=AsyncMock())       # a policy the caller supplied is kept
    await own.connect()
    await own.disconnect()
    assert own.placement is mine


@pytest.mark.asyncio
async def test_runtime_closes_with_last_disconnect(config_service) -> None:
    a = await PgVectorService.create(config_service)
    b = await PgVectorService.create(config_service)
    await a.disconnect()
    assert FakeDB.instances[0].closed == 0
    await b.disconnect()
    assert FakeDB.instances[0].closed == 1
    await b.disconnect()  # idempotent
    assert FakeDB.instances[0].closed == 1


@pytest.mark.asyncio
async def test_missing_extension_releases_the_runtime(config_service) -> None:
    FakeDB.vector_version = None
    with pytest.raises(PgVectorUnsupportedError, match="not installed"):
        await PgVectorService.create(config_service)
    assert FakeDB.instances[0].closed == 1


@pytest.mark.asyncio
async def test_an_old_pgvector_is_refused_and_releases_the_runtime(config_service) -> None:
    FakeDB.vector_version = "0.6.2"
    with pytest.raises(PgVectorUnsupportedError, match="0.7.0"):
        await PgVectorService.create(config_service)
    assert FakeDB.instances[0].closed == 1


@pytest.mark.asyncio
async def test_a_failed_capability_check_is_an_unsupported_error(config_service) -> None:
    FakeDB.start_error = CapabilityError("required extension vector is absent")
    with pytest.raises(PgVectorUnsupportedError, match="vector is absent"):
        await PgVectorService.create(config_service)


@pytest.mark.asyncio
async def test_a_missing_configuration_is_an_error_not_a_default(monkeypatch) -> None:
    monkeypatch.delenv("PGVECTOR_DSN", raising=False)
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value=None)
    with pytest.raises(ValueError, match="dsn"):
        await PgVectorService.create(cs)
    assert FakeDB.instances == []


@pytest.mark.asyncio
async def test_a_provider_that_is_not_connected_says_so() -> None:
    s = PgVectorService(PgVectorConfig(dsn="postgresql://h/db"))
    with pytest.raises(PgVectorError, match="not connected"):
        await s.get_collections()
    health = await s.health_check()
    assert health.status == HealthStatus.UNHEALTHY and health.message == "Not connected"


@pytest.mark.asyncio
async def test_health_reports_the_version_and_an_unreachable_catalog(svc) -> None:
    svc._catalog.collections = AsyncMock(return_value=[ROW])
    ok = await svc.health_check()
    assert ok.status == HealthStatus.HEALTHY and ok.server_version == "pgvector 0.8.4" and ok.latency_ms is not None
    svc._catalog.collections = AsyncMock(side_effect=ConnectionResetError("gone"))
    bad = await svc.health_check()
    assert bad.status == HealthStatus.UNHEALTHY and "gone" not in bad.message and "ConnectionResetError" in bad.message   # no driver text, host or port


def test_identity_and_capabilities() -> None:
    s = PgVectorService(PgVectorConfig(dsn="postgresql://h/db"))
    caps = s.get_capabilities()
    assert s.get_service_name() == "pgvector" and s.get_service() is s
    assert caps.supports_sparse_vectors and caps.supports_multi_collection and caps.stamps_in_catalog and caps.spaces_per_org
    assert not caps.supports_server_side_text_search


# ---- collections: the same answers as the other providers ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_creating_an_existing_collection_fails_with_the_registry_token(svc) -> None:
    svc._catalog.collection = AsyncMock(return_value=ROW)
    svc._catalog.create_collection = AsyncMock()
    with pytest.raises(CollectionAlreadyExistsError, match="already exists"):
        await svc.create_collection("records")
    svc._catalog.create_collection.assert_not_awaited()
    svc._catalog.collection = AsyncMock(return_value=None)
    await svc.create_collection("records")
    svc._catalog.create_collection.assert_awaited_once_with("records", sparse_enabled=True, sparse_idf=True)


@pytest.mark.asyncio
async def test_a_missing_collection(svc) -> None:
    svc._catalog.collection = AsyncMock(return_value=None)
    svc._catalog.require_collection = AsyncMock(side_effect=CollectionNotFoundError("nope"))
    assert await svc.collection_exists("nope") is False
    info = await svc.get_collection_info("nope")
    assert info.exists is False and info.name == "nope"
    with pytest.raises(CollectionNotFoundError) as e:
        await svc.get_collection("nope")
    assert _is_collection_missing(e.value)


@pytest.mark.asyncio
async def test_deleting_a_missing_collection_is_not_an_error_and_a_present_one_is_marked(svc) -> None:
    svc._catalog.mark_deleting = AsyncMock(return_value=False)
    await svc.delete_collection("nope")
    svc._catalog.mark_deleting = AsyncMock(return_value=True)
    await svc.delete_collection("records")
    svc._catalog.mark_deleting.assert_awaited_with("records")


@pytest.mark.asyncio
async def test_collection_info_is_the_calling_orgs(svc) -> None:
    svc._catalog.collection = AsyncMock(return_value=ROW)
    svc._catalog.active_space = AsyncMock(return_value=OrgSpace(3, "active", "bge", 1024, "cosine"))
    FakeDB.instances[0].count = 42
    no_org = await svc.get_collection_info("records")                             # no org: existence only, nothing counted
    assert (no_org.exists, no_org.dense_dimension, no_org.points_count) == (True, None, 0)
    with in_org():
        info = await svc.get_collection_info("records")
    assert (info.exists, info.dense_dimension, info.points_count) == (True, 1024, 42)
    svc._catalog.active_space = AsyncMock(return_value=None)
    with in_org():
        info = await svc.get_collection_info("records")
    assert info.exists and info.dense_dimension is None and info.points_count == 0


@pytest.mark.asyncio
async def test_create_index_is_accepted_and_ignored(svc) -> None:
    assert await svc.create_index("records", "metadata.orgId", {"type": "keyword"}) is None


@pytest.mark.asyncio
async def test_filter_collection_builds_a_provider_neutral_expression(svc) -> None:
    flt = await svc.filter_collection(must={"orgId": ORG, "virtualRecordId": ["v1", "v2"]}, should={"connectorIds": ["c"]}, origin="CONNECTOR")
    keys = {c.key: (c.value, c.values) for c in flt.must}
    assert keys["metadata.orgId"][0] == ORG and keys["metadata.virtualRecordId"][1] == ["v1", "v2"]
    assert any(c.key == "metadata.origin" for c in flt.must) or any(c.key == "metadata.origin" for c in flt.should)
    blank = await svc.filter_collection(FilterMode.MUST, must={"x": "", "y": None})
    assert blank.must == []
    # A blank org would be dropped and widen the filter to every org: it raises instead.
    with pytest.raises(OrgRequired):
        await svc.filter_collection(FilterMode.MUST, must={"orgId": None, "x": ""})


# ---- stamps, orgs of records, the spaces of an org ------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_stamps_and_vrid_lookup_go_to_the_catalog(svc) -> None:
    svc._catalog.stamp = AsyncMock(return_value="s1")
    svc._catalog.set_stamp = AsyncMock(return_value="s0")
    svc._catalog.orgs_of_vrids = AsyncMock(return_value={"v": {ORG}})
    assert await svc.get_collection_stamp("records") == "s1"
    assert await svc.set_collection_stamp("records", "s2") == "s0"          # the one in force
    assert await svc.orgs_of_virtual_records(["v"]) == {"v": {ORG}}


@pytest.mark.asyncio
async def test_space_acceptance(svc) -> None:
    def space(model: str, dim: int = 4, named_by: str | None = None) -> AsyncMock:
        return AsyncMock(return_value=OrgSpace(1, "active", model, dim, "cosine", named_by))

    with pytest.raises(OrgRequired):                                       # no org: refused before any lookup
        await svc.org_space_accepts("p:m:4", 4)
    with in_org():
        svc._catalog.active_space = AsyncMock(return_value=None)
        assert await svc.org_space_accepts("p:m:4", 4) is False
        svc._catalog.active_space = space("p:m:4")
        assert await svc.org_space_accepts("p:m:4", 4) is True
        assert await svc.org_space_accepts("p:other:4", 4) is False        # a named space takes its own model only
        assert await svc.org_space_accepts("p:m:4", 8) is False            # another dimension
        svc._catalog.active_space = space(UNKNOWN_MODEL)
        FakeDB.instances[0].held = False
        assert await svc.org_space_accepts("anything:4", 4) is True        # nameless and empty: takes any model
        FakeDB.instances[0].held = True
        assert await svc.org_space_accepts("p:m:4", 4, current_identity="p:m:4") is True
        assert await svc.org_space_accepts("p:m:4", 4, current_identity="p:x:4") is False
        assert await svc.org_space_accepts(None, 4, current_identity=None) is False
        svc._catalog.active_space = space(UNKNOWN_MODEL, named_by="p:m:4")
        assert await svc.org_space_accepts("p:m:4", 4) is True             # named later by a stamped write


@pytest.mark.asyncio
async def test_holding_points_needs_an_org(svc) -> None:
    with pytest.raises(OrgRequired):
        await svc.org_holds_points()
    FakeDB.instances[0].held = True
    with in_org():
        assert await svc.org_holds_points() is True


def test_transient_errors_are_classified() -> None:
    import asyncpg

    from app.services.vector_db.models import SearchFailureKind

    s = PgVectorService(PgVectorConfig(dsn="postgresql://h/db"))
    assert s.transient_search_error(asyncpg.QueryCanceledError()) is SearchFailureKind.TIMEOUT
    assert s.transient_search_error(ValueError("x")) is None


# ---- writes -----------------------------------------------------------------------------------------------------------------------
def point(i: int, org: str = ORG, dim: int = 4, model: str | None = "p:m:4") -> VectorPoint:
    import uuid

    meta = {"orgId": org, "virtualRecordId": "r1", **({"embeddingModel": model} if model else {})}
    return VectorPoint(id=str(uuid.UUID(int=i)), dense_vector=[0.5] * dim, payload={"page_content": "t", "metadata": meta})


@pytest.fixture
def writer(svc, monkeypatch) -> tuple[PgVectorService, SimpleNamespace]:
    """A connected provider whose catalog answers and whose statements are recorded instead of run."""
    from app.services.vector_db.pgvector import writes

    calls = SimpleNamespace(upsert=[], delete=[], placed=[], payload=[])
    space = OrgSpace(5, "active", "p:m:4", 4, "cosine")
    svc._catalog.require_collection = AsyncMock(return_value=ROW)
    svc._catalog.org_spaces = AsyncMock(return_value=[space])
    svc._catalog.forget = MagicMock()

    async def upsert(tx, coll, space_id, batch, computed_at, *, safe_mode) -> None:
        calls.upsert.append((coll, space_id, len(batch.point_ids), batch.org))

    async def delete_batch(tx, org, coll, compiled, *, safe_mode) -> int:
        calls.delete.append(org)
        return writes.DELETE_BATCH if len(calls.delete) < 3 else 7

    monkeypatch.setattr(writes, "upsert", upsert)
    monkeypatch.setattr(writes, "delete_batch", delete_batch)
    svc.placement = SimpleNamespace(before_first_write=AsyncMock(side_effect=lambda org: calls.placed.append(org)))
    return svc, calls


@pytest.mark.asyncio
async def test_a_batch_is_written_in_pieces_after_the_org_is_placed_and_into_the_orgs_space(writer) -> None:
    svc, calls = writer
    await svc.upsert_points("records", [point(i) for i in range(1, 1202)])
    assert calls.upsert == [(7, 5, 500, ORG), (7, 5, 500, ORG), (7, 5, 201, ORG)] and calls.placed == [ORG] * 3
    await svc.upsert_points("records", [])                                   # nothing to write is not an error
    assert len(calls.upsert) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, "", "  ", "not-an-org", "A" * 24])
async def test_a_write_without_a_valid_org_never_reaches_the_database(writer, bad) -> None:
    svc, calls = writer
    flt = await svc.filter_collection(must={"virtualRecordId": "r1"})
    meta_bad = point(1)
    meta_bad.payload["metadata"]["orgId"] = bad
    with pytest.raises(OrgRequired):
        await svc.upsert_points("records", [meta_bad])
    with pytest.raises(OrgRequired):
        await svc.update_payload_by_ids("records", ["x"], {"k": 1}, org_id=bad if bad is not None else "")
    for call in (svc.delete_points("records", flt), svc.set_payload("records", {"k": 1}, flt), svc.overwrite_payload("records", {"k": 1}, flt)):
        with pytest.raises(OrgRequired):
            await call
    assert not calls.upsert and not calls.delete and not calls.placed


@pytest.mark.asyncio
async def test_a_batch_of_two_orgs_or_two_models_or_two_dimensions_is_refused(writer) -> None:
    from app.services.vector_db.pgvector.errors import OrgMismatch, SpaceMismatch

    svc, calls = writer
    with pytest.raises(OrgMismatch):
        await svc.upsert_points("records", [point(1), point(2, org="b" * 24)])
    with pytest.raises(SpaceMismatch, match="one embedding model"):
        await svc.upsert_points("records", [point(1), point(2, model="p:other:4")])
    with pytest.raises(SpaceMismatch, match="one dimension"):
        await svc.upsert_points("records", [point(1), point(2, dim=8)])
    assert not calls.upsert


@pytest.mark.asyncio
async def test_a_destructive_call_with_a_filter_that_matches_everything_is_refused(writer) -> None:
    svc, calls = writer
    empty = await svc.filter_collection()
    only_count = await svc.filter_collection(max_values={"connectorIds": 1})
    for call in (svc.delete_points("records", empty), svc.set_payload("records", {"k": 1}, empty), svc.overwrite_payload("records", {"k": 1}, empty)):
        with pytest.raises(ValueError, match="empty filter"):
            await call
    with pytest.raises(ValueError, match="array-length"):
        await svc.delete_points("records", only_count)
    assert not calls.delete


@pytest.mark.asyncio
async def test_deletes_run_batch_by_batch_until_one_is_short(writer) -> None:
    svc, calls = writer
    await svc.delete_points("records", await svc.filter_collection(must={"orgId": ORG, "virtualRecordId": "r1"}))
    assert calls.delete == [ORG] * 3


@pytest.mark.asyncio
async def test_a_foreign_key_failure_is_a_space_mismatch_and_forgets_the_cached_spaces(writer, monkeypatch) -> None:
    import asyncpg

    from app.services.vector_db.pgvector import writes
    from app.services.vector_db.pgvector.errors import SpaceMismatch

    svc, _ = writer

    async def stale(*a, **k) -> None:
        raise asyncpg.ForeignKeyViolationError("fk")

    monkeypatch.setattr(writes, "upsert", stale)
    with pytest.raises(SpaceMismatch):
        await svc.upsert_points("records", [point(1)])
    svc._catalog.forget.assert_called_with(org=ORG)


@pytest.mark.asyncio
async def test_ids_that_are_not_uuids_name_no_point_and_the_request_org_is_the_default(writer, monkeypatch) -> None:
    from app.services.vector_db.pgvector import writes

    svc, _ = writer
    seen = []

    async def merge(tx, org, coll, payload, c, ids, *, replace=False) -> int:
        seen.append((org, ids))
        return 1

    monkeypatch.setattr(writes, "merge_payload", merge)
    await svc.update_payload_by_ids("records", ["not-a-uuid"], {"k": 1}, org_id=ORG)
    assert seen == []                                                          # nothing named a point: no statement
    with pytest.raises(OrgRequired):
        await svc.update_payload_by_ids("records", ["00000000-0000-0000-0000-000000000001"], {"k": 1})
    with in_org():
        await svc.update_payload_by_ids("records", ["00000000-0000-0000-0000-000000000001"], {"k": 1})
    assert [o for o, _ in seen] == [ORG]


@pytest.mark.asyncio
async def test_the_orgs_space_for_a_write(writer) -> None:
    from app.services.vector_db.pgvector.errors import SpaceMismatch

    svc, _ = writer
    cat = svc._catalog
    cat.activate_space = AsyncMock(return_value=OrgSpace(9, "active", "p:new:8", 8, "cosine"))
    cat.replace_empty_space = AsyncMock(return_value=False)
    cat.name_space = AsyncMock(return_value="p:m:4")
    assert (await svc._space_for_write(ORG, 4, {"p:m:4"})).space_id == 5       # the org's own space
    cat.org_spaces = AsyncMock(return_value=[])
    assert (await svc._space_for_write(ORG, 8, {"p:new:8"})).space_id == 9     # no space yet: the vectors define it
    cat.activate_space.assert_awaited_with(ORG, "p:new:8", 8)
    cat.org_spaces = AsyncMock(return_value=[OrgSpace(5, "active", "p:m:4", 4, "cosine")])
    with pytest.raises(SpaceMismatch):                                         # another dimension while the org holds points
        await svc._space_for_write(ORG, 8, {"p:new:8"})
    cat.replace_empty_space.assert_awaited_once()
    nameless = OrgSpace(5, "active", UNKNOWN_MODEL, 4, "cosine")
    cat.org_spaces = AsyncMock(return_value=[nameless])
    assert (await svc._space_for_write(ORG, 4, {"p:m:4"})).effective_model == "p:m:4"      # the first stamped write names it
    cat.name_space = AsyncMock(return_value="p:someone-else:4")
    with pytest.raises(SpaceMismatch):
        await svc._space_for_write(ORG, 4, {"p:m:4"})


# ---- search -----------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def searcher(svc, monkeypatch) -> tuple[PgVectorService, SimpleNamespace]:
    from app.services.vector_db.pgvector import dense, reads

    calls = SimpleNamespace(dense=[], retrieved=[])
    space = OrgSpace(5, "active", "p:m:4", 4, "cosine")
    svc._catalog.require_collection = AsyncMock(return_value=ROW)
    svc._catalog.active_space = AsyncMock(return_value=space)
    svc._sizer = SimpleNamespace(connectors=AsyncMock(return_value=None))
    svc._sampler = SimpleNamespace(offer=MagicMock())
    svc.pg_capabilities = SimpleNamespace(bit_hnsw=True, hnsw_safe_mode=False)
    rows = [(10, str(__import__("uuid").UUID(int=2))), (11, str(__import__("uuid").UUID(int=1))), (12, str(__import__("uuid").UUID(int=3)))]

    async def search(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        calls.dense.append(q)
        plan = SimpleNamespace(tier=dense.Tier.E0, share_band="all")
        return dense.Leg(rows, plan, None), SimpleNamespace(leaf_rows=3, n_hat=3)

    async def retrieve(tx, org, coll, space_id, ids) -> list:
        calls.retrieved.append(ids)
        return [SimpleNamespace(id=str(i), payload={"page_content": f"t{i.int}"}) for i in ids]

    monkeypatch.setattr(dense, "search", search)
    monkeypatch.setattr(reads, "retrieve", retrieve)
    async def run(fn, **opts) -> object:
        return await fn(None)

    class _Db:                                                        # a KernelDB's surface: run, and the pool size the leg gate reads
        cfg = SimpleNamespace(pool_max=10)

    svc._db = _Db()
    svc._db.run = run
    return svc, calls


def request(**kw: object) -> object:
    from app.services.vector_db.models import (
        FieldCondition,
        FilterExpression,
        HybridSearchRequest,
    )

    flt = kw.pop("filter", FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG)]))
    return HybridSearchRequest(dense_query=kw.pop("dense", [1.0, 0.0, 0.0, 0.0]), filter=flt, **kw)


@pytest.mark.asyncio
async def test_a_dense_search_ranks_like_a_one_leg_fusion_with_the_payload_of_each_hit(searcher) -> None:
    svc, calls = searcher
    [hits] = await svc.query_nearest_points("records", [request(limit=2)])
    assert [h.score for h in hits] == [pytest.approx(1 / 2), pytest.approx(1 / 3)]                       # 1 / (2 + index), as Qdrant answers a single prefetch
    assert [h.payload["page_content"] for h in hits] == ["t2", "t1"] and all(h.degraded is None for h in hits)
    assert calls.dense[0].org == ORG and calls.dense[0].leg == 4                                         # the org of the filter; legs of twice the limit
    [bare] = await svc.query_nearest_points("records", [request(limit=3, with_payload=False)])
    assert [h.payload for h in bare] == [{}, {}, {}] and len(calls.retrieved) == 1


@pytest.fixture
def lexical_rows(searcher, monkeypatch) -> SimpleNamespace:
    """The lexical leg answers what the test sets; ``asked`` records its arguments."""
    from app.services.vector_db.pgvector import lexical

    u = lambda n: (100 + n, str(__import__("uuid").UUID(int=n)))  # noqa: E731
    box = SimpleNamespace(answer=([u(3), u(4)], None), asked=[], u=u)

    async def search(db, org, collection_id, space_id, sparse, scope, leg, t, *, asked) -> tuple[list, str | None]:
        box.asked.append((org, collection_id, sparse.indices, leg))
        return box.answer

    monkeypatch.setattr(lexical, "search", search)
    return box


@pytest.mark.asyncio
async def test_the_legs_are_fused_by_reciprocal_rank_and_a_lexical_only_request_is_answered(searcher, lexical_rows) -> None:
    from app.services.vector_db.models import HybridSearchRequest, SparseVector

    svc, calls = searcher
    sparse = SparseVector([7, 9], [1.0, 0.5])
    [hits] = await svc.query_nearest_points("records", [request(limit=10, sparse_query=sparse)])
    ids = [h.id for h in hits]
    uid = lambda n: str(__import__("uuid").UUID(int=n))  # noqa: E731
    # dense: 2, 1, 3 (1/2, 1/3, 1/4); lexical: 3, 4 (1/2, 1/3): the point in both legs is first, equal scores go by id
    assert ids == [uid(3), uid(2), uid(1), uid(4)]
    assert [h.score for h in hits] == [pytest.approx(0.75), pytest.approx(0.5), pytest.approx(1 / 3), pytest.approx(1 / 3)]
    assert lexical_rows.asked == [(ORG, ROW.collection_id, [7, 9], 20)]
    calls.dense.clear()
    [only] = await svc.query_nearest_points("records", [HybridSearchRequest(dense_query=None, sparse_query=sparse, filter=request().filter, limit=10)])
    assert [h.id for h in only] == [uid(3), uid(4)] and not calls.dense                       # no dense leg ran
    assert await svc.query_nearest_points("records", [request(sparse_query=SparseVector([], []))]) != [[]]      # an empty lexical query is the dense answer


@pytest.mark.asyncio
async def test_a_words_only_request_to_a_collection_without_sparse_vectors_is_refused_not_empty(searcher, lexical_rows) -> None:
    """A collection created with sparse vectors off cannot rank by words: an empty answer would read as "no passage holds them"."""
    from app.services.vector_db.models import HybridSearchRequest, SparseVector
    from app.services.vector_db.pgvector.catalog import CollectionRow
    from app.services.vector_db.errors import SparseLegUnavailable

    svc, calls = searcher
    svc._catalog.require_collection = AsyncMock(return_value=CollectionRow(7, "records", False, False, "v", "ready"))
    words_only = HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7], [1.0]), filter=request().filter, limit=10)
    with pytest.raises(SparseLegUnavailable):
        await svc.query_nearest_points("records", [words_only])
    assert lexical_rows.asked == [] and not calls.dense
    # With a dense query the collection still answers from its dense leg, as before.
    assert await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))]) != [[]]
    neither = HybridSearchRequest(dense_query=None, sparse_query=SparseVector([], []), filter=request().filter, limit=10)
    assert await svc.query_nearest_points("records", [neither]) == [[]]


@pytest.mark.asyncio
async def test_a_failing_leg_cancels_the_other_instead_of_leaving_it_running(searcher, monkeypatch) -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import dense, lexical
    from app.services.vector_db.pgvector.errors import PgVectorError

    svc, _ = searcher
    parked, seen = asyncio.Event(), SimpleNamespace(cancelled=False, finished=False)

    async def lexical_leg(*a, **k) -> tuple[list, None]:
        parked.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            seen.cancelled = True
            raise
        seen.finished = True
        return [], None

    async def broken_dense(*a, **k) -> None:
        await parked.wait()                                          # the lexical leg is parked when the dense leg fails
        raise PgVectorError("the dense leg failed")

    monkeypatch.setattr(lexical, "search", lexical_leg)
    monkeypatch.setattr(dense, "search", broken_dense)
    with pytest.raises(PgVectorError, match="dense leg failed"):
        await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))])
    assert seen.cancelled and not seen.finished                      # it saw the cancellation before the call returned


@pytest.mark.asyncio
async def test_a_lexical_leg_that_failed_leaves_the_dense_answer_flagged(searcher, lexical_rows) -> None:
    from app.services.vector_db.models import SparseVector

    svc, _ = searcher
    lexical_rows.answer = ([], "timeout")
    [hits] = await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))])
    assert len(hits) == 3 and {h.degraded for h in hits} == {"timeout"}
    lexical_rows.answer = (lexical_rows.answer[0], None)
    [hits] = await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))])
    assert {h.degraded for h in hits} == {None}


@pytest.mark.asyncio
async def test_what_a_search_refuses_and_what_it_finds_nothing_for(searcher) -> None:
    from app.services.vector_db.models import (
        FieldCondition,
        FilterExpression,
        HybridSearchRequest,
        SparseVector,
    )
    from app.services.vector_db.pgvector.errors import SpaceMismatch

    svc, calls = searcher
    for bad in (HybridSearchRequest(dense_query=[1.0] * 4, filter=None), request(filter=FilterExpression(must=[FieldCondition(key="metadata.kind", value="x")])),
                request(filter=FilterExpression(must=[FieldCondition(key="metadata.orgId", value="nope")]))):
        with pytest.raises(OrgRequired):
            await svc.query_nearest_points("records", [bad])
    with pytest.raises(ValueError, match="limit"):
        await svc.query_nearest_points("records", [request(limit=0)])
    with pytest.raises(SpaceMismatch, match="dimensions"):
        await svc.query_nearest_points("records", [request(dense=[1.0, 0.0])])
    with pytest.raises(ValueError, match="term id"):
        await svc.query_nearest_points("records", [HybridSearchRequest(dense_query=[1.0] * 4, sparse_query=SparseVector([2**32], [1.0]), filter=request().filter)])
    assert await svc.query_nearest_points("records", [request(dense=None)]) == [[]]
    assert await svc.query_nearest_points("records", []) == []
    svc._catalog.active_space = AsyncMock(return_value=None)
    assert await svc.query_nearest_points("records", [request()]) == [[]]                                # an org without a space has nothing
    assert not calls.dense
    svc._catalog.require_collection = AsyncMock(side_effect=CollectionNotFoundError("nope"))
    with pytest.raises(CollectionNotFoundError):
        await svc.query_nearest_points("nope", [request()])


@pytest.mark.asyncio
async def test_an_empty_accessible_list_reaches_the_search_as_a_scope_that_admits_nothing(searcher) -> None:
    from app.services.vector_db.models import FieldCondition, FilterExpression

    svc, calls = searcher
    nobody = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG)], should=[FieldCondition(key="connectorIds", values=[])])
    await svc.query_nearest_points("records", [request(filter=nobody)])
    scope = calls.dense[0].scope
    assert scope.apps == [] and not scope.whole_org and "EXISTS" in scope.probe()


@pytest.mark.asyncio
async def test_a_degraded_leg_is_flagged_on_every_hit_and_the_space_check_starts_once_for_the_index_tiers(searcher, monkeypatch) -> None:
    from app.services.vector_db.pgvector import dense

    svc, calls = searcher
    started = []
    monkeypatch.setattr(org_context, "spawn_detached", lambda coro, name=None: (coro.close(), started.append(name), asyncio.get_running_loop().create_future())[2])

    async def degraded(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        plan = SimpleNamespace(tier=dense.Tier.H, share_band="all")
        return dense.Leg([(10, str(__import__("uuid").UUID(int=1)))], plan, "timeout"), SimpleNamespace(leaf_rows=9, n_hat=9)

    monkeypatch.setattr(dense, "search", degraded)
    from app.modules.retrieval import degraded_notice

    degraded_notice.track()
    before = degraded_notice.count()
    for _ in range(2):
        [hits] = await svc.query_nearest_points("records", [request()])
        assert [h.degraded for h in hits] == ["timeout"]
    assert degraded_notice.count() == before + 2                                                         # noted for the request, hits or not
    assert started == ["pgvector-bit-recall-check"]                                                      # the verdict is read once per ttl, not per search


@pytest.mark.asyncio
async def test_every_legs_reason_is_noted_an_exact_dense_leg_does_not_hide_a_word_search_out_of_time(searcher, lexical_rows, monkeypatch) -> None:
    """A dense leg read exactly with the bit index off is flagged ``quantization`` (complete); the word search beside it that ran out of time and found nothing
    must still be told, or an empty fused answer reads as "no documents"."""
    from app.modules.retrieval import degraded_notice
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import dense

    svc, _ = searcher

    async def exact(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        return dense.Leg([], SimpleNamespace(tier=dense.Tier.E0X, share_band="all"), "quantization"), SimpleNamespace(leaf_rows=9, n_hat=9)

    monkeypatch.setattr(dense, "search", exact)
    lexical_rows.answer = ([], "timeout")
    with degraded_notice.collect() as noted:
        assert await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))]) == [[]]
    assert sorted(noted) == ["quantization", "timeout"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("pool_max", "together"), [(2, 1), (4, 2), (1, 1)])
async def test_searches_run_their_legs_only_while_the_pool_holds_a_connection_for_each(searcher, monkeypatch, pool_max, together) -> None:
    """Each search runs two legs at once, a pooled connection each. With more searches than that in flight the legs waited for a
    connection inside their own budgets and ran out of time; now the extra searches wait before their legs start."""
    from app.services.vector_db.pgvector import dense

    svc, _ = searcher
    svc._db.cfg = SimpleNamespace(pool_max=pool_max)
    running, peak = 0, 0

    async def slow(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return dense.Leg([(10, str(__import__("uuid").UUID(int=1)))], SimpleNamespace(tier=dense.Tier.E0, share_band="all"), None), SimpleNamespace(leaf_rows=3, n_hat=3)

    monkeypatch.setattr(dense, "search", slow)
    got = await asyncio.gather(*(svc.query_nearest_points("records", [request()]) for _ in range(6)))
    assert peak == together and all(len(hits) == 1 for [hits] in got)


@pytest.mark.asyncio
async def test_a_search_left_empty_by_a_leg_that_could_not_run_is_busy_not_an_empty_answer(searcher, lexical_rows, monkeypatch) -> None:
    """Under load the dense leg's degraded path failed too and the search answered ``[]``, which every caller reads as "nothing matched"."""
    from app.services.vector_db.models import (
        HybridSearchRequest,
        SearchFailureKind,
        SparseVector,
    )
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.errors import (
        SearchBusy,
        classify_pg_search_error,
    )

    svc, _ = searcher

    async def overloaded(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        return dense.Leg([], SimpleNamespace(tier=dense.Tier.E0, share_band="all"), "overload"), SimpleNamespace(leaf_rows=3, n_hat=3)

    monkeypatch.setattr(dense, "search", overloaded)
    with pytest.raises(SearchBusy) as busy:
        await svc.query_nearest_points("records", [request()])
    assert classify_pg_search_error(busy.value) is SearchFailureKind.TIMEOUT                   # retried once, then answered as a timeout (503)
    lexical_rows.answer = ([], None)                                                           # a complete lexical answer cannot stand for the dense leg
    with pytest.raises(SearchBusy):
        await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))])
    words_only = HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7], [1.0]), filter=request().filter, limit=10)
    for reason in ("timeout", "error"):                                                        # with no dense query, the lexical leg decides
        lexical_rows.answer = ([], reason)
        with pytest.raises(SearchBusy):
            await svc.query_nearest_points("records", [words_only])
    lexical_rows.answer = ([lexical_rows.u(3)], "timeout")                                     # a leg that answered something is flagged, not busy
    [hits] = await svc.query_nearest_points("records", [request(limit=10, sparse_query=SparseVector([7], [1.0]))])
    assert [h.degraded for h in hits] == ["overload"]


@pytest.mark.asyncio
async def test_an_exact_scan_does_not_start_the_quantisation_check_and_the_limit_is_bounded(searcher, monkeypatch) -> None:
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.pgvector import MAX_SEARCH_LIMIT

    svc, _ = searcher
    started = []
    monkeypatch.setattr(org_context, "spawn_detached", lambda coro, name=None: (coro.close(), started.append(name), asyncio.get_running_loop().create_future())[2])

    async def exact_extended(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        return dense.Leg([], SimpleNamespace(tier=dense.Tier.E0X, share_band="all"), None), SimpleNamespace(leaf_rows=9, n_hat=9)

    monkeypatch.setattr(dense, "search", exact_extended)
    await svc.query_nearest_points("records", [request()])
    assert started == []                                                                       # an exact scan never touches the bit index
    await svc.query_nearest_points("records", [request(limit=MAX_SEARCH_LIMIT)])
    with pytest.raises(ValueError, match="limit"):
        await svc.query_nearest_points("records", [request(limit=MAX_SEARCH_LIMIT + 1)])


@pytest.mark.asyncio
async def test_when_one_request_fails_the_others_are_cancelled(searcher, monkeypatch) -> None:
    from app.services.vector_db.models import HybridSearchRequest
    from app.services.vector_db.pgvector import dense

    svc, _ = searcher
    cancelled = asyncio.Event()

    async def slow(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("not reached")

    monkeypatch.setattr(dense, "search", slow)
    with pytest.raises(OrgRequired):
        await svc.query_nearest_points("records", [request(), HybridSearchRequest(dense_query=[1.0] * 4, filter=None)])
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_validating_a_space_takes_only_the_samples_the_leaf_can_afford(searcher, monkeypatch) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _ = searcher
    got = {}

    async def bit_recall(db, t, org, coll, space, dim, metric, *, samples=None, seed=None) -> float:
        got["samples"] = samples
        return 0.99

    async def save(db, org, space, mean, samples) -> bool:
        got["saved"] = samples
        return True

    async def count(tx, org, coll, space) -> int:
        return 40_000_000

    monkeypatch.setattr(validate, "bit_recall", bit_recall)
    monkeypatch.setattr(validate, "save", save)
    monkeypatch.setattr(reads, "count", count)
    assert await svc.validate_space("records", ORG) == 0.99
    assert got["samples"] == got["saved"] == validate.samples_for(svc._cfg.search, 40_000_000) == 5      # a big leaf: the least, not the default 50


def _read_only() -> Exception:
    import asyncpg
    return asyncpg.exceptions.ReadOnlySQLTransactionError("cannot execute INSERT in a read-only transaction")


class _ChecksDB:
    """The database behind a search process, as far as the quantisation check sees it: ``stored`` is the space's row (None: no verdict
    yet; a row is always due), and the writes whose tags are in ``refused`` raise ``error()`` (default: as on a read-only connection)."""

    cfg = SimpleNamespace(pool_max=10)

    def __init__(self, refused: set[str], *, error=_read_only, stored: float | None = None, claimed: bool = True) -> None:
        self.refused, self.error, self.writes, self.claimed, self.gate = refused, error, [], claimed, None
        self.pause: dict[str, tuple[asyncio.Event, asyncio.Event, Exception | None]] = {}   # tag: (entered, release, raise after), once
        self.stored = None if stored is None else {"recall": stored, "checked_at": None, "next_try_at": None, "attempts": 0,
                                                   "now": datetime.now(timezone.utc)}

    def tx(self) -> object:
        db = self

        class Tx:
            async def fetchrow(self, sql, *args) -> object:
                if "space_check_load" not in sql:
                    return await self.write(sql, *args)
                if db.gate is not None:                                             # a read that is still in flight
                    await db.gate.wait()
                return db.stored

            async def write(self, sql, *args) -> object:
                tag = sql.split("pipeshub:pgvector.", 1)[1].split(" ", 1)[0]
                db.writes.append(tag)
                if tag in db.pause:                                                 # a write still in flight
                    entered, release, error = db.pause.pop(tag)
                    entered.set()
                    await release.wait()
                    if error is not None:
                        raise error
                if tag in db.refused:
                    raise db.error()
                return datetime.now(timezone.utc) if db.claimed else None           # the claim's time; a save: stored

            execute = fetchval = write

        return Tx()

    def uow(self, **opts) -> object:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def one() -> AsyncIterator[object]:
            yield self.tx()

        return one()

    async def run(self, fn, **opts) -> object:
        async with self.uow(**opts) as tx:
            return await fn(tx)


@pytest.fixture
def checker(searcher, monkeypatch) -> tuple[PgVectorService, list, object]:
    import dataclasses

    from app.services.vector_db.pgvector import dense, validate
    from app.services.vector_db.pgvector.visibility import Scope

    svc, _ = searcher
    svc._cfg = dataclasses.replace(svc._cfg, search=dataclasses.replace(svc._cfg.search, check_backoff_s=1.0))
    scans = []

    async def bit_recall(db, t, org, coll, space, dim, metric, *, samples=None, seed=None) -> float:
        scans.append(space)
        return 0.5                                                                  # below the floor

    monkeypatch.setattr(validate, "bit_recall", bit_recall)
    return svc, scans, dense.Query(ORG, 7, 5, 4, "cosine", "[1,0,0,0]", Scope(), 20)


def _no_insert() -> Exception:
    import asyncpg
    return asyncpg.exceptions.InsufficientPrivilegeError("permission denied for table space_checks")


def _writes_refused() -> Exception:
    from app.core.db import WritesRefused
    return WritesRefused("this process serves reads only")


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [_read_only, _no_insert, _writes_refused], ids=["read-only", "no-insert", "writes-refused"])
async def test_a_process_that_cannot_record_the_check_never_scans_and_backs_off_its_write(checker, refusal) -> None:
    svc, scans, q = checker
    svc._db = db = _ChecksDB({"space_check_claim", "space_check_save"}, error=refusal)
    for _ in range(3):                                                              # every verdict_ttl_s of a long-lived process
        await svc._check_space(q, 5, 1_000)
    assert scans == [] and len(db.writes) == 1                                      # no exact scan, and one refused write, not one a minute
    await asyncio.sleep(1.05)                                                       # past check_backoff_s
    await svc._check_space(q, 5, 1_000)
    assert scans == [] and len(db.writes) == 2                                      # it tries to record again, and still never scans unrecorded


@pytest.mark.asyncio
async def test_a_claim_that_fails_for_a_passing_reason_does_not_hold_the_next_claim_off(checker) -> None:
    from app.core.db import DbTimeout

    svc, scans, q = checker
    svc._db = db = _ChecksDB({"space_check_claim"}, error=lambda: DbTimeout("canceling statement due to statement timeout"))
    for _ in range(2):
        await svc._check_space(q, 5, 1_000)
    assert scans == [] and db.writes == ["space_check_claim"] * 2                   # the next verdict read claims again: only a refusal holds


@pytest.mark.asyncio
async def test_a_verdict_that_cannot_be_saved_is_kept_by_the_process_and_not_checked_again(checker) -> None:
    svc, scans, q = checker
    svc._db = _ChecksDB({"space_check_save"}, stored=0.99)                         # a due stored verdict above the floor
    for _ in range(3):
        await svc._check_space(q, 5, 1_000)
    assert scans == [5]                                                             # one check within the back-off, not one per minute
    assert svc._bq[(ORG, 5)] is False                                               # its own newer verdict (0.5, below the floor) beats the stored 0.99


@pytest.mark.asyncio
async def test_a_check_run_on_demand_replaces_the_verdict_the_process_held(checker, monkeypatch) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _, q = checker
    svc._db = _ChecksDB({"space_check_save"}, stored=0.99)
    await svc._check_space(q, 5, 1_000)                                             # its own 0.5 is held: the save was refused
    svc._db = _ChecksDB(set(), stored=0.99)

    async def count(tx, org, coll, space) -> int:
        return 1_000

    monkeypatch.setattr(reads, "count", count)
    monkeypatch.setattr(validate, "bit_recall", AsyncMock(return_value=0.99))
    assert await svc.validate_space("records", ORG) == 0.99                         # stored this time
    await svc._check_space(q, 5, 1_000)
    assert svc._bq[(ORG, 5)] is True                                                # the stored on-demand verdict serves, not the held 0.5


@pytest.mark.asyncio
async def test_a_verdict_read_that_began_before_a_check_on_demand_does_not_replace_its_verdict(checker, monkeypatch) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _, q = checker
    svc._db = db = _ChecksDB({"space_check_save"}, stored=0.99)
    await svc._check_space(q, 5, 1_000)                                             # holds its own 0.5: the save was refused
    db.refused, db.gate = set(), asyncio.Event()
    read = asyncio.create_task(svc._check_space(q, 5, 1_000))                       # a verdict read, waiting on the database
    await asyncio.sleep(0)

    async def count(tx, org, coll, space) -> int:
        return 1_000

    monkeypatch.setattr(reads, "count", count)
    monkeypatch.setattr(validate, "bit_recall", AsyncMock(return_value=0.99))
    assert await svc.validate_space("records", ORG) == 0.99
    db.gate.set()
    await read
    assert svc._bq[(ORG, 5)] is True                                                # the older read is dropped, not applied over it


@pytest.mark.asyncio
async def test_a_verdict_another_process_stored_after_this_check_began_replaces_the_one_it_holds(checker) -> None:
    svc, scans, q = checker
    svc._db = db = _ChecksDB({"space_check_save"}, stored=0.99)
    await svc._check_space(q, 5, 1_000)                                             # holds its own 0.5: the save was refused
    assert svc._bq[(ORG, 5)] is False
    now = datetime.now(timezone.utc)
    db.stored = {**db.stored, "recall": 0.99, "checked_at": now, "now": now}       # another process then stores a newer 0.99
    await svc._check_space(q, 5, 1_000)
    assert svc._bq[(ORG, 5)] is True                                                # the newer stored verdict serves, not the held 0.5
    assert scans == [5] and db.writes.count("space_check_claim") == 1               # and the hold still keeps this process from claiming


@pytest.mark.asyncio
async def test_a_check_on_demand_whose_save_a_newer_verdict_refused_applies_and_reports_that_verdict(checker, monkeypatch) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _, _ = checker
    now = datetime.now(timezone.utc)
    svc._db = db = _ChecksDB(set(), stored=0.5, claimed=False)                     # the save finds a verdict of a check that began later
    db.stored = {**db.stored, "checked_at": now, "now": now}

    async def count(tx, org, coll, space) -> int:
        return 1_000

    monkeypatch.setattr(reads, "count", count)
    monkeypatch.setattr(validate, "bit_recall", AsyncMock(return_value=0.99))
    assert await svc.validate_space("records", ORG) == 0.5                          # the stored verdict is what serves, so it is what is reported
    assert svc._bq[(ORG, 5)] is False


@pytest.mark.asyncio
async def test_a_held_verdict_that_was_never_stored_ends_with_its_hold(checker) -> None:
    svc, scans, q = checker
    svc._db = db = _ChecksDB({"space_check_save"})                                 # no stored verdict, and the save is refused
    await svc._check_space(q, 5, 1_000)
    assert scans == [5] and svc._bq[(ORG, 5)] is False                              # its own 0.5 serves while held
    await asyncio.sleep(1.05)                                                       # past check_backoff_s
    db.claimed = False                                                              # another process holds the check now
    await svc._check_space(q, 5, 1_000)
    assert svc._bq.get((ORG, 5), True) is True                                      # nothing stored: the default serves again


@pytest.mark.asyncio
async def test_a_space_served_bounded_by_its_verdict_keeps_reading_the_verdict(searcher, monkeypatch) -> None:
    from app.services.vector_db.pgvector import dense

    svc, _ = searcher
    started = []
    monkeypatch.setattr(org_context, "spawn_detached", lambda coro, name=None: (coro.close(), started.append(name), asyncio.get_running_loop().create_future())[2])

    async def bounded(db, sizer, q, t, *, bq_ok=True) -> tuple[object, object]:
        assert bq_ok is False
        return dense.Leg([], SimpleNamespace(tier=dense.Tier.E0X, share_band="all"), "quantization"), SimpleNamespace(leaf_rows=9, n_hat=9)

    monkeypatch.setattr(dense, "search", bounded)
    svc._bq[(ORG, 5)] = False                                                       # the space failed its check
    await svc.query_nearest_points("records", [request()])
    assert started == ["pgvector-bit-recall-check"]                                 # a later verdict (a pass, a recheck) must still reach it


@pytest.mark.asyncio
async def test_a_verdict_read_does_not_undo_a_hold_set_while_it_waited(checker) -> None:
    svc, scans, q = checker
    svc._db = db = _ChecksDB({"space_check_save"})                                 # no stored verdict, and the save is refused
    db.gate = first = asyncio.Event()
    slow = asyncio.create_task(svc._check_space(q, 5, 1_000))                       # a verdict read that waits on the database ...
    await asyncio.sleep(0)
    db.gate = None
    await svc._check_space(q, 5, 1_000)                                             # ... while a later one checks and holds its own 0.5
    assert scans == [5] and svc._bq[(ORG, 5)] is False
    first.set()
    await slow
    assert scans == [5] and svc._bq[(ORG, 5)] is False                              # the slow read sees that hold: no second scan, nothing dropped


@pytest.mark.asyncio
async def test_a_scan_that_a_check_on_demand_finished_during_is_dropped(checker, monkeypatch) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _, q = checker
    svc._db = db = _ChecksDB(set())
    release, scanning, calls = asyncio.Event(), asyncio.Event(), []

    async def bit_recall(*args, **kw) -> float:
        calls.append(1)
        if len(calls) == 1:                                                         # the background check, still scanning ...
            scanning.set()
            await release.wait()
            return 0.5
        return 0.99

    async def count(tx, org, coll, space) -> int:
        return 1_000

    monkeypatch.setattr(validate, "bit_recall", bit_recall)
    monkeypatch.setattr(reads, "count", count)
    scan = asyncio.create_task(svc._check_space(q, 5, 1_000))
    await scanning.wait()
    assert await svc.validate_space("records", ORG) == 0.99                         # ... while a check on demand stores 0.99
    release.set()
    await scan
    assert svc._bq[(ORG, 5)] is True and db.writes.count("space_check_save") == 1   # the older scan neither applies nor stores its 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize(("tag", "error"), [("space_check_claim", "read-only"), ("space_check_save", None), ("space_check_save", "read-only")],
                         ids=["claim-refused", "saved", "save-refused"])
async def test_no_check_applies_what_it_found_over_a_check_on_demand_that_finished_during_its_write(checker, monkeypatch, tag, error) -> None:
    from app.services.vector_db.pgvector import reads, validate

    svc, _, q = checker
    svc._db = db = _ChecksDB(set())
    entered, release = asyncio.Event(), asyncio.Event()
    db.pause[tag] = (entered, release, _read_only() if error else None)
    found = iter([0.5, 0.99])                                                       # the background check's, then the on-demand one's

    async def bit_recall(*args, **kw) -> float:
        return next(found)

    async def count(tx, org, coll, space) -> int:
        return 1_000

    monkeypatch.setattr(validate, "bit_recall", bit_recall)
    monkeypatch.setattr(reads, "count", count)
    background = asyncio.create_task(svc._check_space(q, 5, 1_000))
    await entered.wait()                                                            # its claim or its save is in flight ...
    if tag == "space_check_claim":
        found = iter([0.99])
    assert await svc.validate_space("records", ORG) == 0.99                         # ... while a check on demand stores 0.99
    release.set()
    await background
    assert svc._bq[(ORG, 5)] is True and (ORG, 5) not in svc._held                 # nothing it found replaces the newer verdict
