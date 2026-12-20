"""The connector read behind the search access list, for an app that opens every record (APP_LEVEL) to whoever passes its gate.

Every live path (cache off, a metadata filter, a time range, a shared timeline walk, copies, a bounded read, a pinned read) goes through
``_get_virtual_ids_for_connector``. For such an app it must read every record of the app, with the same filters and dates, not walk the inheritance
edges, which leave out a record only filed under the app; a failed read raises or answers nothing for that app, never a walk. Real stores:
``tests/permissions/test_app_level_search_every_path.py``.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.inheritance_walk import WalkBounds
from app.services.graph_db.dated_scope import DatedRow
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import graph_read_errors
from tests.support.log_capture import failure_line


def _neo4j(*answers: object) -> tuple[Neo4jProvider, list[tuple[str, dict]]]:
    """A provider whose queries answer ``answers`` in turn (an exception is raised); the queries it ran."""
    seen: list[tuple[str, dict]] = []
    left = list(answers)

    async def execute_query(query: str, parameters: dict | None = None, **_: object) -> object:
        seen.append((query, dict(parameters or {})))
        answer = left.pop(0) if left else []
        if isinstance(answer, Exception):
            raise answer
        return answer

    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider.client = MagicMock()
    provider.client.execute_query = execute_query
    provider._walk_bounds = AsyncMock(return_value=WalkBounds(child_page=4))
    return provider, seen


def _no_walk(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    walked: list[object] = []

    async def walk(seeds, *_: object, **__: object) -> list[tuple]:
        walked.append(seeds)
        return [("v-walk", "r-walk")]

    monkeypatch.setattr(neo4j_provider, "walk_inheritance", walk)
    return walked


WIDE_SEED = [{"seeds": ["app-node"], "appWide": True}]


@pytest.mark.asyncio
async def test_an_app_level_app_is_read_whole_with_the_walks_filters_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    walked = _no_walk(monkeypatch)
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [["v1", "r1"], ["v1", "r0"], ["v2", "r2"]], "count": 3, "last": "e3"}])

    found = await provider._get_virtual_ids_for_connector(
        "user-1", "org-1", "conn-app", {"categories": ["Legal"]}, time_range={"source_created_after_ms": 5}, raise_on_error=True)

    assert found == {"v1": "r0", "v2": "r2"}
    assert walked == []
    (seed, _), (query, parameters) = seen
    assert "$appLevel" in seed
    assert query.startswith("MATCH (r:Record {connectorId: $connectorId}) WHERE elementId(r) > $after AND")
    assert "BELONGS_TO_CATEGORY" in query and "sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in query
    assert parameters["categoryNames"] == ["Legal"] and parameters["sourceCreatedAfterMs"] == 5
    assert (parameters["after"], parameters["page"]) == ("", 4)      # a page of the walk's size, from the start


@pytest.mark.asyncio
async def test_a_bounded_dated_read_of_an_app_level_app_is_cut_in_the_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_walk(monkeypatch)
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [["v1", "r1", 1, 2, "source"]], "count": 1, "last": "e1"}])

    rows = await provider._get_virtual_ids_for_connector(
        "user-1", "org-1", "conn-app", raise_on_error=True, with_dates=True, limit=3)

    assert rows == [DatedRow("v1", "r1", 1, 2, "source")]
    query, parameters = seen[1]
    assert "LIMIT $page" in query and parameters["page"] == 3 and "r.sourceCreatedAtTimestamp" in query


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [None, 5])
async def test_an_app_level_app_refused_for_memory_is_read_again_in_smaller_pages(
    monkeypatch: pytest.MonkeyPatch, limit: int | None,
) -> None:
    """A page the store refuses for memory is read again in halves, resuming after the last record read: the whole app (or the
    first ``limit`` of it) comes back, and the walk is never asked."""
    walked = _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED)
    records = [(f"e{i}", [f"v{i}", f"r{i}"]) for i in range(1, 8)]      # element ids sort as written
    pages: list[tuple[str, int]] = []

    async def execute_query(query: str, parameters: dict | None = None, **_: object) -> object:
        if "$appLevel" in query:
            return WIDE_SEED
        after, page = parameters["after"], parameters["page"]
        pages.append((after, page))
        if page > 2:
            raise RuntimeError("Neo.TransientError.General.MemoryPoolOutOfMemoryError: the transaction needs more memory")
        rows = [r for e, r in records if e > after][:page]
        last = max((e for e, _ in records if e > after), default="") if len(rows) < page else [e for e, _ in records if e > after][page - 1]
        return [{"leaves": rows, "count": len(rows), "last": last}]

    provider.client.execute_query = execute_query

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, limit=limit)

    want = dict(r for _, r in records) if limit is None else dict(r for _, r in records[:6])  # pages of 2 stop at the page that reaches 5
    assert found == want and walked == []
    assert pages[:2] == [("", 4), ("", 2)]
    assert [after for after, page in pages[1:]] == ["", "e2", "e4", "e6"][: len(pages) - 1]


@pytest.mark.asyncio
async def test_any_other_app_is_walked(monkeypatch: pytest.MonkeyPatch) -> None:
    walked = _no_walk(monkeypatch)
    provider, seen = _neo4j([{"seeds": ["app-node"], "appWide": False}])

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-rec", raise_on_error=True)

    assert found == {"v-walk": "r-walk"} and walked == [["app-node"]] and len(seen) == 1


@pytest.mark.asyncio
async def test_a_failed_whole_app_read_raises_when_asked_and_is_never_walked(monkeypatch: pytest.MonkeyPatch) -> None:
    walked = _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, graph_read_errors.unmarked())

    with pytest.raises(ConnectionError):
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)
    assert walked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("make_error", "error_class", "level"), graph_read_errors.CASES)
async def test_a_failed_whole_app_read_answers_nothing_and_logs_once_without_driver_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, make_error, error_class, level,
) -> None:
    walked = _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, make_error())
    provider.logger = logging.getLogger("test.app_level_connector_read")
    caplog.set_level(logging.DEBUG, logger="test.app_level_connector_read")

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app") == {}

    assert walked == []
    fields = failure_line(caplog.records, "graph.provider.failed", error_class, level, *graph_read_errors.SENTINELS,
                          handler="_get_virtual_ids_for_connector")
    assert (fields["op"], fields["connector_id"]) == ("_get_virtual_ids_for_connector", "conn-app")


@pytest.mark.asyncio
async def test_arango_reads_an_app_level_app_whole_and_runs_only_the_arm_that_applies() -> None:
    seen: list[tuple[str, dict]] = []

    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        seen.append((query, dict(bind_vars or {})))
        return []

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query

    await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", {"categories": ["Legal"]}, raise_on_error=True)

    ((query, bind_vars),) = seen
    assert bind_vars["appLevel"] == "APP_LEVEL"
    whole, walk = query.split("FILTER appWide\n", 1)[1].split("FILTER NOT appWide", 1)
    # a ternary's subqueries both run, so each arm must stop before it reads anything when it does not apply
    assert whole.lstrip().startswith("FOR record IN records") and walk.lstrip().startswith("FOR seed IN UNION_DISTINCT")
    assert whole.count("@categoryNames") == walk.count("@categoryNames") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("app_wide", "inherits"), [(True, False), (False, True)], ids=["app-level", "record-level"])
async def test_a_pinned_read_of_an_app_level_app_keeps_every_pinned_record_of_it(app_wide: bool, inherits: bool) -> None:
    provider, _ = _neo4j([{"seeds": ["app-node"], "appWide": app_wide}])
    sent: list[str] = []

    async def hinted(query: str, _unhinted: str, parameters: dict, *_: object, **__: object) -> list[dict]:
        sent.append(query)
        return [{"virtualId": v, "recordId": f"r-{v}"} for v in parameters["vrids"]]

    provider._execute_hinted = hinted

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn", raise_on_error=True, virtual_record_ids=["v1"])

    assert found == {"v1": "r-v1"}
    ((query,),) = [sent]
    assert ("INHERIT_PERMISSIONS" in query) is inherits


@pytest.mark.asyncio
async def test_arango_pinned_read_keeps_an_app_level_apps_records_without_an_inheritance_path() -> None:
    seen: list[str] = []

    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        seen.append(query)
        return []

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query

    await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, virtual_record_ids=["v1"])

    ((query,),) = [seen]
    assert "FILTER appWide OR LENGTH(" in query
