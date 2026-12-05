"""`KnowledgeHubService.get_nodes` on the v2 read path.

The v2 queries decide permission, placement and breadcrumbs themselves, so the
service's job is the three things these tests pin: pick the right query for
the request, turn a cursor into the next page (and refuse one that is not the
caller's), and build the response — including the 404 that must not say what it
is hiding.

The provider is a mock here on purpose: the queries themselves are proven
against real Neo4j and Arango in `tests/integration/graph_permissions`, and
repeating that here would test the fixture, not the wiring.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.localKB.handlers.kh_search import SearchPage
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    _MAX_FILTER_SOURCES,
    MAX_PAGE_WALK,
    KnowledgeHubService,
)
from app.exceptions.graph_db_exceptions import (
    KnowledgeHubListingBusy,
    KnowledgeHubListingNotReady,
    KnowledgeHubListingTooLarge,
    PermissionVerificationUnavailableError,
    listing_busy,
)
from app.utils.kh_cursor import (
    Boundary,
    KnowledgeHubCursor,
    derive_cursor_secret,
    encode,
)
from app.utils.user_messages import DATABASE_UNREACHABLE


@pytest.fixture
def logger() -> logging.Logger:
    log = logging.getLogger("test_kh_service_v2")
    log.setLevel(logging.CRITICAL)
    return log


@pytest.fixture
def config_service() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    return config


@pytest.fixture
def provider() -> AsyncMock:
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1"}
    graph.get_knowledge_hub_access_context_v2.return_value = {
        "grantee_ids": ["uk1", "group-g"],
        "gated_app_ids": ["app1", "kb-1"],
    }
    graph.get_knowledge_hub_access_v3.return_value = {
        "grantee_ids": ["uk1", "group-g"],
        "gated_app_ids": ["app1", "kb-1"],
        "by_connector": {"app1": [], "kb-1": []},
    }
    graph.get_hidden_app_ids.return_value = []
    return graph


@pytest.fixture
def service(logger, provider, config_service) -> KnowledgeHubService:
    return KnowledgeHubService(
        logger=logger, graph_provider=provider, config_service=config_service
    )


def row(row_id: str, name: str, *, node_type: str = "record", parent: str | None = None,
        parent_type: str | None = None) -> dict:
    return {
        "id": row_id, "name": name, "nodeType": node_type,
        "sortKey": name.lower(), "nullRank": 0,
        "parentId": parent, "parentType": parent_type, "parentName": "Parent",
        "origin": "COLLECTION", "createdAt": 1, "updatedAt": 2, "hasChildren": False,
    }


def envelope(rows: list[dict], *, total: int | None = None, has_more: bool = False,
             ids: list[dict] | None = None, scope: dict | None = None) -> dict:
    return {
        "partitions": [{
            "partitionId": "p1", "partitionKind": "BROWSE", "appId": None,
            "rows": rows, "hasMore": has_more, "exhausted": not has_more,
            "total": len(rows) if total is None else total,
            "ids": ids or [], "countsByType": None,
        }],
        "scope": scope,
    }


def page_of(rows: list[dict], *, total: int | None = None, has_more: bool = False,
            scope: dict | None = None, counts: dict | None = None) -> dict:
    return {
        "rows": rows,
        "hasMore": has_more,
        "total": len(rows) if total is None else total,
        "counts": counts,
        "scope": scope,
    }


def admitted_scope(node_id: str = "p1", node_type: str = "recordGroup") -> dict:
    return {
        "admitted": True,
        "nodeId": node_id,
        "currentNode": {"id": node_id, "name": "Current", "nodeType": node_type},
        "parentNode": {"id": "app1", "name": "App One", "nodeType": "app"},
        "breadcrumbs": [
            {"id": "app1", "name": "App One", "nodeType": "app"},
            {"id": node_id, "name": "Current", "nodeType": node_type},
        ],
    }


# --------------------------------------------------------------- routing

@pytest.mark.asyncio
async def test_a_root_listing_uses_the_root_query(service, provider) -> None:
    """The request mode picks the v2 query, with no runtime switch."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")]
    )
    result = await service.get_nodes(user_id="u1", org_id="o1")

    assert result.success is True
    assert [item.id for item in result.items] == ["app1"]
    # The gate is the access context's.
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["user_app_ids"] == [
        "app1", "kb-1",
    ]


@pytest.mark.asyncio
async def test_a_root_listing_leaves_out_a_hidden_collection(service, provider) -> None:
    """A project's own file collection is not listed at the top level."""
    provider.get_hidden_app_ids.return_value = ["kb-1"]
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")]
    )
    await service.get_nodes(user_id="u1", org_id="o1")

    provider.get_hidden_app_ids.assert_awaited_once_with(["app1", "kb-1"])
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["user_app_ids"] == ["app1"]


@pytest.mark.asyncio
async def test_a_global_search_leaves_out_a_hidden_collection(service, provider) -> None:
    provider.get_hidden_app_ids.return_value = ["kb-1"]
    page = SearchPage(rows=[], total=0, counts_by_type={}, start_index=0, end_index=0,
                      next_cursor=None, prev_cursor=None)
    with patch(
        "app.connectors.sources.localKB.handlers.knowledge_hub_service.search_page",
        AsyncMock(return_value=page),
    ) as searched:
        await service.get_nodes(user_id="u1", org_id="o1", q="report")

    access = searched.call_args.kwargs["access"]
    assert access["gated_app_ids"] == ["app1"]
    assert "kb-1" not in access.get("by_connector", {})


@pytest.mark.asyncio
async def test_a_hidden_collection_is_still_browsed_by_id(service, provider) -> None:
    """Its project opens it by id, so a browse inside it is not filtered."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], scope=admitted_scope("kb-1", "app")
    )
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="kb-1", parent_type="app")

    assert [item.id for item in result.items] == ["r1"]
    provider.get_hidden_app_ids.assert_not_called()


@pytest.mark.asyncio
async def test_browsing_a_node_uses_the_children_query_unflattened(service, provider) -> None:
    """Browse routes to the children query, and asks it not to flatten."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], scope=admitted_scope()
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup"
    )

    assert result.success is True
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["start_id"] == "p1" and kwargs["flatten"] is False
    assert kwargs["include_scope"] is True
    assert kwargs["grantee_ids"] == ["uk1", "group-g"]


@pytest.mark.asyncio
async def test_a_filtered_scoped_request_flattens(service, provider) -> None:
    """A filter means "search below here", which is the same query with depth."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope=admitted_scope()
    )
    await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup", q="report"
    )
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["flatten"] is True
    assert kwargs["filters"]["search_query"] == "report"


@pytest.mark.asyncio
async def test_depth_bounds_a_flattened_request(service, provider) -> None:
    """The agent navigator asks for a bounded flatten: the provider walks at most `depth` levels."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], scope=admitted_scope()
    )
    await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup",
        flattened=True, depth=2,
    )
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["max_depth"] == 2


@pytest.mark.asyncio
async def test_depth_bounds_a_flatten_from_the_root_one_hop_below_it(service, provider) -> None:
    """From the root an App is one hop away, so each connector is walked `depth - 1` levels."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of([row("r1", "Record")])
    await service.get_nodes(user_id="u1", org_id="o1", flattened=True, depth=3)
    calls = provider.get_knowledge_hub_connector_page_v3.call_args_list
    assert calls and {c.kwargs["max_depth"] for c in calls} == {2}


@pytest.mark.parametrize("filters", [{"author_ids": ["u-priya"]}, {"q": "report"}])
@pytest.mark.asyncio
async def test_a_search_from_the_root_at_depth_one_reads_no_connector(service, provider, filters) -> None:
    """Depth 1 from the root reaches the Apps alone, and a search lists what lies below them: nothing is in reach, so
    no connector is read with a walk of zero hops (which a graph store refuses as a malformed query)."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of([row("r1", "Record")])
    result = await service.get_nodes(user_id="u1", org_id="o1", flattened=True, depth=1, **filters)

    assert result.success is True, result.error
    assert result.items == [] and result.pagination.totalItems == 0
    provider.get_knowledge_hub_connector_page_v3.assert_not_called()


@pytest.mark.asyncio
async def test_the_user_override_point_still_decides_the_user(
    logger, provider, config_service
) -> None:
    """`edition_config.knowledge_hub_service_factory` swaps the whole
    service (`connectors_main.py:887`), and a replacement service may override
    `_resolve_user` for an org-scoped lookup. If the base stopped calling it,
    that service would silently resolve users the default way.

    The assertion reads the call rather than its keyword names, so it pins that
    the override was consulted without pinning an argument spelling.
    """
    class _OverridingService(KnowledgeHubService):
        async def _resolve_user(self, user_id: str, org_id: str) -> dict[str, str]:
            return {"_key": "override-user-key"}

    service = _OverridingService(
        logger=logger, graph_provider=provider, config_service=config_service
    )
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1")

    call = provider.get_knowledge_hub_access_context_v2.call_args
    assert "override-user-key" in list(call.args) + list(call.kwargs.values()), call


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    reason="_get_user_app_ids is defined as an override point but has no "
           "caller in the service package; v2 gates on the access context instead",
)
async def test_the_app_gate_override_point_is_still_consulted(
    logger, provider, config_service
) -> None:
    """A subclass overriding only `_get_user_app_ids`
    should still change which apps the request may reach.

    It does not. The method survives the v2 rewrite, so the override compiles and
    looks effective, but nothing calls it — the gate comes from
    `get_knowledge_hub_access_context_v2`. A subclass relying on it would
    widen or narrow nothing, with no error to notice.
    """
    consulted: list[tuple[str, str]] = []

    class _OverridingService(KnowledgeHubService):
        async def _get_user_app_ids(self, user_key: str, org_id: str) -> list[str]:
            consulted.append((user_key, org_id))
            return ["override-app"]

    service = _OverridingService(
        logger=logger, graph_provider=provider, config_service=config_service
    )
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1")

    assert consulted, "the override point was never consulted"


@pytest.mark.asyncio
async def test_a_global_search_is_partitioned(service, provider) -> None:
    """The one mode that fans out across partitions and merges."""
    page = SearchPage(rows=[row("r1", "Report")], total=1, counts_by_type={"record": 1},
                      start_index=1, end_index=1, next_cursor=None, prev_cursor=None)
    with patch(
        "app.connectors.sources.localKB.handlers.knowledge_hub_service.search_page",
        AsyncMock(return_value=page),
    ) as searched:
        result = await service.get_nodes(user_id="u1", org_id="o1", q="report")

    assert [item.id for item in result.items] == ["r1"]
    assert searched.call_args.kwargs["filters"]["search_query"] == "report"
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()


@pytest.mark.asyncio
async def test_a_global_search_reads_filter_options_only_when_asked(service, provider) -> None:
    """The options are a query of their own; a search that did not ask for
    them must not run it."""
    page = SearchPage(rows=[row("r1", "Report")], total=1, counts_by_type={"record": 1},
                      start_index=1, end_index=1, next_cursor=None, prev_cursor=None)
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")]
    )
    with patch(
        "app.connectors.sources.localKB.handlers.knowledge_hub_service.search_page",
        AsyncMock(return_value=page),
    ):
        plain = await service.get_nodes(user_id="u1", org_id="o1", q="report")
        provider.get_knowledge_hub_root_nodes_v2.assert_not_called()
        asked = await service.get_nodes(
            user_id="u1", org_id="o1", q="report", include=["availableFilters"]
        )

    assert plain.filters.available is None
    assert [option.id for option in asked.filters.available.connectors] == ["app1"]
    # The root listing ran for the options, never as the source of the page.
    assert provider.get_knowledge_hub_root_nodes_v2.await_count == 1
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["limit"] == _MAX_FILTER_SOURCES


@pytest.mark.asyncio
async def test_sorting_by_size_reaches_the_root_listing(service, provider) -> None:
    """A root listing sorted by size must not fall back to name without telling
    anyone."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1", sort_by="size", sort_order="asc")
    kwargs = provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs
    assert (kwargs["sort_field"], kwargs["sort_dir"]) == ("sizeInBytes", "ASC")


@pytest.mark.asyncio
async def test_the_access_context_is_resolved_once_per_request(service, provider) -> None:
    """The listing, the filter options and a global search gate on one answer.

    Asking separately would let them disagree — filters offering a source the
    listing refuses to open.
    """
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1", include=["availableFilters"])
    assert provider.get_knowledge_hub_access_context_v2.await_count == 1


@pytest.mark.asyncio
async def test_available_filters_come_from_the_gate(service, provider) -> None:
    """An App the user cannot open cannot appear among the filters."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")]
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", include=["availableFilters"]
    )
    assert result.filters.available is not None
    # Both listing and filters ask for exactly the gated set.
    for call in provider.get_knowledge_hub_root_nodes_v2.call_args_list:
        assert call.kwargs["user_app_ids"] == ["app1", "kb-1"]
    provider.get_knowledge_hub_filter_options.assert_not_called()


# --------------------------------------------------------------- scope

@pytest.mark.asyncio
async def test_current_and_parent_nodes_come_from_the_listing_query(
    service, provider
) -> None:
    """The listing query returns them, so browsing costs no extra round trips."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope=admitted_scope()
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup"
    )

    assert result.currentNode.id == "p1"
    assert result.parentNode.id == "app1"
    provider.get_knowledge_hub_parent_node.assert_not_called()


@pytest.mark.asyncio
async def test_breadcrumbs_come_from_the_same_query(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope=admitted_scope()
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup",
        include=["breadcrumbs"],
    )
    assert [crumb.id for crumb in result.breadcrumbs] == ["app1", "p1"]
    provider.get_knowledge_hub_breadcrumbs.assert_not_called()


@pytest.mark.asyncio
async def test_an_inadmissible_node_is_a_404_that_names_nothing(service, provider) -> None:
    """The body must not confirm the node exists, or what it is."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope={"admitted": False, "nodeId": "secret-1"}
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="secret-1", parent_type="recordGroup"
    )

    assert result.success is False
    assert result.error == "Node not found"
    assert "secret-1" not in result.error
    assert result.currentNode is None and result.items == []


@pytest.mark.asyncio
async def test_a_listing_too_large_to_walk_is_a_422_that_says_to_open_a_folder(service, provider) -> None:
    """Not a 500: the reader gets the sentence the refusal was written with."""
    provider.get_knowledge_hub_connector_page_v3.side_effect = KnowledgeHubListingTooLarge()
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True)

    assert (result.success, result.errorCode) == (False, 422)
    assert result.error == "This view has too many records to list at once. Open a folder, or narrow by search."
    assert result.items == []


@pytest.mark.asyncio
async def test_a_busy_listing_is_a_503(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.side_effect = KnowledgeHubListingBusy()
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True)

    assert (result.success, result.errorCode) == (False, 503)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [("app1", "app"), ("f1", "folder"), (None, None)], ids=["browse", "folder", "all_records"])
async def test_a_source_still_being_prepared_is_an_empty_page_that_says_so_not_a_503(service, provider, parent) -> None:
    """The source holds nodes its copy has not reached yet: a successful, empty page marked ``preparing``, with nothing to page on to."""
    provider.get_knowledge_hub_connector_page_v3.side_effect = KnowledgeHubListingNotReady()
    parent_id, parent_type = parent
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id=parent_id, parent_type=parent_type, flattened=parent_id is None, include=["counts"])

    assert (result.success, result.errorCode, result.preparing, result.items) == (True, None, True, [])
    assert (result.pagination.totalItems, result.pagination.hasNext, result.pagination.hasPrev) == (0, False, False)
    assert result.pagination.nextCursor is None and result.pagination.prevCursor is None
    assert (result.counts.total, result.counts.items) == (0, [])
    assert "preparing" in result.model_dump(exclude_none=True)


@pytest.mark.asyncio
async def test_a_listing_with_rows_is_not_marked_preparing(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of([], scope=admitted_scope(node_type="app"))
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")

    assert result.success is True and result.preparing is None


@pytest.mark.asyncio
async def test_any_statement_finding_the_memory_pool_spent_is_a_503_not_a_500(service, provider) -> None:
    class PoolSpent(Exception):
        code = "Neo.TransientError.General.MemoryPoolOutOfMemoryError"

    provider.get_knowledge_hub_access_context_v2.side_effect = PoolSpent()
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True)

    assert (result.success, result.errorCode) == (False, 503)


def _check_stopped_by(cause: Exception) -> PermissionVerificationUnavailableError:
    """What ``check_access`` raises when ``cause`` stops it."""
    try:
        raise PermissionVerificationUnavailableError() from cause
    except PermissionVerificationUnavailableError as wrapped:
        return wrapped


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["raised", "in_a_group", "a_group_below_the_wrap"])
async def test_a_deadline_passing_inside_the_batch_check_is_a_503_not_a_500(service, provider, shape) -> None:
    """The check wraps whatever stopped it; the listing's own deadline stopping it is still the listing being busy, also where it
    stopped one of several tasks the check ran (a group the wrap carries as its cause)."""
    busy = KnowledgeHubListingBusy(timed_out=True)
    wrapped = _check_stopped_by(ExceptionGroup("walks", [ValueError("other"), busy]) if shape == "a_group_below_the_wrap" else busy)
    provider.get_knowledge_hub_connector_page_v3.side_effect = ExceptionGroup("pages", [wrapped]) if shape == "in_a_group" else wrapped
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")

    assert (result.success, result.errorCode, result.error) == (False, 503, str(KnowledgeHubListingBusy(timed_out=True)))


def test_a_cause_chain_that_loops_through_a_group_ends() -> None:
    wrapped = _check_stopped_by(ConnectionError("graph down"))
    group = ExceptionGroup("walks", [wrapped])
    wrapped.__cause__.__cause__ = group
    assert listing_busy(group) is None


class _ConnectionLost(Exception):
    """What a store client stamps on a lost connection (the PostgreSQL kernel's ``ConnectionLost`` declares the same)."""

    log_error_class = "unavailable"


@pytest.mark.asyncio
async def test_a_batch_check_the_graph_could_not_answer_is_a_503_to_retry(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.side_effect = _check_stopped_by(ConnectionError("graph down"))
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")

    assert (result.success, result.errorCode, result.error, result.items) == (False, 503, DATABASE_UNREACHABLE, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["raised", "wrapped", "in_a_group", "a_group_below_the_wrap", "stamped", "timed_out"])
async def test_a_graph_store_that_could_not_answer_is_a_503_to_retry(service, provider, shape) -> None:
    """A lost connection, however it reaches the listing, is the store restarting, not a fault: the web app asks again on a 503."""
    lost = ConnectionRefusedError("graph restarting")
    side_effect = {
        "raised": lost,
        "wrapped": _check_stopped_by(lost),
        "in_a_group": ExceptionGroup("pages", [lost, _ConnectionLost()]),
        "a_group_below_the_wrap": _check_stopped_by(ExceptionGroup("walks", [lost])),
        "stamped": _ConnectionLost(),
        "timed_out": TimeoutError(),
    }[shape]
    provider.get_knowledge_hub_connector_page_v3.side_effect = side_effect
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")

    assert (result.success, result.errorCode, result.error, result.items) == (False, 503, DATABASE_UNREACHABLE, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["raised", "wrapped", "beside_an_outage", "raised_while_handling_an_outage", "bare_wrap"])
async def test_a_bug_is_still_a_500_not_a_retry(service, provider, shape) -> None:
    """A bug of ours stays a 500, also when it sits beside, or was raised while handling, an outage: retrying would hide it."""
    bug = TypeError("bad arg")
    if shape == "raised_while_handling_an_outage":
        bug.__context__ = ConnectionError("graph down")
    side_effect = {
        "raised": bug,
        "wrapped": _check_stopped_by(bug),
        "beside_an_outage": ExceptionGroup("pages", [ConnectionError("graph down"), bug]),
        "raised_while_handling_an_outage": bug,
        "bare_wrap": PermissionVerificationUnavailableError(),
    }[shape]
    provider.get_knowledge_hub_connector_page_v3.side_effect = side_effect
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")

    assert (result.success, result.errorCode, result.items) == (False, 500, [])


@pytest.mark.asyncio
async def test_a_user_lookup_that_finds_the_memory_pool_spent_is_busy_not_an_unknown_user(service, provider) -> None:
    class PoolSpent(Exception):
        code = "Neo.TransientError.General.MemoryPoolOutOfMemoryError"

    provider.get_user_by_user_id.side_effect = PoolSpent()
    result = await service.get_nodes(user_id="u1", org_id="o1")

    assert (result.success, result.errorCode) == (False, 503)
    assert result.error != "User not found"
    # The person's record in the request's org (a person in two orgs has one in each).
    assert provider.get_user_by_user_id.call_args.kwargs == {"raise_on_error": True, "org_id": "o1"}
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()


@pytest.mark.asyncio
async def test_the_wrong_type_in_the_url_is_still_a_400(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope=admitted_scope(node_type="app")
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup"
    )
    assert result.success is False
    assert "type mismatch" in result.error.lower()


@pytest.mark.asyncio
async def test_a_folder_browse_is_not_a_type_mismatch(service, provider) -> None:
    """A folder is a record in the graph; comparing the raw strings would
    reject every folder browse."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [], scope=admitted_scope(node_type="record")
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="folder"
    )
    assert result.success is True


# --------------------------------------------------------------- paging

@pytest.mark.asyncio
async def test_a_page_carries_cursors_and_indices(service, provider) -> None:
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=5, has_more=True
    )
    result = await service.get_nodes(user_id="u1", org_id="o1", limit=1)

    pagination = result.pagination
    assert pagination.nextCursor and pagination.prevCursor is None
    assert (pagination.startIndex, pagination.endIndex) == (1, 1)
    assert pagination.currentPageItems == 1
    assert pagination.hasNext is True and pagination.hasPrev is False
    assert pagination.totalItems == 5
    # Legacy fields stay until the frontend moves off them.
    assert pagination.page == 1


@pytest.mark.asyncio
async def test_the_next_cursor_resumes_after_the_last_row(service, provider) -> None:
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=5, has_more=True
    )
    first = await service.get_nodes(user_id="u1", org_id="o1", limit=1)

    await service.get_nodes(
        user_id="u1", org_id="o1", limit=1, cursor=first.pagination.nextCursor
    )
    kwargs = provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs
    assert kwargs["after"] == {"nullRank": 0, "sortKey": "app one", "id": "app1"}
    assert kwargs["direction"] == "next"


@pytest.mark.asyncio
async def test_the_cursor_decides_sort_and_filters(service, provider) -> None:
    """The cursor wins over conflicting parameters, `include` does not.

    Scoped, because a `q` with no parent is a *global* search and would fan out
    across partitions instead of reaching a single listing query.
    """
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], total=5, has_more=True, scope=admitted_scope()
    )
    first = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup",
        limit=1, sort_by="createdAt", sort_order="desc", q="alpha",
    )

    await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup",
        limit=1, cursor=first.pagination.nextCursor,
        sort_by="name", sort_order="asc", q="beta",
    )
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert (kwargs["sort_field"], kwargs["sort_dir"]) == ("createdAt", "DESC")
    assert kwargs["filters"]["search_query"] == "alpha"


@pytest.mark.asyncio
async def test_a_cursor_from_another_user_is_refused(service, provider, logger,
                                                     config_service) -> None:
    """It is a 400, never a quietly-served first page."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=5, has_more=True
    )
    first = await service.get_nodes(user_id="u1", org_id="o1", limit=1)

    other = KnowledgeHubService(
        logger=logger, graph_provider=provider, config_service=config_service
    )
    result = await other.get_nodes(
        user_id="u2", org_id="o1", limit=1, cursor=first.pagination.nextCursor
    )
    assert result.success is False
    assert "invalid cursor" in result.error.lower()


@pytest.mark.asyncio
async def test_deep_page_numbers_are_refused(service, provider) -> None:
    """A page number re-traverses, so an unbounded one is free server load."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    result = await service.get_nodes(user_id="u1", org_id="o1", page=500, limit=200)
    assert result.success is False
    assert "invalid page" in result.error.lower()


@pytest.mark.asyncio
async def test_the_page_walk_is_bounded_by_queries_not_items(service, provider) -> None:
    """Each page walked is a listing query, whatever the page size, so the
    bound counts pages, not rows."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=100_000, has_more=True
    )
    refused = await service.get_nodes(user_id="u1", org_id="o1", page=MAX_PAGE_WALK + 1, limit=1)
    assert (refused.success, refused.errorCode) == (False, 400)
    assert "invalid page" in refused.error.lower()
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()

    allowed = await service.get_nodes(user_id="u1", org_id="o1", page=MAX_PAGE_WALK, limit=1)
    assert allowed.success is True
    assert provider.get_knowledge_hub_root_nodes_v2.await_count == MAX_PAGE_WALK


def _sorted_listing(names: list[str]) -> tuple[list[dict], Callable[..., Awaitable[dict]]]:
    """A root listing over these rows that honours limit and the keyset, as the
    provider does (limit + 1 rows read to tell whether more follow)."""
    rows = [row(f"r{i:03d}", name) for i, name in enumerate(names)]
    rows.sort(key=lambda r: (r["sortKey"], r["id"]))

    async def listing(*, limit: int, after: dict | None, direction: str, **_kwargs: object) -> dict:
        assert direction == "next"
        start = 0
        if after is not None:
            start = next(i for i, r in enumerate(rows) if r["id"] == after["id"]) + 1
        window = rows[start:start + limit + 1]
        page = envelope(window[:limit], total=len(rows), has_more=len(window) > limit)
        # Only the first page counts; later ones carry the total in the cursor.
        if after is not None:
            page["partitions"][0]["total"] = None
        return page

    return rows, listing


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_rows", [0, 1000], ids=["page_reads", "large_reads"])
@pytest.mark.parametrize("limit", [1, 3, 7])
async def test_numbered_pages_cover_the_listing_once_in_order(service, provider, limit, skip_rows) -> None:
    rows, listing = _sorted_listing([f"Name {n % 5} {n}" for n in range(20)])
    provider.get_knowledge_hub_root_nodes_v2.side_effect = listing
    provider.kh_skip_rows = skip_rows
    seen: list[str] = []
    for page in range(1, 20 // limit + 3):
        provider.get_knowledge_hub_root_nodes_v2.reset_mock()
        result = await service.get_nodes(user_id="u1", org_id="o1", page=page, limit=limit, sort_by="name",
                                         sort_order="asc")
        assert result.success is True
        # A backend that reads a page at a time takes one keyset step per page up to this one; one that takes large reads, the rows before the page in
        # one read and then the page from where they end. Neither reads past the end of the listing.
        if skip_rows:
            assert provider.get_knowledge_hub_root_nodes_v2.await_count == (2 if 0 < (page - 1) * limit < len(rows) else 1)
        else:
            assert provider.get_knowledge_hub_root_nodes_v2.await_count == min(page, -(-len(rows) // limit))
        expected = rows[(page - 1) * limit:page * limit]
        assert [i.id for i in result.items] == [r["id"] for r in expected]
        assert result.pagination.totalItems == len(rows)
        assert result.pagination.hasNext is (page * limit < len(rows))
        if expected:
            assert (result.pagination.startIndex, result.pagination.endIndex) == (
                (page - 1) * limit + 1, (page - 1) * limit + len(expected))
        seen.extend(i.id for i in result.items)
    assert seen == [r["id"] for r in rows]


@pytest.mark.asyncio
async def test_a_page_past_the_end_is_empty(service, provider) -> None:
    """Not the last page it reached, served under the number asked for."""
    provider.get_knowledge_hub_root_nodes_v2.side_effect = [
        envelope([row("app1", "App One", node_type="app")], total=2, has_more=True),
        envelope([row("app2", "App Two", node_type="app")], total=2, has_more=False),
    ]
    result = await service.get_nodes(user_id="u1", org_id="o1", page=5, limit=1)

    assert result.success is True
    assert result.items == []
    pagination = result.pagination
    assert (pagination.page, pagination.totalItems, pagination.totalPages) == (5, 2, 2)
    assert pagination.hasNext is False
    assert pagination.currentPageItems == 0
    assert (pagination.startIndex, pagination.endIndex) == (0, 0)
    assert pagination.nextCursor is None and pagination.prevCursor is None
    assert provider.get_knowledge_hub_root_nodes_v2.await_count == 2


@pytest.mark.asyncio
async def test_a_cursor_issued_for_one_folder_is_refused_on_another(service, provider) -> None:
    """The boundary and the carried total belong to the folder that issued them."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], total=5, has_more=True, scope=admitted_scope("folder-a")
    )
    first = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="folder-a", parent_type="recordGroup", limit=1
    )

    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="folder-b", parent_type="recordGroup",
        limit=1, cursor=first.pagination.nextCursor,
    )
    assert (result.success, result.errorCode) == (False, 400)
    assert result.error == "Invalid cursor: issued for a different location"
    assert provider.get_knowledge_hub_connector_page_v3.await_count == 1


@pytest.mark.asyncio
async def test_a_browse_cursor_stays_a_browse_when_the_request_asks_to_flatten(service, provider) -> None:
    """The cursor chose browse. flattened=true on the next request does not retarget it."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], total=5, has_more=True, scope=admitted_scope()
    )
    browse = {"user_id": "u1", "org_id": "o1", "parent_id": "p1", "parent_type": "recordGroup", "limit": 1}
    first = await service.get_nodes(**browse)

    result = await service.get_nodes(**browse, flattened=True, cursor=first.pagination.nextCursor)
    assert result.success is True
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["flatten"] is False


@pytest.mark.asyncio
async def test_a_search_cursor_pages_alone_and_is_refused_on_another_parent(service, provider) -> None:
    """Sending nextCursor by itself continues the search. A different parent is another location."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Report")], total=5, has_more=True, scope=admitted_scope()
    )
    searched = await service.get_nodes(user_id="u1", org_id="o1", q="report", limit=1)
    assert searched.pagination.nextCursor

    alone = await service.get_nodes(
        user_id="u1", org_id="o1", q="other", limit=1, cursor=searched.pagination.nextCursor,
    )
    assert alone.success is True
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["filters"]["search_query"] == "report"
    assert alone.filters.applied.q == "report"
    assert alone.filters.applied.sortBy == "updatedAt"
    assert alone.filters.applied.sortOrder == "desc"
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()

    bare = await service.get_nodes(
        user_id="u1", org_id="o1", limit=1, cursor=searched.pagination.nextCursor, flattened=False,
    )
    assert bare.success is True
    assert bare.filters.applied.q == "report"
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["flatten"] is True
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["filters"]["search_query"] == "report"

    elsewhere = await service.get_nodes(
        user_id="u1", org_id="o1", limit=1, cursor=searched.pagination.nextCursor,
        parent_id="p1", parent_type="recordGroup", flattened=True,
    )
    assert (elsewhere.success, elsewhere.errorCode) == (False, 400)
    assert elsewhere.error == "Invalid cursor: issued for a different location"


@pytest.mark.asyncio
async def test_a_listing_cursor_stays_a_listing_when_the_request_has_a_query(service, provider) -> None:
    """q on the next request does not turn a root listing into a search."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=5, has_more=True
    )
    first = await service.get_nodes(user_id="u1", org_id="o1", limit=1)

    result = await service.get_nodes(
        user_id="u1", org_id="o1", q="report", limit=1, cursor=first.pagination.nextCursor
    )
    assert result.success is True
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["search_query"] is None
    provider.get_knowledge_hub_connector_page_v3.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("request_kwargs", [{}, {"q": "report"}])
async def test_a_cursor_that_names_no_mode_is_refused(service, provider, request_kwargs) -> None:
    """A cursor issued before the mode was carried cannot say where it is from."""
    token = encode(
        KnowledgeHubCursor(
            boundary=Boundary(null_rank=0, sort_key="app one", last_id="app1"),
            items_seen=1, total=5, user_id="u1", org_id="o1",
        ),
        derive_cursor_secret("test-secret"),
    )
    result = await service.get_nodes(user_id="u1", org_id="o1", limit=1, cursor=token, **request_kwargs)
    assert (result.success, result.errorCode) == (False, 400)
    assert result.error == "Invalid cursor: issued for a different location"
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()
    provider.get_knowledge_hub_connector_page_v3.assert_not_called()


@pytest.mark.asyncio
async def test_a_search_pages_forward_and_back_on_its_own_cursors(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Report")], total=5, has_more=True
    )
    search = {"user_id": "u1", "org_id": "o1", "q": "report", "limit": 1}
    first = await service.get_nodes(**search)
    second = await service.get_nodes(**search, cursor=first.pagination.nextCursor)

    assert second.success is True
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["after"] == {"nullRank": 0, "sortKey": "report", "id": "r1"}
    assert kwargs["direction"] == "next"

    back = await service.get_nodes(**search, cursor=second.pagination.prevCursor)
    assert back.success is True
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["direction"] == "prev"


@pytest.mark.asyncio
async def test_a_browse_pages_forward_and_back_on_its_own_cursors(service, provider) -> None:
    """The control for the location check, under both names a folder is browsed
    by: it is a record in the graph, and the listing starts from the same node."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], total=5, has_more=True, scope=admitted_scope("f1", "record")
    )
    browse = {"user_id": "u1", "org_id": "o1", "parent_id": "f1", "limit": 1}
    first = await service.get_nodes(**browse, parent_type="folder")
    second = await service.get_nodes(**browse, parent_type="record", cursor=first.pagination.nextCursor)

    assert second.success is True
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["after"] == {"nullRank": 0, "sortKey": "record", "id": "r1"}
    assert kwargs["direction"] == "next"

    back = await service.get_nodes(**browse, parent_type="record", cursor=second.pagination.prevCursor)
    assert back.success is True
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["direction"] == "prev"


@pytest.mark.asyncio
async def test_a_page_number_walks_forward(service, provider) -> None:
    """`page` survives transitionally by paging for the caller."""
    provider.get_knowledge_hub_root_nodes_v2.side_effect = [
        envelope([row("app1", "App One", node_type="app")], total=3, has_more=True),
        envelope([row("app2", "App Two", node_type="app")], total=3, has_more=True),
    ]
    result = await service.get_nodes(user_id="u1", org_id="o1", page=2, limit=1)

    assert [item.id for item in result.items] == ["app2"]
    assert provider.get_knowledge_hub_root_nodes_v2.await_count == 2


# --------------------------------------------------------------- counts

@pytest.mark.asyncio
async def test_counts_describe_the_whole_result(service, provider) -> None:
    """A breakdown of the current page beside a total of everything would
    disagree on every page but the last."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")],
        total=3, has_more=True,
        ids=[{"id": "app1", "nodeType": "app"},
             {"id": "r1", "nodeType": "record"},
             {"id": "f1", "nodeType": "folder"}],
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", limit=1, include=["counts"]
    )

    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["include_ids"] is True
    assert result.counts.total == 3
    assert {item.label: item.count for item in result.counts.items} == {
        "apps": 1, "records": 1, "folders": 1,
    }


@pytest.mark.asyncio
async def test_ids_are_not_fetched_when_counts_were_not_asked_for(
    service, provider
) -> None:
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1")
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["include_ids"] is False


# --------------------------------------------------------------- rows

@pytest.mark.asyncio
async def test_rows_carry_the_parent_triple(service, provider) -> None:
    """A search hit renders "in <folder>" without a second lookup."""
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record", parent="f1", parent_type="folder")],
        scope=admitted_scope(),
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup"
    )
    item = result.items[0]
    assert item.parentId == "f1"
    assert (item.parent.id, item.parent.nodeType, item.parent.name) == (
        "f1", "folder", "Parent",
    )


@pytest.mark.asyncio
async def test_an_unknown_user_is_reported_without_querying(service, provider) -> None:
    provider.get_user_by_user_id.return_value = None
    result = await service.get_nodes(user_id="nobody", org_id="o1")
    assert result.success is False and result.error == "User not found"
    provider.get_knowledge_hub_root_nodes_v2.assert_not_called()


@pytest.mark.asyncio
async def test_without_a_signer_pages_work_but_hand_out_no_cursor(
    logger, provider
) -> None:
    """An unsigned cursor is an editable one, so none is handed out at all.

    The agent tools build this service without a config service and page by
    number; the HTTP router always passes one, so the API keeps its cursors.
    """
    unconfigured = KnowledgeHubService(logger=logger, graph_provider=provider)
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=5, has_more=True
    )
    result = await unconfigured.get_nodes(user_id="u1", org_id="o1", limit=1)

    assert result.success is True
    assert [item.id for item in result.items] == ["app1"]
    assert result.pagination.nextCursor is None
    assert result.pagination.prevCursor is None
    # A caller paging by number still has to learn there is a next page.
    assert result.pagination.hasNext is True


@pytest.mark.asyncio
async def test_a_cursor_is_refused_when_nothing_can_verify_it(
    logger, provider
) -> None:
    unconfigured = KnowledgeHubService(logger=logger, graph_provider=provider)
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    result = await unconfigured.get_nodes(user_id="u1", org_id="o1", cursor="anything")
    assert result.success is False
    assert "invalid cursor" in result.error.lower()


@pytest.mark.asyncio
async def test_page_numbers_still_walk_without_a_signer(logger, provider) -> None:
    """Walking uses cursors internally; they just never leave the process."""
    unconfigured = KnowledgeHubService(logger=logger, graph_provider=provider)
    provider.get_knowledge_hub_root_nodes_v2.side_effect = [
        envelope([row("app1", "App One", node_type="app")], total=3, has_more=True),
        envelope([row("app2", "App Two", node_type="app")], total=3, has_more=True),
    ]
    result = await unconfigured.get_nodes(user_id="u1", org_id="o1", page=2, limit=1)
    assert [item.id for item in result.items] == ["app2"]


@pytest.mark.asyncio
async def test_root_permissions_follow_the_callers_org_role(service, provider) -> None:
    """The graph User has no role, so the provider's root answer is MEMBER
    for every admin; the org role the router passes decides it instead."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    provider.get_knowledge_hub_context_permissions.return_value = {
        "role": "MEMBER", "canUpload": False, "canCreateFolders": False,
        "canEdit": False, "canDelete": False, "canManagePermissions": False,
    }
    result = await service.get_nodes(
        user_id="u1", org_id="o1", include=["permissions"], is_org_admin=True
    )
    assert result.permissions.role == "ADMIN"
    assert result.permissions.canManagePermissions is True


@pytest.mark.asyncio
async def test_collection_rows_carry_the_collection_role(service, provider) -> None:
    """Listing rows below an App have no role; collection content takes the
    caller's role on its collection (looked up once), connector content stays
    without one, and a role the query already set is kept."""
    rows = [
        {"id": "f1", "name": "F1", "nodeType": "folder", "origin": "COLLECTION", "connectorId": "kb-1"},
        {"id": "r1", "name": "R1", "nodeType": "record", "origin": "COLLECTION", "connectorId": "kb-1"},
        {"id": "r2", "name": "R2", "nodeType": "record", "origin": "COLLECTION", "connectorId": "kb-2",
         "userRole": "READER"},
        {"id": "g1", "name": "G1", "nodeType": "record", "origin": "CONNECTOR", "connectorId": "app1"},
    ]
    provider.get_user_kb_permission.return_value = "WRITER"
    await service._stamp_collection_roles(rows, "uk1")
    provider.get_user_kb_permission.assert_awaited_once_with("kb-1", "uk1", org_id=None)
    assert [r.get("userRole") for r in rows] == ["WRITER", "WRITER", "READER", None]


@pytest.mark.asyncio
async def test_collection_roles_are_looked_up_together(service, provider) -> None:
    """A page can name as many collections as it has rows, and one lookup after
    another made the listing wait for each in turn."""
    rows = [
        {"id": f"r{n}", "name": f"R{n}", "nodeType": "record", "origin": "COLLECTION", "connectorId": f"kb-{n}"}
        for n in range(3)
    ]
    running = most_at_once = 0

    async def role(kb_id: str, user_key: str, **_: object) -> str:
        nonlocal running, most_at_once
        running += 1
        most_at_once = max(most_at_once, running)
        await asyncio.sleep(0)
        running -= 1
        return f"role-of-{kb_id}"

    provider.get_user_kb_permission.side_effect = role
    await service._stamp_collection_roles(rows, "uk1")

    assert provider.get_user_kb_permission.await_count == 3
    assert most_at_once == 3
    assert [r["userRole"] for r in rows] == ["role-of-kb-0", "role-of-kb-1", "role-of-kb-2"]


@pytest.mark.asyncio
async def test_a_failed_collection_role_lookup_still_fails_the_listing(service, provider) -> None:
    provider.get_user_kb_permission.side_effect = RuntimeError("graph down")
    rows = [{"id": "r1", "name": "R1", "nodeType": "record", "origin": "COLLECTION", "connectorId": "kb-1"}]
    with pytest.raises(RuntimeError):
        await service._stamp_collection_roles(rows, "uk1")


@pytest.mark.asyncio
async def test_switched_off_demo_apps_leave_the_gate(logger, provider, config_service) -> None:
    """The Acme demo a user switched off is out of the root listing and out of a
    scoped browse's gate, so a deep link into it answers like a missing node."""
    service = KnowledgeHubService(
        logger=logger, graph_provider=provider, config_service=config_service,
        excluded_app_ids=frozenset({"app1"}),
    )
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope([])
    await service.get_nodes(user_id="u1", org_id="o1")
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["user_app_ids"] == ["kb-1"]

    provider.get_knowledge_hub_connector_page_v3.return_value = page_of([], scope={"admitted": False})
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app")
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert kwargs["gated_app_ids"] == ["kb-1"]
    # No grants are handed over: the page reads its connector's own, behind this gate.
    assert kwargs["granted_ids"] is None and kwargs.get("grants_by_connector") is None
    assert result.success is False and result.error == "Node not found"


# --------------------------------------------------------------- sort by origin

@pytest.mark.asyncio
async def test_an_origin_sort_reaches_the_root_query_and_stays_in_its_cursor(service, provider) -> None:
    """A sort the service does not map falls back to name, which is not what was asked for."""
    provider.get_knowledge_hub_root_nodes_v2.return_value = envelope(
        [row("app1", "App One", node_type="app")], total=2, has_more=True,
    )
    first = await service.get_nodes(user_id="u1", org_id="o1", limit=1, sort_by="origin", sort_order="asc")

    assert first.success is True
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["sort_field"] == "origin"
    assert first.filters.applied.sortBy == "origin"

    after = await service.get_nodes(user_id="u1", org_id="o1", limit=1, cursor=first.pagination.nextCursor)
    assert after.success is True
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["sort_field"] == "origin"
    assert after.filters.applied.sortBy == "origin"


@pytest.mark.asyncio
async def test_an_origin_sort_reaches_the_folder_query(service, provider) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record")], scope=admitted_scope(),
    )
    result = await service.get_nodes(
        user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup",
        sort_by="origin", sort_order="desc",
    )
    assert result.success is True
    kwargs = provider.get_knowledge_hub_connector_page_v3.call_args.kwargs
    assert (kwargs["sort_field"], kwargs["sort_dir"]) == ("origin", "DESC")


@pytest.mark.asyncio
async def test_a_browse_total_older_than_five_minutes_is_counted_again_without_the_boundary(service, provider, monkeypatch) -> None:
    """The page's own query counts only the rows past its boundary, so an aged total is asked for again from the start of the folder."""
    import app.utils.kh_cursor as kh_cursor
    from app.connectors.sources.localKB.handlers import knowledge_hub_service as khs

    clock = [1_000_000_000_000]
    monkeypatch.setattr(kh_cursor.time, "time", lambda: clock[0] / 1000)
    monkeypatch.setattr(khs.time, "time", lambda: clock[0] / 1000)
    browse = {"user_id": "u1", "org_id": "o1", "parent_id": "p1", "parent_type": "recordGroup", "limit": 1}
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of([row("r1", "Record")], total=5, has_more=True, scope=admitted_scope())
    first = await service.get_nodes(**browse)

    clock[0] += 299_000
    recent = await service.get_nodes(**browse, cursor=first.pagination.nextCursor)
    assert recent.pagination.totalItems == 5
    assert provider.get_knowledge_hub_connector_page_v3.call_args.kwargs["include_total"] is False

    clock[0] += 2_000
    provider.get_knowledge_hub_connector_page_v3.reset_mock()
    provider.get_knowledge_hub_connector_page_v3.side_effect = lambda **kw: page_of(
        [row("r2", "Second")], total=2 if kw["after"] is None else 1, has_more=kw["after"] is None, scope=admitted_scope())
    aged = await service.get_nodes(**browse, cursor=first.pagination.nextCursor)
    assert aged.pagination.totalItems == 2, "the whole folder, as the viewer may read it now"
    whole = provider.get_knowledge_hub_connector_page_v3.call_args_list[-1].kwargs
    assert (whole["after"], whole["include_total"]) == (None, True)


@pytest.mark.asyncio
async def test_counts_asked_for_on_a_later_browse_page_describe_the_whole_folder(service, provider) -> None:
    """A first page without counts issues a cursor carrying the total alone; a later page asking for counts counts the folder again, then carries them."""
    browse = {"user_id": "u1", "org_id": "o1", "parent_id": "p1", "parent_type": "recordGroup", "limit": 1}
    provider.get_knowledge_hub_connector_page_v3.side_effect = lambda **kw: page_of(
        [row("r2" if kw["after"] else "r1", "Record")], has_more=True, scope=admitted_scope(),
        total=5 if kw["include_total"] else None, counts={"record": 3, "folder": 2} if kw["include_total"] else None)
    first = await service.get_nodes(**browse)
    assert first.counts is None

    second = await service.get_nodes(**browse, cursor=first.pagination.nextCursor, include=["counts"])
    assert [item.id for item in second.items] == ["r2"]
    assert {item.label: item.count for item in second.counts.items} == {"records": 3, "folders": 2}
    assert sum(item.count for item in second.counts.items) == second.counts.total == second.pagination.totalItems == 5
    whole = provider.get_knowledge_hub_connector_page_v3.call_args_list[-1].kwargs
    assert (whole["after"], whole["include_total"]) == (None, True)

    provider.get_knowledge_hub_connector_page_v3.reset_mock()
    third = await service.get_nodes(**browse, cursor=second.pagination.nextCursor)
    fourth = await service.get_nodes(**browse, cursor=third.pagination.nextCursor, include=["counts"])
    assert provider.get_knowledge_hub_connector_page_v3.await_count == 2, "the counts travel in the cursor, also through a page that did not ask for them"
    assert sum(item.count for item in fourth.counts.items) == fourth.counts.total == 5


@pytest.mark.asyncio
async def test_counts_asked_for_on_a_later_root_page_describe_the_whole_listing(service, provider) -> None:
    ids = [{"id": "app1", "nodeType": "app"}, {"id": "kb-1", "nodeType": "app"}, {"id": "f1", "nodeType": "folder"}]
    provider.get_knowledge_hub_root_nodes_v2.side_effect = lambda **kw: envelope(
        [row("kb-1" if kw["after"] else "app1", "App", node_type="app")], total=3, has_more=True,
        ids=ids if kw["include_ids"] else None)
    first = await service.get_nodes(user_id="u1", org_id="o1", limit=1)
    assert provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs["include_ids"] is False

    second = await service.get_nodes(user_id="u1", org_id="o1", limit=1, cursor=first.pagination.nextCursor, include=["counts"])
    assert [item.id for item in second.items] == ["kb-1"]
    assert {item.label: item.count for item in second.counts.items} == {"apps": 2, "folders": 1}
    assert sum(item.count for item in second.counts.items) == second.counts.total == second.pagination.totalItems == 3
    whole = provider.get_knowledge_hub_root_nodes_v2.call_args.kwargs
    assert (whole["after"], whole["include_ids"]) == (None, True)


def test_only_postgresql_reads_the_rows_before_a_numbered_page_in_large_reads() -> None:
    """Neo4j's and ArangoDB's page reads hold every row they keep in memory against a pool (a 1,000-row read ran Neo4j's transaction pool out of memory):
    they read a page at a time. PostgreSQL's cost is per read, not per row."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    assert (Neo4jProvider.kh_skip_rows, ArangoHTTPProvider.kh_skip_rows) == (0, 0)
    assert PostgresGraphProvider.kh_skip_rows >= 1000


@pytest.mark.parametrize(("mode", "rows"), [("split", 1000), ("", 1000), ("legacy", 0), ("shadow", 0)])
def test_neo4j_reads_the_rows_before_a_numbered_browse_page_in_large_reads_only_when_browsing_split(monkeypatch, mode, rows) -> None:
    """A split browse reads its page by id from the listing it decided, so a large read holds no more than a page's: only it reads 1,000 rows
    at a time. Legacy, and every flatten (``kh_skip_rows``), read a page at a time."""
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    monkeypatch.setenv("KH_BROWSE_MODE", mode)
    neo4j = Neo4jProvider.__new__(Neo4jProvider)
    assert (neo4j.kh_browse_skip_rows, neo4j.kh_skip_rows) == (rows, 0)
    postgres = PostgresGraphProvider.__new__(PostgresGraphProvider)
    assert postgres.kh_browse_skip_rows == postgres.kh_skip_rows


@pytest.mark.asyncio
@pytest.mark.parametrize(("flattened", "reads"), [(False, [3, 1]), (True, [1, 1, 1, 1])], ids=["browse", "flatten"])
async def test_a_browse_reads_the_rows_before_a_numbered_page_by_its_own_read_size(service, provider, flattened, reads) -> None:
    rows, _ = _sorted_listing([f"n{i:02d}" for i in range(9)])

    async def connector_page(*, limit: int, after: dict | None, **_kwargs: object) -> dict:
        start = 0 if after is None else next(i for i, r in enumerate(rows) if r["id"] == after["id"]) + 1
        window = rows[start:start + limit + 1]
        return page_of(window[:limit], scope=admitted_scope("g1"), total=len(rows), has_more=len(window) > limit)

    provider.get_knowledge_hub_connector_page_v3.side_effect = connector_page
    provider.kh_skip_rows, provider.kh_browse_skip_rows = 0, 1000
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="g1", parent_type="recordGroup", flattened=flattened,
                                     page=4, limit=1, sort_by="name", sort_order="asc")

    assert result.success is True
    assert [i.id for i in result.items] == [rows[3]["id"]]
    assert [c.kwargs["limit"] for c in provider.get_knowledge_hub_connector_page_v3.call_args_list] == reads


# --------------------------------------------------------------- people on record rows

def _browse_with_people(provider: AsyncMock, summary: object) -> None:
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("r1", "Record one"), row("f1", "Folder", node_type="folder"), row("r2", "Record two")],
        scope=admitted_scope(),
    )
    provider.get_records_people_summary = AsyncMock(return_value=summary)


@pytest.mark.asyncio
async def test_record_rows_get_people_folders_do_not(service, provider) -> None:
    """TS-KH-05 (unit part): a record row carries its Author and Last modified by; a folder carries neither, and the
    viewer's own user is marked as the viewer."""
    _browse_with_people(provider, {
        "r1": {"author": {"id": "uk1", "collection": "users", "name": "Me"},
               "lastModifiedBy": {"id": "p-9", "collection": "people", "name": "Priya"}},
        "f1": {"author": {"id": "p-9", "collection": "people", "name": "Priya"}, "lastModifiedBy": None},
    })
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup")

    by_id = {item.id: item for item in result.items}
    assert by_id["r1"].author.model_dump() == {"id": "uk1", "name": "Me", "isCurrentUser": True}
    assert by_id["r1"].lastModifiedBy.model_dump() == {"id": "p-9", "name": "Priya", "isCurrentUser": False}
    assert by_id["r2"].author is None and by_id["r2"].lastModifiedBy is None
    assert by_id["f1"].author is None and by_id["f1"].lastModifiedBy is None
    asked = provider.get_records_people_summary.await_args
    assert asked.args[0] == ["r1", "r2"] and asked.args[1] == "o1"


@pytest.mark.asyncio
async def test_one_people_call_per_page(service, provider) -> None:
    """One people read for the whole page, whatever the number of record rows; a page of folders reads none."""
    _browse_with_people(provider, {})
    await service.get_nodes(user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup")
    assert provider.get_records_people_summary.await_count == 1

    provider.get_records_people_summary.reset_mock()
    provider.get_knowledge_hub_connector_page_v3.return_value = page_of(
        [row("f1", "Folder", node_type="folder")], scope=admitted_scope(),
    )
    await service.get_nodes(user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup")
    provider.get_records_people_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_people_read_leaves_the_listing_whole(service, provider) -> None:
    """People are display data: a failed read lists the same rows without them, never an error."""
    _browse_with_people(provider, {})
    provider.get_records_people_summary.side_effect = RuntimeError("store down")
    result = await service.get_nodes(user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup")

    assert result.success is True
    assert [item.id for item in result.items] == ["r1", "f1", "r2"]
    assert all(item.author is None and item.lastModifiedBy is None for item in result.items)
