"""``codeVectorScope``: with ``summary`` a code file is searched by its record-summary point alone.

The points are made by the indexer's own builders, and the condition is evaluated by a real Qdrant filter (in-memory client), so a
change to what a point carries fails here. The pgvector leg compiles the same condition to SQL (a real-database run is in
``tests/integration/vector_db/test_pgvector_search.py``).
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client.local.async_qdrant_local import AsyncQdrantLocal
from qdrant_client.models import Distance, PointStruct, VectorParams

from app.models.blocks import Block, BlockType, DataFormat, GroupSubType
from app.modules.parsers.code_parser import CodeFileParser
from app.modules.transformers.vectorstore import (
    VectorStore,
    _build_text_documents,
    code_documents_for_record,
)
from app.services.vector_db.code_scope import (
    CODE_UNIT_KINDS,
    summary_only_for_code,
)
from app.services.vector_db.const.const import UNIT_KIND_FIELD
from app.services.vector_db.filters import build_filter_expression
from app.services.vector_db.models import FieldCondition, FilterExpression, FilterMode
from app.services.vector_db.pgvector.errors import PgVectorUnsupportedError
from app.services.vector_db.pgvector.sql_filters import compile_filter
from app.services.vector_db.pgvector.visibility import Scope, scope_of
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis.redis_vector import RedisVectorService

ORG, OTHER_ORG = "org-1", "org-2"
CODE_VRID, TEXT_VRID, TABLE_VRID, OTHER_ORG_VRID = "vr-code", "vr-text", "vr-table", "vr-other"
SRC = b'''
class Client:
    """Talks to the API."""

    def fetchRecord(self, record_id):
        return self.http.get(record_id)

    def close(self):
        self.http.close()


class Retry:
    def wait(self, attempt):
        return 2 ** attempt


def helper():
    return Client()
'''


def _code_points() -> list[dict]:
    container = CodeFileParser().parse_to_blocks(SRC, "client.py", "src/client.py", "python")
    code_blocks = [b for b in container.blocks if str(b.type.value) == "code"]
    classes = [g for g in container.block_groups if g.sub_type == GroupSubType.CODE_CLASS]
    docs = code_documents_for_record(code_blocks, classes, CODE_VRID, ORG, "client.py", member_blocks=container.blocks)
    summary = VectorStore._build_record_summary_document(
        "rec-code", CODE_VRID, ORG, SimpleNamespace(summary="An API client with retry helpers."))
    assert summary is not None
    return [d.metadata for d in [*docs, summary]]


def _text_points() -> list[dict]:
    block = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="A paragraph about the release process and who signs off.")
    docs = _build_text_documents([block], TEXT_VRID, ORG, "en", None)
    summary = VectorStore._build_record_summary_document("rec-text", TEXT_VRID, ORG, SimpleNamespace(summary="Release notes."))
    return [d.metadata for d in [*docs, summary]]


def _mirrored_points() -> list[dict]:
    """Point kinds whose metadata the indexer builds inline in ``VectorStore.index_documents`` (table summary and rows, image
    description, SQL table and view); each carries the ``blockType`` it is written with there."""
    base = {"virtualRecordId": TABLE_VRID, "orgId": ORG, "isBlock": False}
    return [
        {**base, "blockId": "t1", "blockGroupIndex": 0, "isBlockGroup": True, "blockType": BlockType.TABLE.value},
        {**base, "blockId": "t1r", "blockIndex": 1, "isBlockGroup": False, "blockType": BlockType.TABLE_ROW.value},
        {**base, "blockId": "img", "blockIndex": 2, "isBlockGroup": False, "blockType": BlockType.IMAGE.value},
        {**base, "blockId": "sqlt", "blockGroupIndex": 3, "isBlockGroup": True, "blockType": GroupSubType.SQL_TABLE.value},
        {**base, "blockId": "sqlv", "blockGroupIndex": 4, "isBlockGroup": True, "blockType": GroupSubType.SQL_VIEW.value},
    ]


def _legacy_points() -> list[dict]:
    """Points written before ``blockType`` and ``unitKind`` were recorded: they carry neither."""
    return [
        {"virtualRecordId": "vr-legacy-text", "blockId": "old-text", "blockIndex": 0, "orgId": ORG, "isBlock": True, "isBlockGroup": False},
        {"virtualRecordId": "vr-legacy-text", "blockId": "old-text-2", "blockIndex": 1, "orgId": ORG, "isBlock": True, "isBlockGroup": False},
    ]


def _all_points() -> list[dict]:
    other_org = {"virtualRecordId": OTHER_ORG_VRID, "blockId": f"{OTHER_ORG_VRID}_summary", "orgId": OTHER_ORG,
                 "isRecordSummary": True, "blockType": BlockType.RECORD_SUMMARY.value}
    return [*_code_points(), *_text_points(), *_mirrored_points(), *_legacy_points(), other_org]


POINTS = _all_points()      # once: block ids are generated, and two searches must see the same points


def _kind(meta: dict) -> str:
    if meta["virtualRecordId"] != CODE_VRID:
        return "other"
    return "summary" if meta.get("blockType") == BlockType.RECORD_SUMMARY.value else "code-unit"


def _is_legacy_text(meta: dict) -> bool:
    return meta["virtualRecordId"] == "vr-legacy-text"


def _filter(scope: str | None, *, vrids: list[str] | None = None) -> FilterExpression:
    must: dict = {"orgId": ORG}
    if vrids:
        must["virtualRecordId"] = vrids
    base = build_filter_expression(FilterMode.MUST, must=must, build_conditions=QdrantUtils.build_conditions_generic)
    return summary_only_for_code(base, scope)


async def _search(scope: str | None, *, vrids: list[str] | None = None) -> list[dict]:
    # the local engine evaluates the same Filter a server does (the client wrapper would load fastembed, which a filter test does not need)
    client = AsyncQdrantLocal(":memory:")
    try:
        await client.create_collection("c", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
        points = POINTS
        await client.upsert("c", [PointStruct(id=str(uuid4()), vector=[1.0, 0.0], payload={"metadata": m, "page_content": "x"}) for m in points])
        found, _ = await client.scroll("c", scroll_filter=QdrantUtils.filter_expression_to_qdrant(_filter(scope, vrids=vrids)), limit=1000)
        return [p.payload["metadata"] for p in found]
    finally:
        await client.close()


def test_the_fixture_has_every_kind_of_code_point_the_indexer_writes() -> None:
    metas = _code_points()
    kinds = {m.get("unitKind", "summary") for m in metas}
    assert {"class", "residue", "symbol", "summary"} <= kinds
    assert sum(1 for m in metas if _kind(m) == "code-unit") >= 4


def test_every_unit_point_of_a_code_file_carries_a_unit_kind_and_nothing_else_does() -> None:
    """The invariant the flag stands on: a symbol, class header or residue point has a ``unitKind``; the summary point and every other
    record's point (whatever its ``blockType``, or none) have none."""
    for meta in _code_points():
        if _kind(meta) == "summary":
            assert "unitKind" not in meta
        else:
            assert meta["unitKind"] in CODE_UNIT_KINDS, meta
    assert {m["unitKind"] for m in _code_points() if _kind(m) == "code-unit"} == set(CODE_UNIT_KINDS)
    for meta in [*_text_points(), *_mirrored_points(), *_legacy_points()]:
        assert "unitKind" not in meta, meta


def test_the_unit_kinds_are_the_ones_the_indexer_writes() -> None:
    assert set(CODE_UNIT_KINDS) == {"symbol", "class", "residue"}


@pytest.mark.parametrize("scope", [None, "units"])
def test_the_default_scope_returns_the_same_filter_object(scope: str | None) -> None:
    expr = _filter(None)
    assert summary_only_for_code(expr, scope) is expr


def test_summary_adds_one_must_not_condition_and_leaves_the_rest() -> None:
    expr = _filter(None, vrids=["a", "b"])
    narrowed = summary_only_for_code(expr, "summary")
    assert narrowed is not expr and expr.must_not == []     # the input is not mutated
    assert narrowed.must == expr.must
    assert narrowed.must_not == [FieldCondition(UNIT_KIND_FIELD, values=list(CODE_UNIT_KINDS))]
    assert dataclasses.replace(narrowed, must_not=[]) == expr


def test_another_scope_is_refused() -> None:
    with pytest.raises(ValueError, match="codeVectorScope"):
        summary_only_for_code(_filter(None), "all")


@pytest.mark.asyncio
async def test_units_returns_every_point_of_the_org() -> None:
    got = await _search("units")
    assert len(got) == len(POINTS) - 1 and all(m["orgId"] == ORG for m in got)


@pytest.mark.asyncio
async def test_summary_returns_the_code_summary_and_every_non_code_point_and_no_code_unit() -> None:
    default, summary_only = await _search("units"), await _search("summary")
    assert [m for m in summary_only if _kind(m) == "code-unit"] == []
    assert sum(1 for m in summary_only if _is_legacy_text(m)) == 2      # a point with no blockType and no unitKind is kept
    by_block = lambda ms: sorted((m["virtualRecordId"], m["blockId"]) for m in ms)      # noqa: E731
    assert by_block(m for m in summary_only if _kind(m) == "summary") == by_block(m for m in default if _kind(m) == "summary") != []
    assert by_block(m for m in summary_only if _kind(m) == "other") == by_block(m for m in default if _kind(m) == "other")
    assert len(default) - len(summary_only) == sum(1 for m in default if _kind(m) == "code-unit") >= 4


@pytest.mark.asyncio
async def test_summary_only_ever_narrows_and_never_leaves_the_org_or_the_record_list() -> None:
    """Permissions: the flag is an extra AND, so what it returns is a subset of the default search, and a record outside the list or the
    org is as absent as without it."""
    wanted = [CODE_VRID, TEXT_VRID, OTHER_ORG_VRID]
    default, summary_only = await _search("units", vrids=wanted), await _search("summary", vrids=wanted)
    key = lambda m: (m["virtualRecordId"], m["blockId"])      # noqa: E731
    assert {key(m) for m in summary_only} <= {key(m) for m in default}
    for got in (default, summary_only):
        assert {m["virtualRecordId"] for m in got} <= {CODE_VRID, TEXT_VRID}
        assert all(m["orgId"] == ORG for m in got)
        assert TABLE_VRID not in {m["virtualRecordId"] for m in got}


# --- pgvector ---------------------------------------------------------------------------------------------------------------------

def test_pgvector_search_accepts_the_exclusion_and_compiles_it_to_a_primary_key_probe_a_missing_value_does_not_trip() -> None:
    expr = summary_only_for_code(
        FilterExpression(must=[FieldCondition("metadata.orgId", ORG), FieldCondition("metadata.virtualRecordId", values=["r1"])],
                         should=[FieldCondition("connectorIds", values=["c1"])]), "summary")
    scope = scope_of(expr)
    assert scope.must_vrids == ["r1"] and scope.apps == ["c1"]
    assert scope.extra is not None and scope.extra.must_not == expr.must_not and scope.extra.must == []
    sql, params = scope.extra_sql(first_param=13)
    # NOT over a boolean that is never NULL (an EXISTS) and is coalesced anyway: a point with no ``unitKind`` is kept, not dropped as NULL is
    assert sql == (" AND (NOT coalesce((EXISTS (SELECT 1 FROM retrieval.point_text px WHERE px.org_id = $1 AND px.point_sk = p.point_sk "
                   "AND px.payload #>> $13::text[] = ANY($14::text[]))), false))")
    assert params == [["metadata", "unitKind"], list(CODE_UNIT_KINDS)]
    # no join: the search statements read ``points`` alone
    assert compile_filter(scope.extra, first_param=13).needs_text is False


def test_pgvector_default_scope_has_no_extra_condition() -> None:
    scope = scope_of(_filter("units", vrids=["r1"]))
    assert scope.extra is None and scope.extra_sql() == ("", [])
    assert scope == dataclasses.replace(scope_of(_filter(None, vrids=["r1"])))


def test_pgvector_search_still_refuses_other_payload_keys() -> None:
    expr = FilterExpression(must=[FieldCondition("metadata.orgId", ORG), FieldCondition("metadata.isBlock", True)])
    with pytest.raises(PgVectorUnsupportedError):
        scope_of(expr)
    with pytest.raises(PgVectorUnsupportedError):                         # an unprobed payload key under must_not
        scope_of(FilterExpression(must=[FieldCondition("metadata.orgId", ORG)], must_not=[FieldCondition("metadata.isBlock", True)]))
    with pytest.raises(PgVectorUnsupportedError):                         # a probed key under SHOULD is not a narrowing
        scope_of(FilterExpression(must=[FieldCondition("metadata.orgId", ORG)], should=[FieldCondition(UNIT_KIND_FIELD, "symbol")]))


def test_pgvector_scope_cache_key_differs_with_the_condition() -> None:
    assert Scope().key() != Scope(extra=summary_only_for_code(FilterExpression(), "summary")).key()


# Redis: a search may only filter on a field its index holds, so ``metadata.unitKind`` is one of the payload indexes -------------

def _redis_info(*names: str) -> list:
    attributes = [[b"identifier", n.encode(), b"attribute", n.encode(), b"type", b"TAG"] for n in names]
    return [b"index_name", b"c_idx", b"attributes", attributes, b"num_docs", b"3", b"indexing", b"0", b"percent_indexed", b"1"]


def _redis_service(*index_fields: str) -> RedisVectorService:
    from unittest.mock import AsyncMock, MagicMock

    from app.services.vector_db.redis.config import RedisVectorConfig
    svc = RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    svc.client = MagicMock()
    svc.client.execute_command = AsyncMock(side_effect=lambda *a, **k: _redis_info(*index_fields))
    return svc


def _summary_query() -> str:
    from app.services.vector_db.redis.utils import filter_expression_to_redis_query

    return filter_expression_to_redis_query(summary_only_for_code(FilterExpression(must=[FieldCondition("metadata.orgId", ORG)]), "summary"))


def test_unit_kind_is_a_payload_keyword_index() -> None:
    from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES

    assert (UNIT_KIND_FIELD, {"type": "keyword"}) in PAYLOAD_KEYWORD_INDEXES


async def test_redis_accepts_the_summary_condition_on_an_index_made_from_the_payload_indexes() -> None:
    from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES

    await _redis_service(*(f.replace(".", "_") for f, _ in PAYLOAD_KEYWORD_INDEXES))._require_indexed("c_idx", _summary_query())


async def test_redis_still_refuses_the_summary_condition_on_an_index_that_lacks_the_field() -> None:
    """An index made before the field was indexed stays refused (fail closed) until the registry's startup reconcile ALTERs it in."""
    from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
    from app.services.vector_db.redis.errors import FilterFieldNotIndexed

    old = [f.replace(".", "_") for f, _ in PAYLOAD_KEYWORD_INDEXES if f != UNIT_KIND_FIELD]
    with pytest.raises(FilterFieldNotIndexed):
        await _redis_service(*old)._require_indexed("c_idx", _summary_query())


@pytest.mark.parametrize("org_param", [1, 4, 9])
def test_the_pgvector_probe_binds_the_org_parameter_it_is_given(org_param: int) -> None:
    """The probe scopes ``point_text`` to the org by the caller's org parameter, like the membership probes; not a fixed ``$1``."""
    compiled = compile_filter(summary_only_for_code(FilterExpression(), "summary"), first_param=20, org_param=org_param)
    assert f"px.org_id = ${org_param} AND" in compiled.where
