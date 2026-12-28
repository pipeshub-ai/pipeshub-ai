"""The connector read behind the search access list, for an app that opens every record (APP_LEVEL) to whoever passes its gate.

Every live path (cache off, a metadata filter, a time range, a shared timeline walk, copies, a bounded read, a pinned read) goes through
``_get_virtual_ids_for_connector``. For such an app it reads the app's records of the request's orgId, with the same filters and dates, in
bounded pages, and keeps what ``check_access`` admits, instead of walking the inheritance edges, which leave out a record only filed under the
app; a member of the app (check_access's open-app-member arm) is kept as read and never asked; with a row limit at most that many others are
asked, and one left over raises ``ReadBudgetExceeded``; a failed read raises or answers nothing for that app, never a walk. Such a connector is
read live whether the accessible-records cache is on or off. Real stores, each read against the reference model:
``tests/permissions/test_app_level_search_every_path.py``.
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
        if "EXPLAIN " in query or "queryJmx" in query:
            return []  # a cold statement being planned, or the server's start time: neither is a read of the graph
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



def _arango_rows(app_wide: bool, rows: list[dict]) -> list[dict]:
    """The ArangoDB connector read's answer: one row per record, each saying whether the app-level arm ran and whose read it is."""
    return [{**r, "appWide": app_wide, "userKey": "key-1"} for r in rows]


WIDE_SEED = [{"seeds": ["app-node"], "appWide": True, "userKey": "key-1"}]


@pytest.mark.asyncio
async def test_an_app_level_app_is_read_whole_with_the_walks_filters_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    walked = _no_walk(monkeypatch)
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [[False, None, "v1", "r1"], [False, None, "v1", "r0"], [False, None, "v2", "r2"]], "count": 3, "last": "e3"}])

    found = await provider._get_virtual_ids_for_connector(
        "user-1", "org-1", "conn-app", {"categories": ["Legal"]}, time_range={"source_created_after_ms": 5}, raise_on_error=True)

    assert found == {"v1": "r0", "v2": "r2"}
    assert walked == []
    (seed, _), (query, parameters) = seen
    assert "AS appWide" in seed
    assert query.startswith("OPTIONAL MATCH (kh_app:App {id: $connectorId}) WITH kh_app LIMIT 1 MATCH (r:Record {connectorId: $connectorId}) "
                            "WHERE elementId(r) > $after AND r.orgId = $orgId AND")
    assert "BELONGS_TO_CATEGORY" in query and "sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in query
    assert parameters["categoryNames"] == ["Legal"] and parameters["sourceCreatedAfterMs"] == 5
    assert (parameters["after"], parameters["page"]) == ("", 4)      # a page of the walk's size, from the start
    provider.check_access.assert_awaited_once_with("key-1", "org-1", node_ids=["r1", "r0", "r2"], access={"grants": "read once"})


@pytest.mark.asyncio
async def test_an_app_level_app_keeps_only_what_the_access_check_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record the check denies (no path places it under the app, its orgId is not the request's) or reports as a placeholder is left
    out, and a vrid falls to the smallest record the check admits."""
    _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": [[False, None, "v1", "r0"], [False, None, "v1", "r1"], [False, None, "v2", "r2"], [False, None, "v3", "r3"],
                                                 [True, None, "v4", "r4"]], "count": 5, "last": "e5"}],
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
    provider, seen = _neo4j(WIDE_SEED, [{"leaves": [[False, None, "v1", "r1", 1, 2, "source"]], "count": 1, "last": "e1"}])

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
    records = [(f"e{i}", [False, None, f"v{i}", f"r{i}"]) for i in range(1, 8)]      # element ids sort as written
    pages: list[tuple[str, int]] = []

    async def execute_query(query: str, parameters: dict | None = None, **_: object) -> object:
        if "AS appWide" in query:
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
    want = dict(r[2:] for _, r in records[: None if limit is None else 5])
    assert found == want and walked == []
    assert pages[:2] == [("", 4), ("", 2)]
    assert [after for after, page in pages[1:]] == (["", "e2", "e4", "e6"] if limit is None else ["", "e2", "e4"])


@pytest.mark.asyncio
async def test_a_bounded_read_asks_at_most_its_budget_and_raises_when_records_are_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a row limit, at most that many non-members are asked of check_access, in as few calls as the chunk allows; one left over
    raises, so the bounded read cannot answer a partial list as complete. Members are not counted."""
    _no_walk(monkeypatch)
    rows = [[True, None, "vm", "rm"]] + [[False, None, f"v{i:05}", f"r{i:05}"] for i in range(5000)]
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": rows, "count": len(rows), "last": "e"}])
    provider._walk_bounds = AsyncMock(return_value=WalkBounds(child_page=10000))
    _deciding(provider, denied=frozenset(r[3] for r in rows[1:]))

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
    assert "appLevel" not in bind_vars and 'appDoc.permissionModel == "APP_LEVEL" AND appDoc.accessLimit != "CREATOR"' in query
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
        if "@keys" in query:
            return []
        return _arango_rows(True, [
            {"virtualRecordId": "v1", "recordId": "r0"}, {"virtualRecordId": "v1", "recordId": "r1"},
            {"virtualRecordId": "v2", "recordId": "r2"}, {"virtualRecordId": "v3", "recordId": "r3"}])

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    _deciding(provider, denied=frozenset({"r0", "r2"}), placeholders=frozenset({"r3"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    provider.check_access.assert_awaited_once()


@pytest.mark.asyncio
async def test_members_of_a_connector_the_seam_marks_are_asked_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subclass may require every candidate of a connector to be checked: then no member is kept as read."""
    _no_walk(monkeypatch)
    provider, _ = _neo4j(WIDE_SEED, [{"leaves": [[True, None, "v1", "r1"], [True, None, "v2", "r2"]], "count": 2, "last": "e2"}])
    provider._app_members_need_no_check = AsyncMock(return_value=False)
    _deciding(provider, denied=frozenset({"r2"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]


@pytest.mark.asyncio
async def test_arango_asks_no_member_and_raises_when_a_bounded_read_is_cut() -> None:
    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        assert bind_vars["wideLimit"] == 3 and "LIMIT @wideLimit" in query
        return _arango_rows(True, [
            {"virtualRecordId": "vm", "recordId": "rm", "member": True},
            {"virtualRecordId": "v1", "recordId": "r1", "member": False},
            {"virtualRecordId": "v2", "recordId": "r2", "member": False}])

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    _deciding(provider, denied=frozenset({"r1", "r2", "rm"}))

    with pytest.raises(ReadBudgetExceeded):     # three rows for a limit of two: cut, and only the member is admitted
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, with_dates=True, limit=2)
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]


@pytest.mark.asyncio
async def test_arango_asks_members_too_of_a_connector_the_seam_marks() -> None:
    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        return _arango_rows(True, [
            {"virtualRecordId": "v1", "recordId": "r1", "member": True}, {"virtualRecordId": "v2", "recordId": "r2", "member": True}])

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
        return _arango_rows(False, [{"virtualRecordId": "v1", "recordId": "r1"}])

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    provider._records_index_hint = AsyncMock(return_value=hint)
    provider._forget_records_index = MagicMock()

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn", raise_on_error=True, virtual_record_ids=["v1"]) == {"v1": "r1"}
    provider._records_index_hint.assert_awaited_once_with(["virtualRecordId", "orgId"])
    assert hint in sent[0] and "FILTER record.virtualRecordId == v\n" in sent[0]
    assert len(sent) == (2 if refused else 1) and (not refused or hint not in sent[1])
    assert provider._forget_records_index.call_count == (1 if refused else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["neo4j", "arango"])
async def test_a_pinned_read_of_members_asks_check_access_nothing_and_survives_a_failed_grant_load(store: str) -> None:
    """A pinned read applies the member arm as the whole read does: a pin made only of members is admitted with no check_access call, so
    a failure loading the user's grants for the check (another connector's, say) does not fail it. A non-member is still asked."""
    if store == "neo4j":
        provider, _ = _neo4j(WIDE_SEED, WIDE_SEED)      # one seed read per call
        sent: list[dict] = [{"virtualId": "v1", "recordId": "r1", "member": True}, {"virtualId": "v2", "recordId": "r2", "member": True}]
        provider._execute_hinted = AsyncMock(side_effect=lambda *a, **k: sent)
    else:
        sent = [{"virtualRecordId": "v1", "recordId": "r1", "member": True}, {"virtualRecordId": "v2", "recordId": "r2", "member": True}]

        async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
            assert "member: appWide AND" in query
            return [{**r, "appWide": True, "userKey": "key-1"} for r in sent]
        provider = ArangoHTTPProvider(MagicMock(), MagicMock())
        provider.execute_query = execute_query
        provider._records_index_hint = AsyncMock(return_value="")
        _deciding(provider)
    provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=RuntimeError("grants of another connector could not be read"))

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, virtual_record_ids=["v1", "v2"])

    assert found == {"v1": "r1", "v2": "r2"}
    provider.check_access.assert_not_called()

    sent[1] = {**sent[1], "member": False}      # a non-member in the pin is asked, so the failed load now fails the read (fail closed)
    with pytest.raises(RuntimeError):
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True, virtual_record_ids=["v1", "v2"])


def _neo4j_reach(rows: list[list], reach: dict[tuple[str, ...], list[str]], *, fail_reach: bool = False,
                 moved: frozenset[str] = frozenset()) -> tuple[Neo4jProvider, list[str]]:
    """A Neo4j provider over one page of an app-level app and a hierarchy below the App. ``rows`` are ``[member, parents, only by grant,
    vrid, record id]``, read as the page returns them (a non-member's parents and flags in its second column). ``reach`` maps the parents of a
    level (element ids) to the nodes with children below them (the App is ``eA``). The statements it ran."""
    provider, _ = _neo4j()
    provider._walk_bounds = AsyncMock(return_value=WalkBounds(child_page=100))
    sent: list[str] = []

    def non_member(r: list) -> list | None:
        plain = r[5] if len(r) > 5 else True      # a sixth column: whether check_access may admit the record at all
        return None if r[0] else [f"e-{r[4]}", r[1], plain, not r[2] and not r[1]]      # grant-only: no parent, no record group

    async def execute_query(query: str, parameters: dict | None = None, **_: object) -> object:
        if "EXPLAIN " in query or "queryJmx" in query:
            return []  # a cold statement being planned, or the server's start time: neither is a read of the graph
        sent.append(query)
        if "AS appWide" in query:
            return WIDE_SEED
        if query.startswith("OPTIONAL MATCH (kh_app"):
            return [{"leaves": [[r[0], non_member(r), *r[3:5]] for r in rows], "count": len(rows), "last": "e"}]
        if query.startswith("UNWIND $ids AS kh_id MATCH (r) WHERE elementId(r) = kh_id MATCH (app:App"):
            # the confirmation, by check_access's own walk over the hierarchy as it is now: a record in ``moved`` no longer reaches the App
            assert "appOpensEverything" in query and parameters["grantedIds"] == []
            provider.confirmed += parameters["ids"]
            return [{"id": i} for i in parameters["ids"] if i.removeprefix("e-") not in moved]
        if fail_reach:
            raise ConnectionError("the store went away")
        if query.startswith("MATCH (r:App"):
            return [{"inner": [["eA", True, 1, "eA"]]}]
        assert query.startswith("UNWIND $ids AS pid") and "NODE_RELATION" in query and "RECORD_GROUP_LEVEL" in query
        return [{"inner": [[n, True, 1, n] for n in reach.get(tuple(parameters["ids"]), [])]}]

    provider.client.execute_query = execute_query
    provider.confirmed = []
    return provider, sent


@pytest.mark.asyncio
async def test_a_whole_read_admits_what_the_walk_from_the_app_reaches_as_one_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read whole, a non-member with a hierarchy parent the walk from the App reaches (the App itself, or a node below it) is admitted as
    read; every other non-member is asked of check_access, and the check still decides it."""
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 1)
    rows = [[True, [], False, "vm", "rm"], [False, ["eS"], False, "v1", "r1"], [False, ["eA"], False, "v2", "r2"], [False, ["eX"], False, "v3", "r3"],
            [False, [], False, "v4", "r4"]]
    provider, sent = _neo4j_reach(rows, {("eA",): ["eS"]})
    _deciding(provider, denied=frozenset({"r3"}))

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)

    assert found == {"vm": "rm", "v1": "r1", "v2": "r2", "v4": "r4"}
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r3", "r4"]
    assert "CASE WHEN kh_member THEN null ELSE [elementId(r)" in sent[1]      # a non-member's parents, read for it alone


@pytest.mark.asyncio
async def test_fewer_non_members_than_the_set_needs_are_asked_and_the_hierarchy_is_not_read() -> None:
    provider, sent = _neo4j_reach([[True, [], False, "vm", "rm"], [False, ["eA"], False, "v1", "r1"]], {})
    _deciding(provider)

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"vm": "rm", "v1": "r1"}
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1"] and len(sent) == 2      # no hierarchy walk


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["bounded", "seam"])
async def test_a_bounded_read_or_a_connector_the_seam_marks_admits_nothing_by_the_hierarchy(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 1)
    provider, sent = _neo4j_reach([[False, [], False, "v1", "r1"], [False, [], False, "v2", "r2"]], {("eA",): ["eS"]})
    _deciding(provider, denied=frozenset({"r2"}))
    if why == "seam":
        provider._app_members_need_no_check = AsyncMock(return_value=False)

    await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True,
                                                  **({"with_dates": True, "limit": 5} if why == "bounded" else {}))

    assert provider.check_access.await_args.kwargs["node_ids"] == ["r1", "r2"]
    assert len(sent) == 2 and "kh_member, null, r." in sent[1]      # the seed and the page: no parents read, no walk


@pytest.mark.asyncio
async def test_a_failed_read_of_the_hierarchy_raises_and_is_never_taken_for_an_empty_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 1)
    provider, _ = _neo4j_reach([[False, ["eA"], False, "v1", "r1"]], {}, fail_reach=True)

    with pytest.raises(ConnectionError):
        await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)
    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app") == {}      # the read's failure rule: nothing
    provider.check_access.assert_not_called()


@pytest.mark.asyncio
async def test_arango_admits_what_the_walk_from_the_app_reaches_as_one_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.arango import arango_http_provider

    monkeypatch.setattr(arango_http_provider, "_APP_REACH_MIN", 1)
    levels = {("apps/conn-app",): ["recordGroups/S"], ("recordGroups/S",): ["records/F"]}
    asked_levels: list[list[str]] = []
    confirmed: list[str] = []

    async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
        if "@frontier" in query:
            assert bind_vars["appKey"] == "conn-app" and "RECORD_GROUP_LEVEL" in query and "isDeleted != true" in query
            asked_levels.append(bind_vars["frontier"])
            return levels.get(tuple(bind_vars["frontier"]), [])
        if "LET kh_opens = true" in query:
            confirmed.extend(bind_vars["keys"])
            return [k for k in bind_vars["keys"] if k not in {"r2"}]      # r2 was moved away after the set was read
        if "@keys" in query:
            return [{"key": r["recordId"], "parents": r["parents"], "plain": r.get("plain", True), "onlyByGrant": False}
                    for r in wide_rows if r["recordId"] in bind_vars["keys"]]
        return _arango_rows(True, wide_rows)

    wide_rows = [
            {"virtualRecordId": "vm", "recordId": "rm", "member": True, "parents": []},
            {"virtualRecordId": "v1", "recordId": "r1", "member": False, "parents": ["records/F"]},
            {"virtualRecordId": "v2", "recordId": "r2", "member": False, "parents": ["apps/conn-app"]},
            {"virtualRecordId": "v3", "recordId": "r3", "member": False, "parents": ["recordGroups/X"]},
            {"virtualRecordId": "v4", "recordId": "r4", "member": False, "parents": []},
            # a placeholder under a reached group the user is granted: no set admits it, check_access decides (and drops) it
            {"virtualRecordId": "v5", "recordId": "r5", "member": False, "parents": ["recordGroups/S"], "plain": False}]

    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = execute_query
    _deciding(provider, denied=frozenset({"r3"}), placeholders=frozenset({"r5"}))

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)

    assert found == {"vm": "rm", "v1": "r1", "v2": "r2", "v4": "r4"}
    # r1 and r2 are confirmed by the walk over the hierarchy as it is now; r2, moved away meanwhile, is refused and asked of check_access
    assert confirmed == ["r1", "r2"]
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r2", "r3", "r4", "r5"]
    assert asked_levels == [["apps/conn-app"], ["recordGroups/S"], ["records/F"]]      # a level at a time, each node once


@pytest.mark.asyncio
async def test_postgres_admits_nothing_as_a_set_of_a_connector_the_seam_marks() -> None:
    """The PostgreSQL read admits a member of an app-level app, and a record the walk from its app reaches, as a set; a connector whose
    records must each be checked (``_app_members_need_no_check``) has every candidate asked of the access check instead."""
    from app.core.org_context import OrgContext, bind
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    async def read(trusted: bool) -> tuple[dict, AsyncMock]:
        provider = PostgresGraphProvider(logging.getLogger("test.app-level"), MagicMock())
        provider.get_user_by_user_id = AsyncMock(return_value={"id": "key-1"})
        provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"gated_app_ids": ["app-1"], "by_connector": {}})
        provider._q = AsyncMock(return_value=[{"id": "app-1", "doc": {"type": "DRIVE", "permissionModel": "APP_LEVEL"}}])
        kept = [{"id": "rm", "vrid": "vm", "app": "app-1", "plain": True}, {"id": "rb", "vrid": "vb", "app": "app-1", "plain": True},
                {"id": "ro", "vrid": "vo", "app": "app-1", "plain": True}]
        provider._db = MagicMock()
        provider._db.run = AsyncMock(return_value=(kept, {"app-1": {"rb"}}, {("rm", "app-1")}))      # rm a member, rb below the app
        provider._kh_v3_accessible_rows = AsyncMock(side_effect=lambda _u, _o, ids, *a, **k: [{"id": i} for i in ids if i != "rb"])
        provider._app_members_need_no_check = AsyncMock(return_value=trusted)
        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            return await provider.get_accessible_virtual_record_ids("user-1", "org-1", raise_on_error=True), provider._kh_v3_accessible_rows

    found, rows = await read(trusted=True)
    assert found == {"vm": "rm", "vb": "rb", "vo": "ro"} and rows.await_args.args[2] == ["ro"]
    found, rows = await read(trusted=False)
    assert found == {"vm": "rm", "vo": "ro"} and rows.await_args.args[2] == ["rm", "rb", "ro"]


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["neo4j", "arango"])
async def test_a_non_member_only_a_grant_could_admit_is_asked_only_when_the_user_holds_it(store: str) -> None:
    """Read whole, a non-member with no hierarchy parent and no record group (or not a record the check admits) is admitted by no arm of
    check_access but its own grant: it is left out unasked unless the user holds a grant on it, and then the check still decides it. Where
    the check reads grants from the nodes (``probe``), every such record is asked."""
    for access, asked in (({"by_connector": {"conn-app": ["r2"]}}, ["r2", "r3"]), ({"by_connector": {}, "probe": {"connector_id": "c"}}, ["r1", "r2", "r3"])):
        if store == "neo4j":
            provider, _ = _neo4j_reach([[True, [], False, "vm", "rm"], [False, [], True, "v1", "r1"], [False, [], True, "v2", "r2"],
                                        [False, ["eX"], False, "v3", "r3"]], {})
        else:
            async def execute_query(query: str, bind_vars: dict | None = None, **_: object) -> list:
                rows = [
                    {"virtualRecordId": "vm", "recordId": "rm", "member": True, "parents": [], "onlyByGrant": False},
                    {"virtualRecordId": "v1", "recordId": "r1", "member": False, "parents": [], "onlyByGrant": True},
                    {"virtualRecordId": "v2", "recordId": "r2", "member": False, "parents": [], "onlyByGrant": True},
                    {"virtualRecordId": "v3", "recordId": "r3", "member": False, "parents": ["recordGroups/X"], "onlyByGrant": False}]
                if "@keys" in query:
                    assert "rm" not in bind_vars["keys"]      # members are never read again
                    return [{"key": r["recordId"], "parents": r["parents"], "onlyByGrant": r["onlyByGrant"]} for r in rows
                            if r["recordId"] in bind_vars["keys"]]
                return _arango_rows(True, rows)
            provider = ArangoHTTPProvider(MagicMock(), MagicMock())
            provider.execute_query = execute_query
        _deciding(provider, denied=frozenset({"r3"}))
        provider.get_knowledge_hub_access_v3 = AsyncMock(return_value=access)

        found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)

        assert found == {"vm": "rm", **({"v1": "r1"} if "probe" in access else {}), "v2": "r2"}
        assert provider.check_access.await_args.kwargs["node_ids"] == asked
        provider.get_knowledge_hub_access_v3.assert_awaited_once()      # read once, for the grants and the check alike


@pytest.mark.asyncio
async def test_a_placeholder_the_walk_from_the_app_reaches_is_never_admitted_by_the_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The set admits only a record check_access may admit at all: a placeholder (or one deleted at the source) under a reached parent is
    left out like any record only a grant could open, and admitted by nothing but the check."""
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 1)
    # the placeholder comes after the set is read, so the set itself is what must leave it out
    provider, _ = _neo4j_reach([[False, ["eA"], False, "v1", "r1"], [False, ["eA"], False, "vp", "rp", False]], {})
    _deciding(provider)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"by_connector": {}})

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    provider.check_access.assert_not_called()


@pytest.mark.asyncio
async def test_a_record_moved_after_the_set_was_read_is_asked_not_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The set was read from the parents on the page and the walk from the App, in other statements: a record moved in between is admitted
    only if check_access's own walk over the hierarchy as it is now still reaches the App; otherwise check_access decides it."""
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 1)
    rows = [[False, ["eA"], False, "v1", "r1"], [False, ["eA"], False, "v2", "r2"]]
    provider, _ = _neo4j_reach(rows, {}, moved=frozenset({"r2"}))
    _deciding(provider, denied=frozenset({"r2"}))

    assert await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True) == {"v1": "r1"}
    assert sorted(provider.confirmed) == ["e-r1", "e-r2"]      # each confirmed once
    assert provider.check_access.await_args.kwargs["node_ids"] == ["r2"]


@pytest.mark.asyncio
async def test_records_the_set_cannot_admit_never_make_each_reached_record_its_own_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full chunk that the set only partly admits hands its rest to check_access at once, so later reached records batch again: a chunk
    left one short after confirmation would otherwise confirm each new reached record alone."""
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 3)
    monkeypatch.setattr(neo4j_provider, "_APP_CHECK_CHUNK", 3)
    rows = [[False, ["eX"], False, "vx1", "x1"], [False, ["eX"], False, "vx2", "x2"],
            *([False, ["eA"], False, f"v{i}", f"r{i}"] for i in range(1, 5))]
    provider, sent = _neo4j_reach(rows, {})
    _deciding(provider, denied=frozenset({"x2"}))

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)

    assert found == {"vx1": "x1", "v1": "r1", "v2": "r2", "v3": "r3", "v4": "r4"}
    assert sum(q.startswith("UNWIND $ids AS kh_id") for q in sent) == 2      # one per chunk of three read, not one per reached record
    assert sorted(provider.confirmed) == ["e-r1", "e-r2", "e-r3", "e-r4"]
    assert [c.kwargs["node_ids"] for c in provider.check_access.await_args_list] == [["x1", "x2"]]


@pytest.mark.asyncio
async def test_a_full_chunk_the_grant_filter_shrinks_still_reads_the_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chunk that was full when asked reads the walk from the App even if leaving out records only an unheld grant could admit takes
    it below the set's minimum: otherwise one such record per chunk would keep every reached record on check_access for the whole read."""
    monkeypatch.setattr(neo4j_provider, "_APP_REACH_MIN", 3)
    monkeypatch.setattr(neo4j_provider, "_APP_CHECK_CHUNK", 3)
    rows = [[False, [], True, "vg1", "g1"], [False, ["eA"], False, "v1", "r1"], [False, ["eA"], False, "v2", "r2"],
            [False, [], True, "vg2", "g2"], [False, ["eA"], False, "v3", "r3"], [False, ["eA"], False, "v4", "r4"]]
    provider, sent = _neo4j_reach(rows, {})
    _deciding(provider)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"by_connector": {}})

    found = await provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-app", raise_on_error=True)

    assert found == {"v1": "r1", "v2": "r2", "v3": "r3", "v4": "r4"}      # g1, g2: only a grant the user does not hold could open them
    assert sum(q.startswith("MATCH (r:App") for q in sent) == 1      # the walk is read once
    assert sorted(provider.confirmed) == ["e-r1", "e-r2", "e-r3", "e-r4"]
    provider.check_access.assert_not_awaited()
