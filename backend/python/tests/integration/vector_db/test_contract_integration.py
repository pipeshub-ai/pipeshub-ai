"""
Shared integration contract tests for all vector DB providers.

Requires: docker compose -f tests/integration/compose/vector-db.yml up -d
Run: pytest tests/integration/vector_db/test_contract_integration.py -m integration --timeout=120
"""

import pytest

from app.services.vector_db.models import HybridSearchRequest, VectorPoint
from tests.integration.vector_db.conftest import make_collection
from tests.integration.vector_db.helpers import (
    DIM,
    make_collection_config,
    make_dense,
    point_id,
    sample_points,
    wait_for,
)

# loop_scope matches the module-scoped provider fixtures in conftest.
# Without it each test gets its own loop and the shared client raises
# "Event loop is closed" on first use.
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

# OpenSearch indexes are created with a 30s refresh interval, so a write can
# take that long to become searchable; the other backends answer at once.
VISIBILITY_TIMEOUT = 45.0


def _unit(vector: list[float]) -> list[float]:
    """A vector scaled to length 1: Qdrant stores cosine vectors normalised, so the direction is what must come back."""
    norm = sum(x * x for x in vector) ** 0.5 or 1.0
    return [x / norm for x in vector]


async def _is(read, expected) -> bool:
    return await read() == expected


class _VectorDBContractTests:
    """Provider-agnostic contract. Subclasses inject `vector_service` from a
    module-scoped fixture (qdrant_service / opensearch_service / redis_service)
    so pytest-asyncio never has to `getfixturevalue` a module fixture from a
    running test loop.
    """

    async def test_health_check_passes(self, vector_service):
        from app.services.vector_db.models import HealthStatus

        health = await vector_service.health_check()
        assert health.status in (HealthStatus.HEALTHY, HealthStatus.DEGRADED)

    async def test_upsert_and_dense_query(self, vector_service):
        provider = vector_service.get_service_name()
        col = make_collection(provider)
        cfg = make_collection_config()
        try:
            await vector_service.create_collection(col, cfg)
            points = sample_points("org-contract")
            await vector_service.upsert_points(col, points)
            flt = await vector_service.filter_collection(must={"orgId": "org-contract"})

            async def query() -> list:
                return (await vector_service.query_nearest_points(
                    col,
                    [HybridSearchRequest(dense_query=make_dense([1.0]), filter=flt, limit=3)],
                ))[0]

            results = await wait_for(query, timeout=VISIBILITY_TIMEOUT)
            assert len(results) >= 1
        finally:
            await vector_service.delete_collection(col)

    async def test_delete_points(self, vector_service):
        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_del")
        cfg = make_collection_config()
        try:
            await vector_service.create_collection(col, cfg)
            points = sample_points("org-del")
            await vector_service.upsert_points(col, points)
            flt = await vector_service.filter_collection(must={"orgId": "org-del"})

            async def points_count_is(n: int) -> bool:
                return (await vector_service.get_collection_info(col)).points_count == n

            # Deleting before the points are searchable would match nothing on
            # OpenSearch and the zero count below would prove nothing.
            await wait_for(lambda: points_count_is(len(points)), timeout=VISIBILITY_TIMEOUT)
            await vector_service.delete_points(col, flt)
            await wait_for(lambda: points_count_is(0), timeout=VISIBILITY_TIMEOUT)
        finally:
            await vector_service.delete_collection(col)

    async def test_the_stray_sweep_removes_only_unreferenced_blocks_and_is_idempotent(self, vector_service) -> None:
        """The sweep goes through the provider interface alone: scroll the record, delete by block id."""
        from app.modules.indexing.stray_sweep import sweep_stray_points

        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_sweep")
        org = "org-sweep"
        blocks = {"keep-1": 2, "keep-2": 1, "stray-1": 2, "stray-2": 1}
        points = [
            VectorPoint(
                id=point_id(f"sweep-{block}-{n}"), dense_vector=make_dense([1.0, float(n)]),
                payload={"page_content": f"{block} {n}",
                         "metadata": {"orgId": org, "virtualRecordId": "r-sweep", "blockId": block}},
            )
            for block, count in blocks.items() for n in range(count)
        ]
        other_org = VectorPoint(
            id=point_id("sweep-other-org"), dense_vector=make_dense([1.0]),
            payload={"page_content": "x", "metadata": {"orgId": "org-other", "virtualRecordId": "r-sweep",
                                                         "blockId": "stray-1"}},
        )
        try:
            await vector_service.create_collection(col, make_collection_config())
            # the registry indexes these fields on every collection it creates
            for field in ("metadata.blockId", "metadata.virtualRecordId"):
                await vector_service.create_index(col, field, {"type": "keyword"})
            await vector_service.upsert_points(col, [*points, other_org])

            async def count_is(n: int) -> bool:
                return (await vector_service.get_collection_info(col)).points_count == n

            await wait_for(lambda: count_is(len(points) + 1), timeout=VISIBILITY_TIMEOUT)
            await vector_service.make_searchable(col)
            result = await sweep_stray_points(vector_service, col, org_id=org, virtual_record_id="r-sweep",
                                              keep_block_ids={"keep-1", "keep-2"})
            assert result.stray_blocks == 2
            await wait_for(lambda: count_is(3 + 1), timeout=VISIBILITY_TIMEOUT)  # 3 kept + the other org's
            await vector_service.make_searchable(col)
            again = await sweep_stray_points(vector_service, col, org_id=org, virtual_record_id="r-sweep",
                                             keep_block_ids={"keep-1", "keep-2"})
            assert again.stray_blocks == 0 and await count_is(4)
        finally:
            await vector_service.delete_collection(col)

    async def test_scroll_with_vectors_returns_the_stored_vectors_and_payload(self, vector_service) -> None:
        """A point read back whole can be written under another id with no new embedding."""
        from app.services.vector_db.models import SparseVector

        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_vec")
        org = "org-vec"
        sparse = SparseVector(indices=[3, 9], values=[0.5, 0.25])
        points = [
            VectorPoint(
                id=point_id(f"vec-{n}"), dense_vector=make_dense([1.0, float(n), 0.5]),
                sparse_vector=sparse if provider == "qdrant" else None,
                payload={"page_content": f"text {n}", "metadata": {"orgId": org, "virtualRecordId": "r-vec", "blockId": f"b{n}"}},
            )
            for n in range(3)
        ]
        try:
            await vector_service.create_collection(col, make_collection_config())
            for field in ("metadata.blockId", "metadata.virtualRecordId"):
                await vector_service.create_index(col, field, {"type": "keyword"})
            await vector_service.upsert_points(col, points)
            flt = await vector_service.filter_collection(must={"orgId": org, "virtualRecordId": "r-vec"})

            async def count_is(n: int) -> bool:
                return (await vector_service.get_collection_info(col)).points_count == n

            await wait_for(lambda: count_is(3), timeout=VISIBILITY_TIMEOUT)
            await vector_service.make_searchable(col)
            seen: dict[str, VectorPoint] = {}
            offset = None
            while True:
                page = await vector_service.scroll_with_vectors(col, flt, 2, offset)
                seen.update({p.id: p for p in page.points})
                if not page.next_offset:
                    break
                offset = page.next_offset
            assert set(seen) == {p.id for p in points}
            for original in points:
                got = seen[original.id]
                assert got.payload["page_content"] == original.payload["page_content"]
                assert got.payload["metadata"]["blockId"] == original.payload["metadata"]["blockId"]
                assert _unit(got.dense_vector) == pytest.approx(_unit(original.dense_vector), abs=1e-2)
                if provider == "qdrant":
                    assert got.sparse_vector.indices == sparse.indices
            # and it can be written again under another id: the move the migration makes
            moved = [VectorPoint(id=point_id(f"moved-{p.id}"), dense_vector=p.dense_vector, sparse_vector=p.sparse_vector,
                                 payload=p.payload) for p in seen.values()]
            await vector_service.upsert_points(col, moved)
            await wait_for(lambda: count_is(6), timeout=VISIBILITY_TIMEOUT)
        finally:
            await vector_service.delete_collection(col)

    async def test_a_float32_row_is_stored_as_its_list_is(self, vector_service) -> None:
        """The writer hands a store float32 rows, prepared by ``prepare_points`` first: what is stored equals what the
        same values as a list store."""
        import numpy as np

        from app.services.vector_db.models import SparseVector

        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_row")
        org = "org-row"
        values = [[0.1 * (n + 1), -0.25, 0.5 + n, 1.0 / 3.0, 0.0, 2.5, -1.5, 0.75] for n in range(4)]
        sparse = SparseVector(indices=[3, 9], values=[0.5, 0.25])

        def build(as_row: bool) -> list[VectorPoint]:
            return [
                VectorPoint(
                    id=point_id(f"{'row' if as_row else 'list'}-{n}"),
                    dense_vector=np.asarray(v, dtype=np.float32) if as_row else np.asarray(v, dtype=np.float32).tolist(),
                    sparse_vector=sparse if provider == "qdrant" else None,
                    payload={"page_content": f"text {n} é 日本", "metadata": {"orgId": org, "virtualRecordId": "r-row", "blockId": f"b{n}"}},
                )
                for n, v in enumerate(values)
            ]

        try:
            await vector_service.create_collection(col, make_collection_config())
            for field in ("metadata.blockId", "metadata.virtualRecordId"):
                await vector_service.create_index(col, field, {"type": "keyword"})
            rows = build(True)
            await vector_service.upsert_points(col, await vector_service.prepare_points(rows))
            await vector_service.upsert_points(col, build(False))

            async def count_is(n: int) -> bool:
                return (await vector_service.get_collection_info(col)).points_count == n

            await wait_for(lambda: count_is(8), timeout=VISIBILITY_TIMEOUT)
            await vector_service.make_searchable(col)
            flt = await vector_service.filter_collection(must={"orgId": org, "virtualRecordId": "r-row"})
            seen: dict[str, VectorPoint] = {}
            offset = None
            while True:
                page = await vector_service.scroll_with_vectors(col, flt, 3, offset)
                seen.update({p.id: p for p in page.points})
                if not page.next_offset:
                    break
                offset = page.next_offset
            assert len(seen) == 8
            for n in range(4):
                row, listed = seen[point_id(f"row-{n}")], seen[point_id(f"list-{n}")]
                assert row.payload == listed.payload
                assert row.dense_vector == pytest.approx(listed.dense_vector, abs=1e-3)
                assert _unit(row.dense_vector) == pytest.approx(_unit(values[n]), abs=1e-2)
                if provider == "qdrant":
                    assert row.sparse_vector.indices == listed.sparse_vector.indices == sparse.indices
        finally:
            await vector_service.delete_collection(col)

    async def test_a_write_for_one_org_leaves_the_other_orgs_points_alone(self, vector_service) -> None:
        """The same virtual record id under two orgs: ids, filters and deletes of org A never reach org B."""
        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_orgs")
        try:
            await vector_service.create_collection(col, make_collection_config())
            a_pts, b_pts = sample_points("org-a"), sample_points("org-b")
            for pt in b_pts:
                pt.id = point_id("b-" + str(pt.id))
            await vector_service.upsert_points(col, a_pts + b_pts)
            ids = [p.id for p in a_pts + b_pts]

            async def count() -> int:
                return (await vector_service.get_collection_info(col)).points_count

            await wait_for(lambda: _is(count, 6), timeout=VISIBILITY_TIMEOUT)

            async def members(org: str) -> list:
                got = await vector_service.retrieve_points(col, ids)
                return [p.payload.get("connectorIds") for p in got if p.payload["metadata"]["orgId"] == org]

            await vector_service.update_payload_by_ids(col, ids, {"connectorIds": ["c1"]}, org_id="org-a")
            await wait_for(lambda: _is(lambda: members("org-a"), [["c1"]] * 3), timeout=VISIBILITY_TIMEOUT)
            assert all(v in (None, [], ()) for v in await members("org-b"))

            flt = await vector_service.filter_collection(must={"orgId": "org-a", "virtualRecordId": "r1"})
            await vector_service.set_payload(col, {"connectorIds": ["c2"]}, flt, refresh=True)
            await vector_service.delete_points(col, await vector_service.filter_collection(must={"orgId": "org-a"}))

            assert await vector_service.retrieve_points(col, [p.id for p in a_pts]) == []
            assert len(await members("org-b")) == 3
        finally:
            await vector_service.delete_collection(col)

    async def test_a_scroll_can_exclude_orgs_to_find_the_next_owner(self, vector_service) -> None:
        """The orphan sweep names the owners of a record from its points: a read that excludes the orgs found."""
        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_owners")
        try:
            await vector_service.create_collection(col, make_collection_config())
            a_pts, b_pts = sample_points("org-a"), sample_points("org-b")
            for pt in b_pts:
                pt.id = point_id("b-" + str(pt.id))
            await vector_service.upsert_points(col, a_pts + b_pts)

            async def owner_after(excluded: list[str]) -> list[str]:
                flt = await vector_service.filter_collection(
                    must={"virtualRecordId": "r1"}, **({"must_not": {"orgId": excluded}} if excluded else {}),
                )
                page = await vector_service.scroll(col, flt, limit=5, with_payload=["metadata.orgId"])
                return sorted({p.payload["metadata"]["orgId"] for p in page.points})

            async def both_seen() -> bool:
                return await owner_after([]) == ["org-a", "org-b"]

            await wait_for(both_seen, timeout=VISIBILITY_TIMEOUT)
            assert await owner_after(["org-a"]) == ["org-b"]
            assert await owner_after(["org-a", "org-b"]) == []
        finally:
            await vector_service.delete_collection(col)

    async def test_empty_list_filter_matches_nothing(self, vector_service) -> None:
        """An empty list narrows to nothing in a search, an allow-list and a
        delete. Dropping it would leave the org condition alone and reach every
        point of the org."""
        col = make_collection(f"{vector_service.get_service_name()}_empty")
        org = "org-empty"
        try:
            await vector_service.create_collection(col, make_collection_config())
            await vector_service.upsert_points(col, sample_points(org))

            async def matched(**clauses) -> int:
                flt = await vector_service.filter_collection(**clauses)
                return len((await vector_service.scroll(col, flt, limit=10)).points)

            async def org_has_all() -> bool:
                return await matched(must={"orgId": org}) == 3

            await wait_for(org_has_all, timeout=VISIBILITY_TIMEOUT)
            assert await matched(must={"orgId": org, "virtualRecordId": ["r1"]}) == 1
            assert await matched(must={"orgId": org, "virtualRecordId": []}) == 0
            assert await matched(must={"orgId": org, "virtualRecordId": [None]}) == 0
            assert await matched(must={"orgId": org}, should={"virtualRecordId": []}) == 0
            assert await matched(
                must={"orgId": org}, should={"virtualRecordId": [], "connectorIds": ["c1"]}
            ) == 0
            # Excluding nothing excludes nothing.
            assert await matched(must={"orgId": org}, must_not={"virtualRecordId": []}) == 3

            await vector_service.delete_points(
                col, await vector_service.filter_collection(must={"orgId": org, "virtualRecordId": []})
            )
            assert await matched(must={"orgId": org}) == 3
        finally:
            await vector_service.delete_collection(col)

    async def test_a_point_without_a_unit_kind_is_not_excluded_by_the_summary_scope_and_a_dotted_set_marks_the_symbols(self, vector_service) -> None:
        """``codeVectorScope: summary`` excludes by ``metadata.unitKind``: a point that has none (another record's, or a code symbol written
        before the field) is kept on every store. A payload update by the dotted key sets that one value and leaves the rest of ``metadata``
        (the back-fill that marks old symbol points)."""
        from app.services.vector_db.code_scope import summary_only_for_code
        from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
        from app.services.vector_db.models import FieldCondition, FilterExpression

        col = make_collection(f"{vector_service.get_service_name()}_unitkind")
        org = "org-unitkind"

        def point(name: str, vrid: str, **meta: str) -> VectorPoint:
            return VectorPoint(
                id=point_id(name), dense_vector=make_dense([1.0]),
                payload={"page_content": name, "metadata": {"orgId": org, "virtualRecordId": vrid, "blockId": name, **meta}},
            )

        try:
            await vector_service.create_collection(col, make_collection_config())
            # As production does after it creates a collection (CollectionRegistry): a Redis index holds only the fields it was given, and a
            # search that names ``metadata.unitKind`` on an index without it is refused.
            for field_name, schema in PAYLOAD_KEYWORD_INDEXES:
                await vector_service.create_index(col, field_name, schema)
            await vector_service.upsert_points(col, [
                point("class-header", "code", unitKind="class"), point("residue", "code", unitKind="residue"),
                point("summary", "code", blockType="record_summary"), point("old-symbol", "code"), point("old-text", "doc"),
                point("text", "doc", blockType="text"),
            ])
            scope = summary_only_for_code(FilterExpression(must=[FieldCondition("metadata.orgId", org)]), "summary")

            async def names(flt: FilterExpression) -> set[str]:
                return {p.payload["page_content"] for p in (await vector_service.scroll(col, flt, limit=50)).points}

            async def settled() -> bool:
                return len(await names(FilterExpression(must=[FieldCondition("metadata.orgId", org)]))) == 6

            await wait_for(settled, timeout=VISIBILITY_TIMEOUT)

            async def scoped() -> bool:
                # a Redis index that was just given a field fills it in the background and refuses a read that needs it until it has
                # (IndexBackfilling, which wait_for retries): the test waits for the index, it does not assume it is idle
                return await names(scope) == {"summary", "old-symbol", "old-text", "text"}      # the two points of a kind are out; a missing kind stays

            await wait_for(scoped, timeout=VISIBILITY_TIMEOUT)

            symbols = FilterExpression(
                must=[FieldCondition("metadata.orgId", org), FieldCondition("metadata.virtualRecordId", "code")],
                must_not=[FieldCondition("metadata.unitKind", values=["class", "residue"]), FieldCondition("metadata.blockType", "record_summary")],
            )
            await vector_service.set_payload(col, {"metadata.unitKind": "symbol"}, symbols, refresh=True)

            async def marked() -> bool:
                return await names(scope) == {"summary", "old-text", "text"}

            await wait_for(marked, timeout=VISIBILITY_TIMEOUT)
            kept = (await vector_service.scroll(col, FilterExpression(must=[FieldCondition("metadata.orgId", org)]), limit=50)).points
            by_name = {p.payload["page_content"]: p.payload["metadata"] for p in kept}
            assert by_name["old-symbol"]["unitKind"] == "symbol" and by_name["old-symbol"]["virtualRecordId"] == "code"
            assert by_name["old-symbol"]["blockId"] == "old-symbol" and by_name["old-symbol"]["orgId"] == org      # the rest of metadata stays
            assert by_name["class-header"]["unitKind"] == "class" and "unitKind" not in by_name["old-text"]
        finally:
            await vector_service.delete_collection(col)

    async def test_delete_removes_points_rewritten_just_before(self, vector_service) -> None:
        """A point rewritten right before its delete must still go on every backend."""
        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_rewrite_del")
        try:
            await vector_service.create_collection(col, make_collection_config())
            points = sample_points("org-del")
            await vector_service.upsert_points(col, points)

            async def seen() -> bool:
                return (await vector_service.get_collection_info(col)).points_count == len(points)

            await wait_for(seen, timeout=VISIBILITY_TIMEOUT)
            await vector_service.upsert_points(col, points)
            await vector_service.delete_points(col, await vector_service.filter_collection(must={"orgId": "org-del"}))

            assert await vector_service.retrieve_points(col, [p.id for p in points]) == []
        finally:
            await vector_service.delete_collection(col)

    async def test_scroll_pagination(self, vector_service):
        provider = vector_service.get_service_name()
        col = make_collection(f"{provider}_scroll")
        cfg = make_collection_config()
        try:
            await vector_service.create_collection(col, cfg)
            many = [
                VectorPoint(
                    id=point_id(f"pt-{i}"),
                    # Never all zeros: cosine is undefined for a zero vector
                    # and OpenSearch rejects the document.
                    dense_vector=make_dense([float(i % DIM) + 1.0]),
                    payload={
                        "page_content": f"chunk {i}",
                        "metadata": {"orgId": "org-scroll", "virtualRecordId": "vr-scroll"},
                    },
                )
                for i in range(12)
            ]
            await vector_service.upsert_points(col, many)
            flt = await vector_service.filter_collection(must={"orgId": "org-scroll"})

            async def scroll_all_ids() -> set | None:
                collected = []
                offset = None
                while True:
                    page = await vector_service.scroll(col, flt, limit=5, offset=offset)
                    collected.extend(page.points)
                    if not page.next_offset:
                        break
                    offset = page.next_offset
                ids = {p.id for p in collected}
                return ids if len(ids) == 12 else None

            assert len(await wait_for(scroll_all_ids, timeout=VISIBILITY_TIMEOUT)) == 12
        finally:
            await vector_service.delete_collection(col)


class TestQdrantContract(_VectorDBContractTests):
    @pytest.fixture
    async def vector_service(self, qdrant_service):
        return qdrant_service


class TestOpenSearchContract(_VectorDBContractTests):
    @pytest.fixture
    async def vector_service(self, opensearch_service):
        return opensearch_service


class TestRedisContract(_VectorDBContractTests):
    @pytest.fixture
    async def vector_service(self, redis_service):
        return redis_service
