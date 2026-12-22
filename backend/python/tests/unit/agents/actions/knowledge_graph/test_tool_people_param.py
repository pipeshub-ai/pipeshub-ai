"""``people`` on ``search``, ``search_timeline``, ``summarize`` and ``navigate`` (TS-AGT-01, TS-AGT-04, TS-AGT-05,
TS-AGT-06).

The parameter's schema comes from the role registry. Resolved people go into the same ``search_with_filters`` call as
the tool's dates and the turn's own people, and the outside-dates re-search keeps them. ``navigate`` maps the Author
roles to the listing's ``author_ids`` and refuses any other role.
"""
from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import jsonschema
import pytest

from app.agent_loop_lib.tools.base import ToolOutput
from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR, BoundMethodTool
from app.agent_loop_lib.tools.errors import ToolValidationError
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.navigator import GraphNavigator
from app.agents.actions.knowledge_graph.ops import INVALID_CALL, entity_filters
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    DATE_FILTER_SAFETY_NET_ENV_VAR,
)
from app.agents.actions.knowledge_graph.ops.people_args import (
    MAX_PEOPLE_ARGS,
    PeopleArgsError,
    parse_people_args,
)
from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range
from app.agents.actions.knowledge_graph.ops.timeline import TIMELINE_SUMMARIES_ENV_VAR
from app.core.org_context import OrgContext, bind
from app.modules.retrieval.allowed_scope import Scope
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    PERSON_ROLES,
    ROLE_NAMES,
)

_TOOLS = ("search", "search_timeline", "summarize", "navigate")
_FIXTURES = Path(__file__).parent / "fixtures" / "people_tool_calls.json"
_PYTHON_ROOT = Path(__file__).resolve().parents[5]
_ME_AUTHOR = [{"person": "me", "roles": ["author"]}]
CONTEXT = EntityAccessContext(
    org_id="org-1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"jira-1"}),
    record_group_ids=frozenset(), app_names={"jira-1": "Jira"},
)


def _tool(tool: str) -> BoundMethodTool:
    return BoundMethodTool(getattr(KnowledgeGraph(), tool), getattr(getattr(KnowledgeGraph, tool), TOOL_META_ATTR))


def _schema(tool: str) -> dict[str, Any]:
    return _tool(tool).to_schema().input_schema


def _range(**dates: str) -> dict[str, int]:
    time_range, error = parse_time_range(**dates)
    assert error is None and time_range is not None
    return time_range


def _retrieval() -> AsyncMock:
    retrieval = AsyncMock()
    retrieval.search_with_filters = AsyncMock(
        return_value={"status_code": 200, "searchResults": [], "virtual_to_record_map": {}},
    )
    retrieval.allowed_scope = AsyncMock(return_value=Scope(checked={"vr-1": "r-1"}))
    return retrieval


def _linked(*users: dict[str, str]) -> AsyncMock:
    """``find_people_linked_to_records``: these users are linked to a record the reader can read; no one else is."""
    async def linked(_org: str, fragment: str, **_: object) -> list[dict[str, str]]:
        return [
            {**u, "collection": "users"} for u in users
            if fragment in u["fullName"].lower() or fragment in u["email"].lower()
        ]
    return AsyncMock(side_effect=linked)


def _state(retrieval: Any, filters: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "logger": MagicMock(), "retrieval_service": retrieval, "graph_provider": AsyncMock(),
        "config_service": MagicMock(), "org_id": "org-1", "user_id": "u1", "user_email": "me@x.io",
        "user_info": {"userId": "u1", "orgId": "org-1"}, "filters": filters or {"apps": ["app-1"], "kb": []},
        "final_results": [], **extra,
    }


@pytest.fixture(autouse=True)
def _plain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TIMELINE_SUMMARIES_ENV_VAR, "false")
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=CONTEXT))


@pytest.mark.parametrize("tool", _TOOLS)
def test_schema_enum_from_registry(tool: str) -> None:
    """TS-AGT-01: each tool takes ``people`` (at most 3), its role enum and descriptions read from the registry."""
    meta = getattr(getattr(KnowledgeGraph, tool), TOOL_META_ATTR)
    param = next(p for p in meta.parameters if p.name == "people")
    assert param.required is False and param.max_items == MAX_PEOPLE_ARGS == 3
    assert param.items["properties"]["roles"]["items"]["enum"] == list(ROLE_NAMES)
    assert param.items["required"] == ["person", "roles"]
    for role in PERSON_ROLES:
        assert f"{role.name}: {role.description}" in param.description
    prop = _schema(tool)["properties"]["people"]
    # The cap is in the description and enforced by the server, never sent as `maxItems`: models read that keyword
    # as an argument name and send `maxItems`, which the tool refuses as unexpected.
    assert prop["type"] == "array" and "maxItems" not in prop and f"at most {MAX_PEOPLE_ARGS}" in prop["description"]


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_max_items_argument_is_refused(tool: str) -> None:
    """What a model sent when the schema carried `maxItems`: an unknown argument, so the call failed before it ran."""
    with pytest.raises(ToolValidationError, match="maxItems"):
        _tool(tool).validate({"query": "x", "maxItems": 3})


def test_golden_calls_validate() -> None:
    """TS-AGT-06: real argument shapes validate against the model-facing schema; malformed ones do not, and the
    server-side check refuses them too."""
    golden = json.loads(_FIXTURES.read_text(encoding="utf-8"))
    for case in golden["valid"]:
        jsonschema.validate(case["arguments"], _schema(case["tool"]))
        parse_people_args(case["arguments"]["people"])
    by_question = {c["question"]: c["arguments"] for c in golden["valid"]}
    assert by_question["files Priya wrote last month"]["people"] == [{"person": "Priya", "roles": ["author"]}]
    assert by_question["tickets assigned to me"]["people"] == [{"person": "me", "roles": ["assignee"]}]
    for case in golden["invalid"]:
        if case.get("server_only"):  # the cap is not in the schema (see test_schema_enum_from_registry)
            jsonschema.validate(case["arguments"], _schema(case["tool"]))
        else:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(case["arguments"], _schema(case["tool"]))
        with pytest.raises(PeopleArgsError):
            parse_people_args(case["arguments"]["people"])


@pytest.mark.asyncio
async def test_people_and_dates_one_search_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """TS-AGT-04: the tool's people, the turn's people and the tool's dates go into one ``search_with_filters``
    call, through the knowledge service the tool calls."""
    monkeypatch.setenv(DATE_FILTER_SAFETY_NET_ENV_VAR, "false")
    turn_people = [{"roles": ["reporter"], "emails": ["lead@x.io"]}]
    retrieval = _retrieval()
    state = _state(retrieval, {"apps": ["app-1"], "kb": [], "people": turn_people})
    with bind(OrgContext("org-1", "u1", "user", "jwt", "req-1")), patch(
        "app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", new=AsyncMock(return_value=[]),
    ):
        await KnowledgeGraph(state).search(
            query="renewal terms", created_after="2025-02-01", created_before="2025-02-10", people=_ME_AUTHOR,
        )
    retrieval.search_with_filters.assert_awaited_once()
    call = retrieval.search_with_filters.await_args.kwargs
    assert call["filter_groups"]["people"] == [*turn_people, {"roles": ["author"], "self": True}]
    assert call["time_range"] == _range(created_after="2025-02-01", created_before="2025-02-10")
    assert call["people_self_user_id"]


@pytest.mark.asyncio
async def test_outside_dates_net_still_runs_for_model_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model's dates still get the search without them (``ops/outside_dates``), and that one keeps the people."""
    monkeypatch.setenv(DATE_FILTER_SAFETY_NET_ENV_VAR, "true")
    retrieval = _retrieval()
    state = _state(retrieval)
    with bind(OrgContext("org-1", "u1", "user", "jwt", "req-1")), patch(
        "app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", new=AsyncMock(return_value=[]),
    ):
        await KnowledgeGraph(state).search(query="renewal terms", modified_after="2025-02-01", people=_ME_AUTHOR)
    calls = [c.kwargs for c in retrieval.search_with_filters.await_args_list]
    assert {bool(c["time_range"]) for c in calls} == {True, False}
    for c in calls:
        assert c["filter_groups"]["people"] == [{"roles": ["author"], "self": True}]


@pytest.mark.asyncio
async def test_ambiguous_person_searches_nothing() -> None:
    """TS-AGT-03 through the tool: the pick-by-email reply, and retrieval is never called."""
    retrieval = _retrieval()
    state = _state(retrieval)
    state["graph_provider"].find_people_linked_to_records = _linked(
        {"id": "u-a", "fullName": "Priya Raman", "email": "priya@x.io"},
        {"id": "u-b", "fullName": "Priya Raman", "email": "praman@y.io"},
    )
    with bind(OrgContext("org-1", "u1", "user", "jwt", "req-1")):
        out = await KnowledgeGraph(state).search(query="x", people=[{"person": "Priya Raman", "roles": ["author"]}])
    assert isinstance(out, str) and "priya@x.io" in out and "praman@y.io" in out
    retrieval.search_with_filters.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeline_carries_people_into_every_period() -> None:
    retrieval = _retrieval()
    state = _state(retrieval)
    await KnowledgeGraph(state).search_timeline(
        query="migration", start="2025-01-01", end="2025-03-31", people=_ME_AUTHOR,
    )
    retrieval.search_with_filters.assert_awaited()
    for call in retrieval.search_with_filters.await_args_list:
        assert call.kwargs["filter_groups"]["people"] == [{"roles": ["author"], "self": True}]


@pytest.mark.asyncio
async def test_timeline_refusal_is_a_failed_call() -> None:
    retrieval = _retrieval()
    ok, text = await KnowledgeGraph(_state(retrieval)).search_timeline(
        query="migration", people=[{"person": "me", "roles": ["boss"]}],
    )
    assert ok is False and "not known" in text
    retrieval.search_with_filters.assert_not_awaited()


@pytest.mark.asyncio
async def test_summarize_passes_people_to_its_search() -> None:
    state = _state(_retrieval())
    search = AsyncMock(return_value=json.dumps({"status": "success", "message": "m", "results": [], "result_count": 0}))
    with patch("app.harness.quarantine.summarizer_in", return_value=MagicMock()), patch(
        "app.harness.knowledge.knowledge_service.KnowledgeService.search", new=search,
    ):
        out = await KnowledgeGraph(state).summarize(query="renewals", people=_ME_AUTHOR)
    assert search.await_args.args[1].people == _ME_AUTHOR
    assert json.loads(out)["results"] == []


@pytest.mark.asyncio
async def test_summarize_ambiguous_reply_names_only_readable_people() -> None:
    """The ambiguous-name reply goes to the agent as it is, unsummarized: it names only people linked to a record
    the reader can read. A same-name person linked only to an unreadable record is left out."""
    state = _state(_retrieval())
    # A third Priya Raman (hidden@z.io) is linked only to a record the reader cannot read, so the store's join over
    # the reader-checked map never returns it.
    state["graph_provider"].find_people_linked_to_records = _linked(
        {"id": "u-a", "fullName": "Priya Raman", "email": "priya@x.io"},
        {"id": "u-b", "fullName": "Priya Raman", "email": "praman@y.io"},
    )
    summarizer = MagicMock()
    summarizer.summarize = AsyncMock()
    with bind(OrgContext("org-1", "u1", "user", "jwt", "req-1")), patch(
        "app.harness.quarantine.summarizer_in", return_value=summarizer,
    ):
        out = await KnowledgeGraph(state).summarize(
            query="renewals", people=[{"person": "Priya Raman", "roles": ["author"]}],
        )
    message = json.loads(out)["message"]
    assert "priya@x.io" in message and "praman@y.io" in message
    assert "hidden@z.io" not in message
    summarizer.summarize.assert_not_awaited()
    state["retrieval_service"].search_with_filters.assert_not_awaited()


def _navigate_state() -> dict[str, Any]:
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey", "orgId": "org-1", "email": "me@x.io"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.find_users = AsyncMock(return_value=[{"id": "u-me2", "fullName": "Me", "email": "me@x.io"}])
    gp.find_people = AsyncMock(return_value=[])
    return {
        "org_id": "org-1", "user_id": "u1", "user_email": "me@x.io", "has_knowledge": True,
        "available_connectors": [{"id": "conn-jira", "name": "Jira Cloud", "type": "JIRA"}], "graph_provider": gp,
        "retrieval_service": _retrieval(),
    }


def _hub_response() -> MagicMock:
    resp = MagicMock()
    resp.success, resp.items, resp.error, resp.breadcrumbs = True, [], None, []
    resp.pagination = None
    return resp


_GET_NODES = "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes"


def _refused(result: object) -> str:
    """A caller mistake, as main answers one: ``ToolOutput`` with ``INVALID_CALL``, never a bare ``(False, text)``."""
    assert isinstance(result, ToolOutput), result
    assert result.success is False and result.error_code == INVALID_CALL
    return str(result.error)


def _get_nodes_mock() -> Any:  # noqa: ANN401
    """The listing navigate calls, specced from the real method: a call with an argument it does not take fails."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )

    return create_autospec(KnowledgeHubService.get_nodes, return_value=_hub_response())


def test_the_listing_takes_author_ids_by_keyword() -> None:
    """The listing navigate calls takes the author filter by keyword, as navigate passes it."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )

    real = inspect.signature(KnowledgeHubService.get_nodes).parameters
    assert "author_ids" in real, "KnowledgeHubService.get_nodes has no author_ids yet"
    assert real["author_ids"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


@pytest.mark.parametrize("depth", [1, 3])
@pytest.mark.asyncio
async def test_navigate_with_an_author_lists_the_whole_subtree(depth: int) -> None:
    """With people, navigate asks the listing for the whole subtree whatever ``depth`` says, as the listing's Author
    filter does; without people the depth bounds the walk as before."""
    get_nodes = _get_nodes_mock()
    with patch(_GET_NODES, new=get_nodes):
        ok, _ = await KnowledgeGraph(_navigate_state()).navigate(people=[{"person": "me", "roles": ["author"]}], depth=depth)
        assert ok
        asked = get_nodes.await_args.kwargs
        assert asked["flattened"] is True and asked["depth"] is None and asked["author_ids"]

        ok, _ = await KnowledgeGraph(_navigate_state()).navigate(depth=depth)
        assert ok
        asked = get_nodes.await_args.kwargs
        assert asked["flattened"] is (depth > 1) and asked["depth"] == depth and "author_ids" not in asked


@pytest.mark.asyncio
async def test_navigate_maps_author_roles_and_refuses_others() -> None:
    """TS-AGT-05: the Author roles become the listing's ``author_ids`` ("me": the token user's own nodes; a name: the
    person linked to a readable record); any other role, a mix, or two people are a tool error that lists nothing."""
    get_nodes = _get_nodes_mock()
    with patch(_GET_NODES, new=get_nodes):
        ok, _ = await KnowledgeGraph(_navigate_state()).navigate(people=[{"person": "me", "roles": list(AUTHOR_FACET_ROLES)}])
        assert ok
        assert get_nodes.await_args.kwargs["author_ids"] == ["u-me2", "ukey"]

        state = _navigate_state()
        state["graph_provider"].find_people_linked_to_records = _linked({"id": "u-p", "fullName": "Priya", "email": "p@x.io"})
        ok, _ = await KnowledgeGraph(state).navigate(people=[{"person": "Priya", "roles": ["author"]}])
        assert ok and get_nodes.await_args.kwargs["author_ids"] == ["u-p"]

        get_nodes.reset_mock()
        for bad in (
            [{"person": "me", "roles": ["assignee"]}],
            [{"person": "me", "roles": ["author", "editor"]}],
            [{"person": "me", "roles": ["author"]}, {"person": "Priya", "roles": ["author"]}],
        ):
            text = _refused(await KnowledgeGraph(_navigate_state()).navigate(people=bad))
            assert "use knowledgegraph__search" in text
        get_nodes.assert_not_awaited()

        ok, _ = await KnowledgeGraph(_navigate_state()).navigate()
        assert ok and "author_ids" not in get_nodes.await_args.kwargs


@pytest.mark.asyncio
async def test_navigate_me_is_the_token_user_not_the_agent_identity() -> None:
    """R1-4: in an on-behalf run, navigate's "me" is the token user's graph node (and their email's nodes), as in the
    search; never the agent identity the knowledge is read as."""
    get_nodes = _get_nodes_mock()
    state = _navigate_state()
    state.update({
        "user_id": "bob-id", "knowledge_user_id": "creator-id", "user_email": "bob@x.io",
        "user_info": {"userId": "bob-id", "orgId": "org-1", "callerUserId": "bob-id"},
    })
    gp = state["graph_provider"]
    gp.get_user_by_user_id = AsyncMock(
        side_effect=lambda uid, **_: {"_key": f"key-of-{uid}", "orgId": "org-1", "email": f"{uid[:-3]}@x.io"},
    )
    gp.find_users = AsyncMock(return_value=[])
    with patch(_GET_NODES, new=get_nodes):
        ok, _ = await KnowledgeGraph(state).navigate(people=_ME_AUTHOR)
    assert ok
    assert get_nodes.await_args.kwargs["author_ids"] == ["key-of-bob-id"]


@pytest.mark.asyncio
async def test_navigate_never_sends_an_empty_or_blank_author() -> None:
    """R1-8: a "me" with no graph user, or a person whose only id is blank, is refused; the listing (which reads an
    empty or blank author list as no author filter) is never called with one."""
    get_nodes = _get_nodes_mock()
    no_user = _navigate_state()
    no_user["graph_provider"].get_user_by_user_id = AsyncMock(return_value=None)
    no_user["graph_provider"].find_users = AsyncMock(return_value=[])
    blank = _navigate_state()
    blank["graph_provider"].find_people_linked_to_records = _linked({"id": " ", "fullName": "Priya", "email": "p@x.io"})
    with patch(_GET_NODES, new=get_nodes):
        for state, who in ((no_user, "me"), (blank, "Priya")):
            result = await KnowledgeGraph(state).navigate(people=[{"person": who, "roles": ["author"]}])
            assert "names no one" in _refused(result)
    get_nodes.assert_not_awaited()
    with pytest.raises(ValueError, match="author_ids"):
        await GraphNavigator(MagicMock(), "u1", "ukey", "org-1").navigate(author_ids=[""])


@pytest.mark.asyncio
async def test_navigate_people_with_cursor_is_refused() -> None:
    """R1-7: a cursor carries its own filters, so people with a cursor is refused instead of dropped."""
    get_nodes = _get_nodes_mock()
    with patch(_GET_NODES, new=get_nodes):
        text = _refused(await KnowledgeGraph(_navigate_state()).navigate(cursor="c-1", people=_ME_AUTHOR))
    assert "cursor" in text
    get_nodes.assert_not_awaited()


def test_catalog_current() -> None:
    """The control-plane catalog digests every tool's parameters: it was regenerated for ``people``."""
    done = subprocess.run(
        [sys.executable, "-m", "app.control_plane.catalog.dump", "--check"],
        cwd=_PYTHON_ROOT, capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
