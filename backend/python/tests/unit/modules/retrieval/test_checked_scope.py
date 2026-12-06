"""Under people the content search's vector query runs over the reader-checked set (``Scope.checked``), not
the enumerated map: a record the enumeration admits but the reader cannot read (a RESTRICTED page seen by a member of
its space) never takes a top-k place from one they can read."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.allowed_scope import ScopeFlights, frozen_scope
from app.modules.retrieval.retrieval_service import (
    RetrievalService,
    _PublicationScope,
    _RecordCopies,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

pytestmark = pytest.mark.asyncio

ORG = "o1"
ENUMERATED = {"v-restricted": "r-restricted", "v-readable": "r-readable", "v-other": "r-other"}


def _service(readable: set[str] | None = None) -> RetrievalService:
    registry = MagicMock()
    registry.strategy_name = "single"
    vectors = MagicMock()
    vectors.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
    vectors.supports_scope_filter = False
    graph = MagicMock()
    granted = readable if readable is not None else {"v-readable", "v-other"}

    async def check_access(_key: str, _org: str, *, virtual_record_ids: Any = (), node_ids: Any = (), **_kw: Any) -> AccessCheck:  # noqa: ANN401
        vrids = list(virtual_record_ids)
        nodes = set(node_ids)
        return AccessCheck(
            node_ids=frozenset(n for n in nodes if n.replace("r-", "v-") in granted),
            node_ids_in_scope=frozenset(n for n in nodes if n.replace("r-", "v-") in granted),
            records_by_vrid={v: v.replace("v-", "r-") for v in vrids if v in granted},
        )

    graph.check_access = AsyncMock(side_effect=check_access)
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        service = RetrievalService(logging.getLogger("checked-scope-test"), MagicMock(), registry, vectors, graph, MagicMock())
    service.publications = MagicMock()
    service.publications.enabled = AsyncMock(return_value=False)
    return service


def _copies(enumerated: dict[str, Any]) -> _RecordCopies:
    """The enumeration under people: each vrid with every record that passed it (one id or a tuple)."""
    return _RecordCopies({v: (r,) if isinstance(r, str) else tuple(sorted(r)) for v, r in enumerated.items()})


def _scope_inputs(service: RetrievalService, enumerated: dict[str, Any] | None = None) -> None:
    """The enumeration, as the graph would answer it (an empty people list takes the record-level path)."""
    service._resolve_search_scope = AsyncMock(return_value=(None, _copies(ENUMERATED if enumerated is None else enumerated), {"_key": "k-reader"}))  # type: ignore[method-assign]
    service._notice_app_ids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    service._notice_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]


async def test_vector_query_receives_checked_not_the_map() -> None:
    service = _service()
    scope = frozen_scope(
        accessible=ENUMERATED, checked={"v-readable": "r-readable"}, record_level=True,
        user={"_key": "k-reader"}, trace_path=("record_id", False),
    )
    service.allowed_scope = AsyncMock(return_value=scope)  # type: ignore[method-assign]
    sent: list[Any] = []

    async def search(_queries: list[str], vector_filter: Any, *_a: Any, **_kw: Any) -> list:  # noqa: ANN401
        sent.append(vector_filter)
        return []

    service._execute_parallel_searches = search  # type: ignore[method-assign]
    await service.search_with_filters(["q"], "u1", ORG, filter_groups={"people": []})
    assert len(sent) == 1
    assert sent[0]["must"]["virtualRecordId"] == ["v-readable"]


@pytest.mark.parametrize(("groups", "status"), [
    ({"people": []}, Status.ACCESSIBLE_RECORDS_NOT_FOUND),
])
async def test_nothing_readable_answers_as_an_empty_map(groups: dict, status: Status) -> None:
    """A map of only unreadable records answers as an empty map does: same status, code and message."""
    unreadable = _service(readable=set())
    _scope_inputs(unreadable)
    empty = _service()
    _scope_inputs(empty, {})
    got = await unreadable.allowed_scope("u1", ORG, groups)
    want = await empty.allowed_scope("u1", ORG, groups)
    assert got.early is not None and dict(got.early) == dict(want.early)
    assert got.early["status"] == status.value


async def test_entity_narrowing_to_nothing_after_people_says_the_entity_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The people filter is the record-filter engine's (here replaced by its answer: one readable match); the entity
    filter then narrows that to nothing and the answer says so."""
    from app.modules.retrieval import retrieval_service as rs

    class OneMatch:
        def __init__(self, *_a: Any, **_k: Any) -> None:  # noqa: ANN401
            pass

        async def run(self) -> dict[str, str]:
            return {"v-readable": "r-readable"}

    monkeypatch.setattr(rs, "resolve_people_refs", AsyncMock(return_value=[{"userIds": ["p"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}]))
    monkeypatch.setattr(rs, "engine_input", AsyncMock(return_value=object()))
    monkeypatch.setattr(rs, "Engine", OneMatch)
    service = _service()
    _scope_inputs(service)
    service.graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)
    service._get_user_cached = AsyncMock(return_value={"_key": "k-reader"})  # type: ignore[method-assign]
    service._excluded_demo_apps = AsyncMock(return_value=frozenset())  # type: ignore[method-assign]
    service._entity_filter_virtual_ids = AsyncMock(return_value=(["v-other"], None))  # type: ignore[method-assign]
    scope = await service.allowed_scope(
        "u1", ORG, {"people": [{"roles": ["author"], "ids": ["p"]}], "entityFilters": {"kinds": ["person"]}},
    )
    assert scope.early is not None and scope.early["status"] == Status.EMPTY_RESPONSE.value
    from app.modules.retrieval.retrieval_service import ENTITY_FILTER_NO_MATCH_MESSAGE
    assert scope.early["message"] == ENTITY_FILTER_NO_MATCH_MESSAGE


async def test_checked_uses_the_searchs_scopes_and_connectors() -> None:
    service = _service()
    _scope_inputs(service)
    turn_scopes = [MagicMock()]
    selection = MagicMock()
    selection.connector_ids = {"app-1"}
    service._resolve_selection = AsyncMock(return_value=(selection, turn_scopes))  # type: ignore[method-assign]
    await service.allowed_scope("u1", ORG, {"people": [], "recordGroups": ["rg-1"]})
    (call,) = service.graph_provider.check_access.await_args_list
    assert list(call.kwargs["scopes"]) == turn_scopes
    assert call.kwargs["connector_ids"] == frozenset({"app-1"})


async def test_checked_batches_the_access_check() -> None:
    many = {f"v-{n:05d}": f"r-{n:05d}" for n in range(2_500)}
    service = _service(readable=set(many))
    _scope_inputs(service, many)
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    assert len(scope.checked) == 2_500
    sizes = [len(c.kwargs["node_ids"]) for c in service.graph_provider.check_access.await_args_list]
    assert sizes == [1_000, 1_000, 500]


async def test_checked_batches_count_records_not_vrids() -> None:
    many = {f"v-{n:04d}": (f"r-{n:04d}", f"r-{n:04d}-b") for n in range(800)}
    service = _service(readable={f"v-{n:04d}" for n in range(800)})
    _scope_inputs(service, many)
    await service.allowed_scope("u1", ORG, {"people": []})
    sizes = [len(c.kwargs["node_ids"]) for c in service.graph_provider.check_access.await_args_list]
    assert sizes == [1_000, 600]


async def test_delegated_checked_is_the_intersection() -> None:
    service = _service()
    _scope_inputs(service)
    service.publications.enabled = AsyncMock(return_value=True)
    service._publication_scope = AsyncMock(return_value=_PublicationScope({}, dict(ENUMERATED)))  # type: ignore[method-assign]
    service._resolve_published_scope = AsyncMock(return_value=(_copies(ENUMERATED), {"_key": "k-reader"}, {}))  # type: ignore[method-assign]
    service._get_user_cached = AsyncMock(return_value={"_key": "k-caller"})  # type: ignore[method-assign]
    reader_check = service.graph_provider.check_access.side_effect
    caller_reads = {"r-readable", "r-restricted"}

    async def check(key: str, org: str, **kw: Any) -> AccessCheck:  # noqa: ANN401
        if key == "k-caller":
            asked = set(kw.get("node_ids") or ())
            return AccessCheck(node_ids=frozenset(asked & caller_reads), node_ids_in_scope=frozenset(asked & caller_reads))
        return await reader_check(key, org, **kw)

    service.graph_provider.check_access = AsyncMock(side_effect=check)
    scope = await service.allowed_scope("u-agent", ORG, {"people": []}, caller_user_id="u-caller")
    # the reader admits readable+other, the caller's records readable(+restricted): only readable is in both
    assert dict(scope.checked) == {"v-readable": "r-readable"}
    caller_calls = [c for c in service.graph_provider.check_access.await_args_list if c.args[0] == "k-caller"]
    assert sorted(caller_calls[0].kwargs["node_ids"]) == ["r-other", "r-readable"]
    # record-exact: the caller is asked about the records, never by virtual record id
    assert not caller_calls[0].kwargs.get("virtual_record_ids")


def _copy_world(service: RetrievalService, unreadable: set[str]) -> None:
    """check_access by record: every record but ``unreadable`` is readable and in scope."""

    async def check(_key: str, _org: str, *, node_ids: Any = (), **_kw: Any) -> AccessCheck:  # noqa: ANN401
        readable_nodes = frozenset(n for n in node_ids if n not in unreadable)
        return AccessCheck(node_ids=readable_nodes, node_ids_in_scope=readable_nodes)

    service.graph_provider.check_access = AsyncMock(side_effect=check)
    service.graph_provider.get_record_ids_matching = AsyncMock(side_effect=AssertionError("no second filter pass"))


@pytest.mark.parametrize("unreadable_present", [True, False])
async def test_shared_vrid_is_decided_by_the_smallest_readable_copy(unreadable_present: bool) -> None:
    """r-1 (unreadable) and r-2, r-3 (readable) all passed the enumeration for v-shared, on the record-level path an empty
    people list keeps. The smallest readable copy decides whether r-1 exists or not: the answer is the world without r-1.
    (A people filter takes the record-filter engine, whose decider rule is pinned in ``test_record_filter_engine.py``.)"""
    service = _service()
    _copy_world(service, {"r-1"})
    copies = ("r-1", "r-2", "r-3") if unreadable_present else ("r-2", "r-3")
    _scope_inputs(service, {"v-shared": copies, "v-readable": "r-readable"})
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    want = {"v-shared": "r-2", "v-readable": "r-readable"}
    assert dict(scope.checked) == want
    # Scope.allowed names the decider too, never the enumerated record
    assert scope.allowed == want


async def test_shared_vrid_with_only_unreadable_copies_is_dropped() -> None:
    service = _service()
    _copy_world(service, {"r-1", "r-2"})
    _scope_inputs(service, {"v-shared": ("r-1", "r-2"), "v-readable": "r-readable"})
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    assert dict(scope.checked) == {"v-readable": "r-readable"}


async def test_delegated_decider_is_the_smallest_copy_both_may_read() -> None:
    """r-2 is the reader's smallest readable copy but the caller cannot read it; r-3 both may read: r-3 decides, as in
    the world where the copies only one of them may read are gone."""
    service = _service()
    _copy_world(service, {"r-1"})
    _scope_inputs(service, {"v-shared": ("r-1", "r-2", "r-3")})
    service.publications.enabled = AsyncMock(return_value=True)
    service._publication_scope = AsyncMock(return_value=_PublicationScope({}, {"v-shared": "r-1"}))  # type: ignore[method-assign]
    service._resolve_published_scope = AsyncMock(  # type: ignore[method-assign]
        return_value=(_copies({"v-shared": ("r-1", "r-2", "r-3")}), {"_key": "k-reader"}, {}),
    )
    service._get_user_cached = AsyncMock(return_value={"_key": "k-caller"})  # type: ignore[method-assign]
    reader_check = service.graph_provider.check_access.side_effect

    async def check(key: str, org: str, **kw: Any) -> AccessCheck:  # noqa: ANN401
        if key == "k-caller":
            asked = frozenset(kw.get("node_ids") or ()) - {"r-2"}
            return AccessCheck(node_ids=asked, node_ids_in_scope=asked)
        return await reader_check(key, org, **kw)

    service.graph_provider.check_access = AsyncMock(side_effect=check)
    scope = await service.allowed_scope("u-agent", ORG, {"people": []}, caller_user_id="u-caller")
    assert dict(scope.checked) == {"v-shared": "r-3"}
    caller_calls = [c for c in service.graph_provider.check_access.await_args_list if c.args[0] == "k-caller"]
    # the caller is asked only about the copies the reader may read
    assert sorted(caller_calls[0].kwargs["node_ids"]) == ["r-2", "r-3"]


async def test_record_level_without_copies_fails_closed() -> None:
    """A one-record map cannot say which copy decides: under people it is refused, never guessed from."""
    service = _service()
    _scope_inputs(service)
    service._resolve_search_scope = AsyncMock(return_value=(None, dict(ENUMERATED), {"_key": "k-reader"}))  # type: ignore[method-assign]
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    service.graph_provider.check_access.assert_not_awaited()


async def test_nothing_readable_answers_no_match_without_a_vector_query() -> None:
    service = _service(readable=set())
    _scope_inputs(service)
    service._execute_parallel_searches = AsyncMock(return_value=[])  # type: ignore[method-assign]
    response = await service.search_with_filters(["q"], "u1", ORG, filter_groups={"people": []})
    assert response["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
    service._execute_parallel_searches.assert_not_awaited()


@pytest.mark.parametrize("failure", [PermissionVerificationUnavailableError(), RuntimeError("graph down")])
async def test_reader_check_failure_fails_closed(failure: Exception) -> None:
    service = _service()
    _scope_inputs(service)
    service.graph_provider.check_access = AsyncMock(side_effect=failure)
    service._execute_parallel_searches = AsyncMock(return_value=[])  # type: ignore[method-assign]
    response = await service.search_with_filters(["q"], "u1", ORG, filter_groups={"people": []})
    assert response["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    service._execute_parallel_searches.assert_not_awaited()


async def test_reader_without_graph_key_fails_closed() -> None:
    service = _service()
    _scope_inputs(service)
    service._resolve_search_scope = AsyncMock(return_value=(None, _copies(ENUMERATED), {}))  # type: ignore[method-assign]
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    service.graph_provider.check_access.assert_not_awaited()


async def test_unfiltered_search_keeps_todays_behaviour() -> None:
    service = _service()
    _scope_inputs(service)
    scope = await service.allowed_scope("u1", ORG, {})
    assert scope.checked is None
    service.graph_provider.check_access.assert_not_awaited()


async def test_checked_computed_once_per_flight() -> None:
    service = _service()
    _scope_inputs(service)
    flights = ScopeFlights()
    args: dict[str, Any] = {"virtual_record_ids_from_tool": None, "time_range": None, "caller_user_id": None, "people_self_user_id": None}
    first = await service.scope_for("u1", ORG, {"people": []}, flights, **args)
    second = await service.scope_for("u1", ORG, {"people": []}, flights, **args)
    assert first is second and dict(first.checked) == {"v-readable": "r-readable", "v-other": "r-other"}
    assert service.graph_provider.check_access.await_count == 1


async def test_checked_cannot_be_changed_by_one_reader() -> None:
    scope = frozen_scope(accessible={"v1": "r1"}, checked={"v1": "r1"})
    with pytest.raises(TypeError):
        scope.checked["v2"] = "r2"  # type: ignore[index]


@pytest.mark.parametrize("decider_still_readable", [True, False])
async def test_backstop_cites_the_decider_and_never_another_copy(decider_still_readable: bool) -> None:
    """Under people the backstop confirms the record ``checked`` names, by record and in the turn's scopes,
    and cites it. Another readable copy (r-2, the smallest in scope) is never cited in its place: it is not the record
    the filters accepted. A decider no longer readable denies the hit."""
    service = _service()
    turn_scopes = [MagicMock()]

    async def check(_key: str, _org: str, *, node_ids: Any = (), **_kw: Any) -> AccessCheck:  # noqa: ANN401
        nodes = frozenset(node_ids) if decider_still_readable else frozenset()
        return AccessCheck(node_ids=nodes, node_ids_in_scope=nodes, records_by_vrid={"v-shared": "r-2"})

    service.graph_provider.check_access = AsyncMock(side_effect=check)
    permitted = await service._keep_permitted_hits(
        [{"metadata": {"virtualRecordId": "v-shared"}}], {"v-shared": "r-3"}, "k-reader", ORG,
        scope_connector_ids=("app-1",), scopes=turn_scopes, record_exact=True,
    )
    assert permitted == ({"v-shared": "r-3"} if decider_still_readable else {})
    (call,) = service.graph_provider.check_access.await_args_list
    assert list(call.kwargs["node_ids"]) == ["r-3"] and list(call.kwargs["scopes"]) == turn_scopes
    assert not call.kwargs.get("virtual_record_ids")


async def test_search_under_people_or_types_runs_the_backstop_record_exact() -> None:
    service = _service()
    scope = frozen_scope(
        accessible={"v-shared": "r-1"}, checked={"v-shared": "r-3"}, record_level=True,
        user={"_key": "k-reader"}, trace_path=("record_id", False),
    )
    service.allowed_scope = AsyncMock(return_value=scope)  # type: ignore[method-assign]
    service._execute_parallel_searches = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"metadata": {"virtualRecordId": "v-shared"}, "content": "x", "score": 1.0}],
    )
    service._keep_permitted_hits = AsyncMock(return_value={})  # type: ignore[method-assign]
    await service.search_with_filters(["q"], "u1", ORG, filter_groups={"people": []})
    call = service._keep_permitted_hits.await_args
    assert call.kwargs["record_exact"] is True
    # the backstop reads the decider, not the enumerated record
    assert call.args[1] == {"v-shared": "r-3"}


def _delegated_world(service: RetrievalService, reader: dict[str, tuple[str, ...]], caller: dict[str, tuple[str, ...]],
                     caller_reads: set[str]) -> None:
    """A delegated search with publications on, through the real ``_publication_scope`` and
    ``_resolve_published_scope``: ``reader`` and ``caller`` are what each enumeration passed (each under its own demo
    exclusion); the reader may read every record, the caller only ``caller_reads``."""
    _scope_inputs(service)
    service.publications.enabled = AsyncMock(return_value=True)
    service.publications.principal = AsyncMock(return_value=MagicMock())
    service.publications.published_map = AsyncMock(side_effect=AssertionError("people admit nothing published"))
    service._excluded_demo_apps = AsyncMock(return_value=frozenset())  # type: ignore[method-assign]
    users = {"u-agent": {"_key": "k-reader"}, "u-caller": {"_key": "k-caller"}}
    # The user node is looked up in the search's org only: another org's node of the same person is never the caller.
    service._get_user_cached = AsyncMock(side_effect=lambda uid, org: users[uid] if org == ORG else None)  # type: ignore[method-assign]

    async def enumerate_for(user_id: str, *_a: Any, copies: bool = False, **_kw: Any) -> dict[str, Any]:  # noqa: ANN401
        world = reader if user_id == "u-agent" else caller
        if copies:
            return _RecordCopies(world)
        return {v: ids[0] for v, ids in world.items() if ids}     # the one-record map: first seen wins

    service._get_accessible_virtual_ids_task = AsyncMock(side_effect=enumerate_for)  # type: ignore[method-assign]

    async def check(key: str, _org: str, *, node_ids: Any = (), **_kw: Any) -> AccessCheck:  # noqa: ANN401
        asked = frozenset(node_ids)
        ok = asked if key == "k-reader" else asked & frozenset(caller_reads)
        return AccessCheck(node_ids=ok, node_ids_in_scope=ok)

    service.graph_provider.check_access = AsyncMock(side_effect=check)


@pytest.mark.parametrize("r1_present", [True, False])
async def test_delegated_caller_bound_is_by_record_not_by_vrid(r1_present: bool) -> None:
    """The reviewer's world. The caller (Mei) has turned demo connector D off; r1 is a RESTRICTED page in her space
    that her enumeration passes but she cannot read; r2 is a copy of the same content in D, readable by both. Her
    enumeration never passes r2 (D is excluded), so nothing both enumerations passed is hers to read: no answer, as in
    the world without r1. A vrid gate on her one-record map would admit V through r1 and cite r2 from D."""
    service = _service()
    caller = {"V": ("r1",)} if r1_present else {}
    _delegated_world(service, reader={"V": ("r1", "r2")}, caller=caller, caller_reads={"r2"})
    scope = await service.allowed_scope("u-agent", ORG, {"people": []}, caller_user_id="u-caller")
    assert scope.early is not None and scope.checked is None
    assert scope.early["status"] in (Status.ACCESSIBLE_RECORDS_NOT_FOUND.value, Status.EMPTY_RESPONSE.value)
    caller_enum = [c for c in service._get_accessible_virtual_ids_task.await_args_list if c.args[0] == "u-caller"]
    assert caller_enum and all(c.kwargs.get("copies") is True for c in caller_enum)


async def test_delegated_decider_is_a_copy_both_enumerations_passed() -> None:
    """V has r1, r2, r3 for the reader. The caller's enumeration passed r2 and r3 (r1 is in a connector the caller
    turned off). The caller may read r1 and r3. r1 is the smallest the caller may read, but her enumeration did not
    pass it: r3 decides."""
    service = _service()
    _delegated_world(service, reader={"V": ("r1", "r2", "r3")}, caller={"V": ("r2", "r3")}, caller_reads={"r1", "r3"})
    scope = await service.allowed_scope("u-agent", ORG, {"people": []}, caller_user_id="u-caller")
    assert dict(scope.checked) == {"V": "r3"}
    caller_checks = [c for c in service.graph_provider.check_access.await_args_list if c.args[0] == "k-caller"]
    assert sorted(caller_checks[0].kwargs["node_ids"]) == ["r2", "r3"]


def test_shared_copies_fails_closed_on_a_one_record_caller_map() -> None:
    from app.modules.retrieval.retrieval_service import _shared_copies

    assert _shared_copies({"V": ("r1", "r2")}, None) == {"V": ("r1", "r2")}
    assert _shared_copies({"V": ("r1", "r2")}, {}) == {}
    assert _shared_copies({"V": ("r1", "r2")}, _RecordCopies({"V": ("r2", "r9")})) == {"V": ("r2",)}
    with pytest.raises(PermissionVerificationUnavailableError):
        _shared_copies({"V": ("r1", "r2")}, {"V": "r1"})


async def test_scope_accessible_holds_the_decider_under_people_or_types() -> None:
    """``Scope.accessible`` never names an enumerated copy nobody checked: under people it is the deciders."""
    service = _service()
    _scope_inputs(service, {"v-shared": ("r-1", "r-2"), "v-gone": ("r-x",), "v-readable": "r-readable"})
    _copy_world(service, {"r-1", "r-x"})
    scope = await service.allowed_scope("u1", ORG, {"people": []})
    assert dict(scope.accessible) == {"v-shared": "r-2", "v-readable": "r-readable"}
    assert dict(scope.accessible) == dict(scope.checked)


@pytest.mark.parametrize("record_exact", [True, False])
async def test_caller_backstop_is_record_exact_under_people_or_types(record_exact: bool) -> None:
    """Delegated, the caller backstop keeps a hit only when the cited record is the caller's. Under people
    another copy of the vrid the caller may read (r-9) does not keep it; elsewhere it still does."""
    service = _service()
    service._get_user_cached = AsyncMock(return_value={"_key": "k-caller"})  # type: ignore[method-assign]
    service.graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"V": "r-9"}))
    kept = await service._within_caller_access({"V": "r-3"}, "u-caller", ORG, record_exact=record_exact)
    assert kept == ({} if record_exact else {"V": "r-3"})
    if record_exact:
        assert not service.graph_provider.check_access.await_args.kwargs["virtual_record_ids"]


async def test_search_under_people_or_types_runs_the_caller_backstop_record_exact() -> None:
    service = _service()
    scope = frozen_scope(
        accessible={"V": "r-3"}, checked={"V": "r-3"}, record_level=True,
        user={"_key": "k-reader"}, trace_path=("record_id", False), publication_scope=_PublicationScope({}, {"V": "r-3"}),
    )
    service.allowed_scope = AsyncMock(return_value=scope)  # type: ignore[method-assign]
    service._execute_parallel_searches = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"metadata": {"virtualRecordId": "V"}, "content": "x", "score": 1.0}],
    )
    service._keep_permitted_hits = AsyncMock(return_value={"V": "r-3"})  # type: ignore[method-assign]
    service._within_caller_access = AsyncMock(return_value={})  # type: ignore[method-assign]
    await service.search_with_filters(["q"], "u-agent", ORG, filter_groups={"people": []}, caller_user_id="u-caller")
    assert service._within_caller_access.await_args.kwargs["record_exact"] is True


async def test_on_a_callers_behalf_a_people_hit_the_caller_lost_since_the_decision_is_not_cited() -> None:
    """Publications off, the engine decided V's copy r-3 with the caller's own check, then the caller lost r-3
    before the hit came back. The hit-time caller check still runs, record exact, and the hit is not cited."""
    service = _service()
    scope = frozen_scope(
        accessible={"V": "r-3"}, checked={"V": "r-3"}, record_level=True,
        user={"_key": "k-reader"}, trace_path=("record_id", False), publication_scope=None, caller_checked=True,
    )
    service.allowed_scope = AsyncMock(return_value=scope)  # type: ignore[method-assign]
    service._execute_parallel_searches = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"metadata": {"virtualRecordId": "V", "recordId": "r-3"}, "content": "x", "score": 1.0}],
    )
    service._keep_permitted_hits = AsyncMock(return_value={"V": "r-3"})  # type: ignore[method-assign]
    service._within_caller_access = AsyncMock(return_value={})  # type: ignore[method-assign]
    out = await service.search_with_filters(
        ["q"], "u-agent", ORG, filter_groups={"people": [{"emails": ["p@x.io"]}]}, caller_user_id="u-caller",
    )
    service._within_caller_access.assert_awaited_once()
    assert service._within_caller_access.await_args.kwargs["record_exact"] is True
    assert "r-3" not in repr(out.get("searchResults")) and not out.get("searchResults")
