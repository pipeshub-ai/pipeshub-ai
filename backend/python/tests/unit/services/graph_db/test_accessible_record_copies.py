"""``get_accessible_virtual_record_copies``: every record of a virtual record id that passed the enumeration, with
nothing dropped for sharing the id. A search under people lets the smallest readable copy decide, so this
list must not depend on which copy a walk met first, must apply every narrowing the one-record map applies, must read
live (a cached map keeps one record per id), and must raise rather than answer short."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import PermissionModel
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.dated_scope import (
    DatedRow,
    copies_of,
    rows_within,
    shared_dated_scope,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = pytest.mark.asyncio

ORG, USER = "org-1", "user-1"
APPS = [{"id": "drive-1", "type": "DRIVE", "permissionModel": PermissionModel.RECORD_LEVEL.value},
        {"id": "s3-1", "type": "S3", "permissionModel": PermissionModel.APP_LEVEL.value},
        {"id": "demo-1", "type": "DRIVE"},
        {"id": "kb-1", "type": "KB"}]
ROWS: dict[str, list[DatedRow]] = {
    # v1 is one content in two connectors and twice in one (two records), v2 in one; a row without ids is skipped
    "drive-1": [DatedRow("v1", "r-drive-b", 100), DatedRow("v1", "r-drive-a", 100), DatedRow("v2", "r-drive-c", 100),
                DatedRow(None, "r-drive-x", 100)],  # type: ignore[arg-type]
    "s3-1": [DatedRow("v1", "r-s3", 100)],
    "demo-1": [DatedRow("v1", "r-demo", 100)],
    "kb": [DatedRow("v2", "r-kb", 100), DatedRow("v3", "r-kb-late", 9_000)],
}


def _cache() -> MagicMock:
    cache = MagicMock(spec=AccessibleRecordsCache)
    cache.enabled = True
    for name in ("get_or_compute_kb", "get_or_compute_app_connector", "get_or_compute_user_connector"):
        setattr(cache, name, AsyncMock(side_effect=AssertionError("a copies read never reads a cached map")))
    return cache


def _loaders(provider: Any) -> None:  # noqa: ANN401
    async def connector(_u: str, _o: str, connector_id: str, _meta: Any, **kw: Any) -> list[DatedRow]:  # noqa: ANN401
        assert kw["with_dates"] is True and kw["raise_on_error"] is True
        return list(ROWS[connector_id])

    async def kb(_u: str, _o: str, _kbs: Any, _meta: Any, **kw: Any) -> list[DatedRow]:  # noqa: ANN401
        assert kw["with_dates"] is True and kw["raise_on_error"] is True
        return list(ROWS["kb"])

    provider._get_virtual_ids_for_connector = AsyncMock(side_effect=connector)
    provider._get_kb_virtual_ids = AsyncMock(side_effect=kb)


def _neo4j() -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=_cache())
    provider.client = MagicMock()
    provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
    provider.get_gated_apps = AsyncMock(return_value=APPS)
    _loaders(provider)
    return provider


def _arango() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql = AsyncMock(return_value=["kb-1"])  # the KB-type lookup
    provider._get_user_app_ids = AsyncMock(return_value=[a["id"] for a in APPS])
    _loaders(provider)
    return provider


MAKERS = pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])


@MAKERS
async def test_every_passing_record_is_kept_sorted(make: Any) -> None:  # noqa: ANN401
    provider = make()
    got = await provider.get_accessible_virtual_record_copies(USER, ORG)
    assert got == {
        "v1": ("r-demo", "r-drive-a", "r-drive-b", "r-s3"),
        "v2": ("r-drive-c", "r-kb"),
        "v3": ("r-kb-late",),
    }


@MAKERS
async def test_the_one_record_map_names_one_of_the_copies(make: Any) -> None:  # noqa: ANN401
    provider = make()
    copies = await provider.get_accessible_virtual_record_copies(USER, ORG)
    provider._get_virtual_ids_for_connector = AsyncMock(
        side_effect=lambda _u, _o, c, _m, **_kw: {r.virtual_id: r.record_id for r in reversed(ROWS[c]) if r.virtual_id},
    )
    provider._get_kb_virtual_ids = AsyncMock(return_value={"v2": "r-kb", "v3": "r-kb-late"})
    if isinstance(provider, Neo4jProvider):
        provider.accessible_records_cache = None
    one = await provider.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True)
    assert set(one) == set(copies) and all(one[v] in copies[v] for v in one)


@MAKERS
async def test_the_demo_exclusion_and_the_metadata_filters_apply(make: Any) -> None:  # noqa: ANN401
    provider = make()
    got = await provider.get_accessible_virtual_record_copies(
        USER, ORG, {"departments": ["Legal"]}, exclude_app_ids=frozenset({"demo-1"}),
    )
    assert "r-demo" not in got["v1"]
    asked = {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list}
    assert "demo-1" not in asked
    assert all(c.args[3] == {"departments": ["Legal"]} for c in provider._get_virtual_ids_for_connector.await_args_list)
    assert all(c.args[3] == {"departments": ["Legal"]} for c in provider._get_kb_virtual_ids.await_args_list)


@MAKERS
async def test_the_time_range_is_read_in_the_walk(make: Any) -> None:  # noqa: ANN401
    provider = make()
    window = {"source_created_before_ms": 1_000}
    got = await provider.get_accessible_virtual_record_copies(USER, ORG, time_range=window)
    assert "v3" not in got  # created 9,000: outside the range
    for call in [*provider._get_virtual_ids_for_connector.await_args_list, *provider._get_kb_virtual_ids.await_args_list]:
        assert call.kwargs["time_range"] == window


@MAKERS
async def test_a_failed_walk_raises(make: Any) -> None:  # noqa: ANN401
    provider = make()
    provider._get_kb_virtual_ids = AsyncMock(side_effect=RuntimeError("graph down"))
    with pytest.raises(RuntimeError):
        await provider.get_accessible_virtual_record_copies(USER, ORG)


@MAKERS
async def test_a_strict_empty_scope_has_no_copies(make: Any) -> None:  # noqa: ANN401
    provider = make()
    assert await provider.get_accessible_virtual_record_copies(USER, ORG, {"strictScope": True}) == {}
    provider._get_virtual_ids_for_connector.assert_not_awaited()


async def test_rows_within_shares_the_span_walk_and_keeps_every_row() -> None:
    calls: list[Any] = []

    async def load(span: Any) -> list[DatedRow]:  # noqa: ANN401
        calls.append(span)
        return [DatedRow("v1", "r-a", 100), DatedRow("v1", "r-b", 500), DatedRow("v1", "r-c", 5_000)]

    with shared_dated_scope({}) as scope:
        first = await rows_within(scope, "k", load, {"source_created_before_ms": 1_000})
        second = await rows_within(scope, "k", load, {"source_created_after_ms": 400})
    assert calls == [{}]
    assert [r.record_id for r in first] == ["r-a", "r-b"]
    assert [r.record_id for r in second] == ["r-b", "r-c"]
    assert copies_of([first, second]) == {"v1": ("r-a", "r-b", "r-c")}


async def test_rows_within_without_a_scope_reads_the_range_itself() -> None:
    load = AsyncMock(return_value=[DatedRow("v1", "r-a", 100)])
    assert await rows_within(None, "k", load, None) == [DatedRow("v1", "r-a", 100)]
    load.assert_awaited_once_with(None)


def _walk_providers() -> list[tuple[str, Any, list[str]]]:
    """Each store's provider with its real walks and a client that records the query text, and the text that only
    shapes the returned rows (the dated columns and the one-record dedup), which the comparison removes."""
    from app.services.graph_db.arango import arango_http_provider as arango_mod
    from app.services.graph_db.neo4j import neo4j_provider as neo4j_mod

    neo4j = Neo4jProvider(MagicMock(), MagicMock())
    neo4j.client = MagicMock()
    # One seed, so the connector walk reads the level below it (where its gates are) as well.
    neo4j.client.execute_query = AsyncMock(side_effect=lambda query, *_, **__: [{"seeds": ["seed-1"]}] if "AS seeds" in query else [])
    arango = ArangoHTTPProvider(MagicMock(), MagicMock())
    arango.execute_query = AsyncMock(return_value=[])
    return [
        ("neo4j", neo4j, [neo4j_mod._DATED_PAIR_COLUMNS, neo4j_mod._DATED_PAIR_FIELDS, neo4j_mod._DATED_COLUMNS,
                          ", r.sourceCreatedAtTimestamp, r.sourceLastModifiedTimestamp, r." + neo4j_mod.SOURCE_TIMESTAMP_ORIGIN_FIELD]),
        ("arango", arango, [arango_mod._AQL_DEDUPED_RETURN, arango_mod._AQL_DATED_RETURN, arango_mod._AQL_DATED_FIELDS]),
    ]


def _gates(query: str, shaping: list[str]) -> list[str]:
    for text in shaping:
        query = query.replace(text, "")
    return [line.strip() for line in query.splitlines() if line.strip() and not line.strip().startswith("RETURN")]


@pytest.mark.parametrize("store", ["neo4j", "arango"])
@pytest.mark.parametrize("walk", ["connector", "kb"])
async def test_the_copies_walk_applies_exactly_the_one_record_walks_gates(store: str, walk: str) -> None:
    """The copies read (``with_dates``) and the one-record read run one query text: the indexed, live, connector,
    metadata, type and time gates are the same lines; only the returned columns differ."""
    _, provider, shaping = next(p for p in _walk_providers() if p[0] == store)
    client = provider.client.execute_query if store == "neo4j" else provider.execute_query
    meta = {"departments": ["Legal"]}
    window = {"source_created_before_ms": 1_000}
    texts: list[str] = []
    for with_dates in (False, True):
        client.reset_mock()
        if walk == "connector":
            await provider._get_virtual_ids_for_connector(
                USER, ORG, "drive-1", meta, time_range=window, raise_on_error=True, with_dates=with_dates,
            )
        else:
            await provider._get_kb_virtual_ids(
                USER, ORG, None, meta, time_range=window, raise_on_error=True, with_dates=with_dates,
            )
        # Neo4j reads a connector's records in statements below the seeds: every statement of the read is compared
        # (not the memory-limit read the first walk makes and later walks reuse, nor the planning of the seed read).
        statements = (c.args[0] if c.args else c.kwargs["query"] for c in client.await_args_list)
        texts.append("\n".join(q for q in statements if not q.lstrip().startswith("SHOW SETTINGS")
                               and "EXPLAIN " not in q and "queryJmx" not in q))
    one, dated = texts
    assert _gates(one, shaping) == _gates(dated, shaping)
    searchable = "indexingStatus" in one and "hasIndexedCopy" in one
    assert searchable and "isDeleted" in one     # the indexed and live gates are there in both
