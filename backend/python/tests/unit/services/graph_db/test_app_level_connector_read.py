"""The connector read behind the search access list, for an app that opens every record (APP_LEVEL) to whoever passes its gate.

Every live path (cache off, a metadata filter, a time range, a shared timeline walk, copies, a bounded read, a pinned read) goes through
``_get_virtual_ids_for_connector``. For such an app it reads the app's records of the request's orgId, with the same filters and dates, in
bounded pages, and keeps what ``check_access`` admits, instead of walking the inheritance edges, which leave out a record only filed under the
app; a member of the app (check_access's open-app-member arm) is kept as read and never asked; with a row limit at most that many others are
asked, and one left over raises ``ReadBudgetExceeded``; a failed read raises or answers nothing for that app, never a walk. The cached map holds
the candidates by record id; each request reads them again and decides them (``_decide_app_candidates``). Real
stores, each read against the reference model: ``tests/permissions/test_app_level_search_every_path.py``.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.inheritance_walk import WalkBounds
from app.services.graph_db.dated_scope import DatedRow, ReadBudgetExceeded
from app.services.graph_db.interface.graph_db_provider import AccessCheck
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
    _deciding(provider)
    return provider, seen


def _deciding(provider, denied: frozenset[str] = frozenset(), placeholders: frozenset[str] = frozenset()) -> None:
    """``check_access`` admits every asked node but ``denied``, and reports ``placeholders`` as stubs."""
    async def check_access(user_key: str, org_id: str, *, node_ids=(), **_: object) -> AccessCheck:
        return AccessCheck(node_ids=frozenset(node_ids) - denied, placeholder_ids=frozenset(node_ids) & placeholders)

    provider.check_access = AsyncMock(side_effect=check_access)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"grants": "read once"})


def _no_walk(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    walked: list[object] = []

    async def walk(seeds, *_: object, **__: object) -> list[tuple]:
        walked.append(seeds)
        return [("v-walk", "r-walk")]

    monkeypatch.setattr(neo4j_provider, "walk_inheritance", walk)
    return walked


WIDE_SEED = [{"seeds": ["app-node"], "appWide": True, "userKey": "key-1"}]


@pytest.mark.asyncio
async def test_an_app_level_app_is_read_whole_with_the_walks_filters_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    walked = _no_walk(monkeypatch)
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [[False, "v1", "r1"], [False, "v1", "r0"], [False, "v2", "r2"]], "count": 3, "last": "e3"}])

    found = await provider._get_virtual_ids_for_connector(
        "user-1", "org-1", "conn-app", {"categories": ["Legal"]}, time_range={"source_created_after_ms": 5}, raise_on_error=True)

    assert found == {"v1": "r0", "v2": "r2"}
    assert walked == []
    (seed, _), (query, parameters) = seen
    assert "$appLevel" in seed
    assert query.startswith("MATCH (r:Record {connectorId: $connectorId}) WHERE elementId(r) > $after AND r.orgId = $orgId AND")
    assert "BELONGS_TO_CATEGORY" in query and "sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in query
    assert parameters["categoryNames"] == ["Legal"] and parameters["sourceCreatedAfterMs"] == 5
    assert (parameters["after"], parameters["page"]) == ("", 4)      # a page of the walk's size, from the start
    provider.check_access.assert_awaited_once_with("key-1", "org-1", node_ids=["r1", "r0", "r2"], access={"grants": "read once"})


@pytest.mark.asyncio
async def test_an_app_level_app_keeps_only_what_the_access_check_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record the check denies (no path places it under the app, its orgId is not the request's) or reports as a placeholder is left
    out, and a vrid falls to the smallest record the check admits."""
    _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": [[False, "v1", "r0"], [False, "v1", "r1"], [False, "v2", "r2"], [False, "v3", "r3"],
                                                 [True, "v4", "r4"]], "count": 5, "last": "e5"}],
                         [{"leaves": [], "count": 0, "last": ""}])
    _deciding(provider, denied=frozenset({"r0", "r2", "r4"}), placeholders=frozenset({"r3"}))

    # r4 is a member: kept as read and never asked (the check would admit it; the fake here would not)
    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1", "v4": "r4"}
    provider.get_knowledge_hub_access_v3.assert_awaited_once_with("key-1", "org-1")
    ((_, kwargs),) = [(c.args, c.kwargs) for c in provider.check_access.await_args_list]
    assert kwargs["node_ids"] == ["r0", "r1", "r2", "r3"]


@pytest.mark.asyncio
async def test_a_bounded_dated_read_of_an_app_level_app_is_cut_in_the_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_walk(monkeypatch)
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [[False, "v1", "r1", 1, 2, "source"]], "count": 1, "last": "e1"}])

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
    records = [(f"e{i}", [False, f"v{i}", f"r{i}"]) for i in range(1, 8)]      # element ids sort as written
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

    # with a limit, the read stops once that many records were asked: the fifth, in the third page of 2
    want = dict(r[1:] for _, r in records[: None if limit is None else 5])
    assert found == want and walked == []
    assert pages[:2] == [("", 4), ("", 2)]
    assert [after for after, page in pages[1:]] == (["", "e2", "e4", "e6"] if limit is None else ["", "e2", "e4"])


@pytest.mark.asyncio
async def test_a_bounded_read_asks_at_most_its_budget_and_raises_when_records_are_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a row limit, at most that many non-members are asked of check_access, in as few calls as the chunk allows; one left over
    raises, so the bounded read cannot answer a partial list as complete. Members are not counted."""
    _no_walk(monkeypatch)
    rows = [[True, "vm", "rm"]] + [[False, f"v{i:05}", f"r{i:05}"] for i in range(5000)]
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": rows, "count": len(rows), "last": "e"}])
    provider._walk_bounds = AsyncMock(return_value=WalkBounds(child_page=10000))
    _deciding(provider, denied=frozenset(r[2] for r in rows[1:]))

    with pytest.raises(ReadBudgetExceeded):
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, with_dates=True, limit=2001)

    asked = [len(c.kwargs["node_ids"]) for c in provider.check_access.await_args_list]
    assert sum(asked) == 2001 and len(asked) == 2      # ceil(2001 / 2000) calls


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
    provider, _ = _neo4j([{"seeds": ["app-node"], "appWide": app_wide, "userKey": "key-1"}])
    sent: list[str] = []

    async def hinted(query: str, _unhinted: str, parameters: dict, *_: object, **__: object) -> list[dict]:
        sent.append(query)
        return [{"virtualId": v, "recordId": f"r-{v}"} for v in parameters["vrids"]]

    provider._execute_hinted = hinted

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn", raise_on_error=True, virtual_record_ids=["v1"])

    assert found == {"v1": "r-v1"}
    ((query,),) = [sent]
    assert ("INHERIT_PERMISSIONS" in query) is inherits
    assert ("r.orgId = $orgId" in query) is app_wide
    assert provider.check_access.await_count == (1 if app_wide else 0)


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
    assert "FILTER appWide ? record.orgId == @orgId : LENGTH(" in query


@pytest.mark.asyncio
async def test_arango_keeps_only_what_the_access_check_admits_of_an_app_level_app() -> None:
    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        return [{"appWide": True, "userKey": "key-1", "rows": [
            {"virtualRecordId": "v1", "recordId": "r0"}, {"virtualRecordId": "v1", "recordId": "r1"},
            {"virtualRecordId": "v2", "recordId": "r2"}, {"virtualRecordId": "v3", "recordId": "r3"}]}]

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    _deciding(provider, denied=frozenset({"r0", "r2"}), placeholders=frozenset({"r3"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    provider.check_access.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [None, ["v1", "v3"]])
async def test_cached_candidates_are_read_again_by_id_and_only_non_members_are_asked(pinned: list[str] | None) -> None:
    """The cache holds candidates by record id, the same for every user. Each request reads them again by id in one statement: one
    no longer there (deleted, given another orgId, no longer indexed) is dropped, a member is kept as read, and only the others are
    asked of check_access. The smallest admitted record of each vrid wins."""
    provider, seen = _neo4j([{"rows": [["v1", "r1", True], ["v1", "r0", False], ["v3", "r3", False]] + (
        [["v2", "r2", True]] if pinned is None else [])}])
    provider._asking_user = AsyncMock(return_value={"id": "key-1"})
    _deciding(provider, denied=frozenset({"r3"}))
    cached = {"r0": "v1", "r1": "v1", "r2": "v2", "r3": "v3", "gone": "v9"}

    out = await provider._decide_app_candidates("user-1", "org-1", "conn-app", cached, pinned)

    assert out == ({"v1": "r0", "v2": "r2"} if pinned is None else {"v1": "r0"})
    ((query, parameters),) = seen
    assert query.lstrip().startswith("UNWIND $ids AS rid") and "BELONGS_TO]->(:App {id: $connectorId})" in query and "r.orgId = $orgId" in query
    assert parameters["ids"] == (["gone", "r0", "r1", "r2", "r3"] if pinned is None else ["r0", "r1", "r3"])
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r0", "r3"]


@pytest.mark.asyncio
async def test_members_of_a_connector_the_seam_marks_are_asked_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subclass may require every candidate of a connector to be checked: then no member is kept as read, live or cached."""
    _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": [[True, "v1", "r1"], [True, "v2", "r2"]], "count": 2, "last": "e2"}])
    provider._app_members_need_no_check = AsyncMock(return_value=False)
    _deciding(provider, denied=frozenset({"r2"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]

    provider, _ = _neo4j([{"rows": [["v1", "r1", True]]}])
    provider._asking_user = AsyncMock(return_value={"id": "key-1"})
    provider._app_members_need_no_check = AsyncMock(return_value=False)
    _deciding(provider, denied=frozenset({"r1"}))
    assert await provider._decide_app_candidates("user-1", "org-1", "conn-app", {"r1": "v1"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [None, ["v1"]])
async def test_the_cached_map_holds_every_candidate_by_record_id(pinned: list[str] | None) -> None:
    provider, seen = _neo4j([{"pairs": [["r1", "v1"], ["r0", "v1"], ["r2", None]]}])
    provider._execute_hinted = AsyncMock(return_value=[{"pairs": [["r1", "v1"], ["r0", "v1"], ["r2", None]]}])

    out = await provider._get_all_virtual_ids_for_connector("conn-app", pinned, org_id="org-1")

    assert out == {"r1": "v1", "r0": "v1"}
    if pinned is None:
        ((query, parameters),) = seen
        assert "r.orgId = $orgId" in query and parameters["orgId"] == "org-1" and "BELONGS_TO" not in query


@pytest.mark.asyncio
async def test_arango_asks_no_member_and_raises_when_a_bounded_read_is_cut() -> None:
    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        assert bind_vars["wideLimit"] == 3 and "LIMIT @wideLimit" in query
        return [{"appWide": True, "userKey": "key-1", "rows": [
            {"virtualRecordId": "vm", "recordId": "rm", "member": True},
            {"virtualRecordId": "v1", "recordId": "r1", "member": False},
            {"virtualRecordId": "v2", "recordId": "r2", "member": False}]}]

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    _deciding(provider, denied=frozenset({"r1", "r2", "rm"}))

    with pytest.raises(ReadBudgetExceeded):     # three rows for a limit of two: cut, and only the member is admitted
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, with_dates=True, limit=2)
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]


@pytest.mark.asyncio
async def test_arango_asks_members_too_of_a_connector_the_seam_marks() -> None:
    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        return [{"appWide": True, "userKey": "key-1", "rows": [
            {"virtualRecordId": "v1", "recordId": "r1", "member": True}, {"virtualRecordId": "v2", "recordId": "r2", "member": True}]}]

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    provider._app_members_need_no_check = AsyncMock(return_value=False)
    _deciding(provider, denied=frozenset({"r2"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]


class _Refused(Exception):
    error_num = ArangoHTTPProvider._FORCED_HINT_REFUSED


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True], ids=["hinted", "hint-refused"])
async def test_an_arango_pinned_read_finds_its_records_by_the_virtual_record_id_index(refused: bool) -> None:
    """The pinned read forces the (virtualRecordId, orgId) index, found by its fields: left to the planner it scanned the connector.
    An index dropped after its name was found is read again without the hint, and looked up again later."""
    hint = 'OPTIONS { indexHint: "idx_vrid_org", forceIndexHint: true }'
    sent: list[str] = []

    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        sent.append(query)
        if refused and hint in query:
            raise _Refused("forced index hint refused")
        return [{"appWide": False, "rows": [{"virtualRecordId": "v1", "recordId": "r1"}]}]

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    provider._records_index_hint = AsyncMock(return_value=hint)
    provider._forget_records_index = MagicMock()

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn", raise_on_error=True, virtual_record_ids=["v1"]) == {"v1": "r1"}
    provider._records_index_hint.assert_awaited_once_with(["virtualRecordId", "orgId"])
    assert hint in sent[0] and "record.virtualRecordId == v AND record.orgId == @orgId" in sent[0]
    assert len(sent) == (2 if refused else 1) and (not refused or hint not in sent[1])
    assert provider._forget_records_index.call_count == (1 if refused else 0)
