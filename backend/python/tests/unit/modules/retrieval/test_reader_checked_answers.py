"""Under people, nothing the reader sees depends on a record they cannot read: the entity filter's message,
the empty-map answer (status and code) and the people filter's "too broad" decision are each the same with and
without a record the enumeration admits but the access check denies (a RESTRICTED page seen by a member of its
space). Each test runs one search in both worlds and compares what the reader sees.

A people filter is answered by the record-filter engine, whose deleted-world rule (and "too broad" on readable matches
only) is pinned in ``test_record_filter_engine.py`` and ``test_record_filter_engine_review.py`` and on real stores in
``tests/integration/graph_db/test_record_filter_*``; the cases here run on the record-level path an empty people list
keeps."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.retrieval.retrieval_service import RetrievalService, _RecordCopies
from app.services.graph_db.interface.graph_db_provider import AccessCheck

pytestmark = pytest.mark.asyncio
ORG = "o1"
WITH_PAGE = {"v-restricted": "r-restricted", "v-readable": "r-readable"}
WITHOUT_PAGE = {"v-readable": "r-readable"}


def _service(enumerated: dict[str, str], readable: set[str], graph: Any = None) -> RetrievalService:  # noqa: ANN401
    registry = MagicMock()
    registry.strategy_name = "single"
    vectors = MagicMock()
    vectors.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
    vectors.supports_scope_filter = False
    graph = graph or MagicMock()

    async def check_access(_k: str, _o: str, *, virtual_record_ids: Any = (), node_ids: Any = (), **_kw: Any) -> AccessCheck:  # noqa: ANN401
        return AccessCheck(
            node_ids=frozenset(n for n in set(node_ids) if n.replace("r-", "v-") in readable),
            node_ids_in_scope=frozenset(n for n in set(node_ids) if n.replace("r-", "v-") in readable),
            records_by_vrid={v: v.replace("v-", "r-") for v in list(virtual_record_ids) if v in readable},
        )

    graph.check_access = AsyncMock(side_effect=check_access)
    graph.get_records_by_record_ids = AsyncMock(return_value=[])
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        s = RetrievalService(logging.getLogger("reader-checked"), MagicMock(), registry, vectors, graph, MagicMock())
    s.publications = MagicMock()
    s.publications.enabled = AsyncMock(return_value=False)
    s._resolve_search_scope = AsyncMock(return_value=(None, _RecordCopies({v: (r,) for v, r in enumerated.items()}), {"_key": "k-mei"}))  # type: ignore[method-assign]
    s._notice_app_ids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    s._notice_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]
    s._excluded_demo_apps = AsyncMock(return_value=frozenset())  # type: ignore[method-assign]

    # the index ranks the restricted record first and returns only what the filter names
    async def search(_q: list[str], flt: Any, limit: int, *_a: Any, **_kw: Any) -> list:  # noqa: ANN401
        named = set((flt or {}).get("must", {}).get("virtualRecordId") or [])
        out = [{"metadata": {"virtualRecordId": v, "orgId": ORG, "point_id": f"pt-{v}", "blockIndex": 0, "isBlockGroup": False},
                "score": 1.0, "content": v}
               for v in ("v-restricted", "v-readable") if v in named]
        return out[:limit]

    s._execute_parallel_searches = search  # type: ignore[method-assign]
    return s


def _seen(r: dict) -> tuple:
    return (r.get("status"), r.get("status_code"), r.get("message"), r.get("searchResults"))


def _entity_matches(matched: set[str]) -> AsyncMock:
    """The entity filter as it behaves: its match cut to the map it is given."""
    async def run(_org: str, _user: str, _raw: object, _f: Any, _t: Any, accessible: dict | None, **_kw: Any) -> tuple:  # noqa: ANN401
        return sorted(v for v in matched if accessible is None or v in accessible), None
    return AsyncMock(side_effect=run)


async def test_entity_filter_message_does_not_tell_an_unreadable_match() -> None:
    """types + an entity filter that matches only the restricted page."""
    groups = {"people": [], "entityFilters": [{"type": "topic", "id": "t-falcon"}]}
    with_page = _service(WITH_PAGE, {"v-readable"})
    with_page._entity_filter_virtual_ids = _entity_matches({"v-restricted"})  # type: ignore[method-assign]
    without = _service(WITHOUT_PAGE, {"v-readable"})
    without._entity_filter_virtual_ids = _entity_matches(set())  # type: ignore[method-assign]
    a = await with_page.search_with_filters(["falcon"], "u-mei", ORG, filter_groups=groups, limit=1)
    b = await without.search_with_filters(["falcon"], "u-mei", ORG, filter_groups=groups, limit=1)
    assert _seen(a) == _seen(b)
    # the entity filter never saw the page
    assert with_page._entity_filter_virtual_ids.await_args.args[5] == {"v-readable": "r-readable"}


async def test_entity_match_counts_only_through_the_record_the_map_names() -> None:
    """Under people the entity filter keeps a virtual record id only when the mention is on the very record
    the reader-checked map names: a mention on another, unreadable copy of the same content does not count."""
    service = _service(WITHOUT_PAGE, {"v-readable"})
    service.graph_provider.get_records_for_named_entities = AsyncMock(return_value={"hits": [
        {"recordId": "r-copy-restricted", "virtualRecordId": "v-shared", "connectorId": "c"},
        {"recordId": "r-readable", "virtualRecordId": "v-readable", "connectorId": "c"},
    ], "truncated": False})
    scoped = {"v-shared": "r-copy-readable", "v-readable": "r-readable"}
    exact, _ = await service._entity_filter_virtual_ids(
        ORG, "u-mei", {"entityIds": ["e1"]}, {}, None, scoped, record_exact=True,
    )
    assert exact == ["v-readable"]
    loose, _ = await service._entity_filter_virtual_ids(ORG, "u-mei", {"entityIds": ["e1"]}, {}, None, scoped)
    assert sorted(loose) == ["v-readable", "v-shared"]  # outside people: unchanged
