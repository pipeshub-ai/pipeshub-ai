"""What a run may count at most, in every state a turn can have. The state is built as the agent route builds it (its own filter
functions, ``build_initial_state``, ``AgentContext``), over every way a run can be limited or say nothing. Each place of the
world holds another power of two, so a count names the places it read. The oracle is written here by hand, and ``find_records``
is asked the same on the same state."""
from __future__ import annotations

import itertools
import logging
import re
from typing import Any

import pytest

from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.actions.dashboards import tools
from app.agents.actions.knowledge_graph.ops.record_query import execute_find_records
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
)
from app.api.routes.agent import (
    _filter_knowledge_by_enabled_sources,
    _resolve_turn_filters,
)
from app.modules.agents.qna.chat_state import build_initial_state
from app.modules.dashboards.viewer import NoSource, Viewer
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from harness_core.journal.types import DASHBOARD_PROPOSALS
from tests.unit.modules.dashboards import in_run, served
from tests.unit.modules.dashboards.in_run import FULL, TICKETS, dashboard
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

A, K = w.APP_LEVEL_APP, w.RECORD_LEVEL_APP
PLACES = {"c-app": 1, "c-team": 2, "c-team-sub": 4, "c-break": 8, "c-shared-sub": 16}
APP_OF = {"c-app": A}
WORLD = [r for place, many in PLACES.items() for r in tickets(place, many, app=APP_OF.get(place, K), container=place)]
EVERYTHING = frozenset(PLACES)
IN_K = EVERYTHING - {"c-app"}
TEAM = frozenset({"c-team", "c-team-sub", "c-break"})
FILE = "c-team-sub-000"

# An agent's stored sources, and the places they reach.
AGENTS: dict[str, tuple[list[Any], frozenset[str]]] = {
    "none": ([], frozenset()), "app": ([{"connectorId": A, "type": "ZENDESK"}], frozenset({"c-app"})),
    "collection": ([{"connectorId": K, "type": "KB"}], IN_K),
    "both": ([{"connectorId": A, "type": "ZENDESK"}, {"connectorId": K, "type": "KB"}], EVERYTHING),
    "a folder of it": ([{"connectorId": K, "type": "KB", "filters": '{"recordGroups": ["c-team"]}'}], TEAM),
    "a folder, and an app": ([{"connectorId": K, "type": "KB", "filters": '{"recordGroups": ["c-team"]}'}, {"connectorId": A, "type": "Z"}], TEAM | {"c-app"}),
    "a limit that cannot be read": ([{"connectorId": K, "type": "KB", "filters": '{"recordGroups": 7}'}], frozenset()),
    "a limit that is no text": ([{"connectorId": K, "type": "KB", "filters": "{oops"}], frozenset()),
    "a source without its id": ([{"type": "JIRA"}], frozenset()), "a source with an empty id": ([{"type": "KB", "connectorId": ""}], frozenset()),
    "a source with a blank id": ([{"type": "KB", "connectorId": "  "}], frozenset()), "a source whose id is no text": ([{"type": "JIRA", "connectorId": 7}], frozenset()),
    "one with, one without an id": ([{"type": "JIRA"}, {"connectorId": A, "type": "Z"}], frozenset({"c-app"})),
    "a source that is gone": ([{"connectorId": "app-gone", "type": "KB"}], frozenset()), "no object": (["app-all", None], frozenset()),
}
PICKS: dict[str, tuple[Any, Any]] = {
    "nothing sent": (None, None), "an empty object": ({}, None), "empty lists": ({"apps": [], "kb": []}, "nothing"), "nulls": ({"apps": None, "kb": None}, None),
    "the app": ({"apps": [A], "kb": []}, frozenset({"c-app"})), "the collection": ({"apps": [], "kb": [K]}, IN_K), "the collection as an app": ({"apps": [K]}, None),
    "a folder": ({"apps": [], "kb": [], "recordGroups": ["c-shared-sub"]}, frozenset({"c-shared-sub"})), "a file": ({"records": [FILE]}, frozenset({"c-team-sub"})),
    "one that is gone": ({"apps": ["app-gone"], "kb": []}, frozenset()), "a client's own bound": ({"apps": [], "kb": [], "allowedApps": [A, K], "strictScope": False}, "nothing"),
    "no list": ({"apps": A, "kb": 7}, None),
}
CONNECTIONS: dict[str, tuple[Any, frozenset[str]]] = {
    "no app": (None, EVERYTHING), "an app limited to one": ({"apps": [A], "recordGroups": [], "records": []}, frozenset({"c-app"})),
    "one limited to a folder": ({"apps": [], "recordGroups": ["c-team"], "records": []}, TEAM), "one limited to nothing": ({"apps": [], "recordGroups": [], "records": []}, frozenset()),
}


class Graph(in_run.Store):
    """The store with the two reads the route makes before the loop: who the person is, and whether an app's index is ready."""

    async def get_user_by_user_id(self, user_id: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"_key": user_id, "id": user_id, "userId": user_id, "orgId": w.ORG}

    async def get_nodes_by_field_in(self, collection: str, field_name: str, field_values: list[str], **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        found = await super().get_nodes_by_field_in(collection, field_name, field_values, **kw)
        return [{**f, "vectorMembershipBackfilled": True} for f in found] if collection == "apps" else found


async def _state(agent: str, pick: str, connection: str, *, strict: bool, search: bool, asker: str = w.ADMIN) -> AgentContext:
    store = Graph(WORLD)
    knowledge, _ = AGENTS[agent]
    filters = await _resolve_turn_filters(
        agent_id="agent-1", agent_knowledge=knowledge, requested_filters=PICKS[pick][0], graph_provider=store, caller_user_id=asker, org_id=w.ORG,
        logger=logging.getLogger("run-states"), connection_sources=CONNECTIONS[connection][0], retrieval_user_id=asker, searches_knowledge=search, strict=strict)
    if not filters.get("kb"):
        filters["kb"] = ["NO_KB_SELECTED"]
    if strict:
        filters["strictScope"] = True
    knowledge = _filter_knowledge_by_enabled_sources(knowledge, filters)
    if not search:
        filters = {"apps": [], "kb": ["NO_KB_SELECTED"], **({"strictScope": True} if filters.get("strictScope") else {})}
        knowledge = []
    return _context(store, asker, filters, knowledge)


def _context(store: Any, asker: str, filters: Any, knowledge: Any, **more: Any) -> AgentContext:  # noqa: ANN401
    query = {"filters": filters, "knowledge": knowledge, "nodeFeatures": [DASHBOARD_PROPOSALS], "conversationId": "conv-1", "timezone": "UTC", "currentTime": w.NOW.isoformat(), "query": "q", **more}
    state = build_initial_state(query, {"userId": asker, "orgId": w.ORG, "userEmail": "x@y.z"}, None, logging.getLogger("run-states"), None, store, None,
                                served.config(include_demo=False, asker=asker), "m", "k", has_sql_connector=False)
    state |= {"client_name": "pipeshub-ai", KNOWLEDGE_GRAPH_POLICY_STATE_KEY: FULL, EXCLUDED_APP_IDS_STATE_KEY: [w.DEMO_APP], "event_sink": in_run.Sink(), "sse_protocol": "agui"}
    return AgentContext.from_chat_state(state)


def places(value: float | None) -> frozenset[str]:
    return frozenset(p for p, many in PLACES.items() if int(value or 0) & many)


async def test_no_state_of_an_agents_turn_counts_more_than_it_may_read(monkeypatch: pytest.MonkeyPatch) -> None:
    bad: list[Any] = []
    states = told_same = counted = 0
    with in_run.offering(monkeypatch):
        for agent, pick, connection, strict, search in itertools.product(AGENTS, PICKS, CONNECTIONS, (False, True), (True, False)):
            monkeypatch.setattr(tools.MessagingFactory, "create_lease_manager", lambda *_, fresh=served.Leases(): fresh)
            context = await _state(agent, pick, connection, strict=strict, search=search)
            states += 1
            at = (agent, pick, connection, strict, search)
            bound, own = CONNECTIONS[connection][1], AGENTS[agent][1]
            most, picked = (own & bound if search else frozenset()), PICKS[pick][1]
            if picked == "nothing":
                most = frozenset()
            elif picked is not None:
                most &= picked
            if not most and search and CONNECTIONS[connection][0] is not None and not strict:
                # Where a turn of a connected app picks nothing, the app's own limit is the pick (``within_connection``).
                most = own & bound
            offered = await tools.offered_in(context)
            got = await tools.PreviewTool(context).execute(definition=dashboard())
            value = got.data["tiles"][0].get("value") if got.success else None
            # The one file of a pick counts 1, which is no sum of places.
            seen = frozenset({"c-team-sub"}) if pick == "a file" and value == 1 else places(value)
            if seen - most:
                bad.append(("counts more than it may read", *at, value))
            counted += bool(value)
            if got.success != offered:
                bad.append(("the offer and the call differ", *at, offered, got.error))
            if offered and agent == "none":
                bad.append(("offered without a source", *at))
            ok, text = await execute_find_records(context.tool_state, where=[TICKETS])
            other = re.search(r"Total: ([\d,]+)", text)
            if offered and ok and other:
                told_same += 1
                if int(other.group(1).replace(",", "")) != int(value or 0):
                    bad.append(("find_records says another number", *at, value, other.group(0)))
    assert not bad, bad[:12]
    # Not green because nothing was asked.
    assert states == len(AGENTS) * len(PICKS) * len(CONNECTIONS) * 4 and told_same > 300 and counted > 150, (states, told_same, counted)


ODD: dict[str, dict[str, Any]] = {
    "says nothing": {}, "the word for none, though it says it has knowledge": {"filters": {"apps": [], "kb": ["NO_KB_SELECTED"]}},
    "the word for none among the apps": {"filters": {"apps": ["NO_KB_SELECTED"], "kb": []}}, "filters is None": {"filters": None},
    "empty bounds": {"filters": {"allowedApps": [], "allowedRecordGroups": [], "allowedRecords": []}}, "a bound that is None": {"filters": {"allowedApps": None}},
    "a strict scope alone": {"filters": {"strictScope": True}}, "an agent with sources and empty filters": {"agent_knowledge": [{"connectorId": A, "type": "Z"}], "filters": {}},
    "an agent with sources, all taken out": {"agent_knowledge": [{"connectorId": A, "type": "Z"}], "filters": {"apps": [], "kb": ["NO_KB_SELECTED"]}},
    "blank ids": {"filters": {"apps": ["", " "], "kb": [""]}}, "an agent's blank id": {"agent_knowledge": [{"connectorId": " ", "type": "Z"}], "filters": {}},
    "an agent's id that is a number": {"agent_knowledge": [{"connectorId": 7, "type": "KB"}], "filters": {}},
    "a key nobody knows": {"filters": {"onlyThese": ["c-team"]}}, "an attached file": {"filters": {"apps": [], "kb": ["v-attached"]}, "attachment_record_ids": ["v-attached"]},
}


@pytest.mark.parametrize("name", ODD)
async def test_a_state_put_together_by_hand(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """States no route writes: a run is refused, or counts what ``find_records`` counts."""
    with in_run.offering(monkeypatch):
        store = in_run.Store(WORLD)
        context = in_run.chat(store)
        context.tool_state |= ODD[name]
        try:
            await Viewer.of_run(context.tool_state)
            refused = False
        except NoSource:
            refused = True
        got = await tools.PreviewTool(context).execute(definition=dashboard())
        ok, text = await execute_find_records(context.tool_state, where=[TICKETS])
    assert refused == (not got.success)
    total = re.search(r"Total: ([\d,]+)", text)
    if got.success and ok and total:
        assert int(got.data["tiles"][0].get("value") or 0) == int(total.group(1).replace(",", ""))


async def test_the_offer_goes_when_the_source_goes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The call asks again: a turn whose state changed after the tools were handed out counts nothing."""
    with in_run.offering(monkeypatch):
        context = in_run.chat(in_run.Store(WORLD), filters={"kb": [K]})
        registry = ToolRegistry()
        assert await tools.register_dashboard_tools(registry, context)
        for name in (tools.PREVIEW_TOOL, tools.PROPOSE_TOOL):
            context.tool_state["has_knowledge"] = False
            got = await registry.resolve_by_name(name).execute(definition=dashboard())
            assert not got.success and got.data is None
        assert context.event_sink.frames == []


async def test_a_chat_handed_over_counts_as_its_new_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each may read another number of its tickets, so a count as whoever had the chat before is another number."""
    mine = dict(zip(w.ASKERS, (3, 5, 9), strict=True))
    world = [r for asker, many in mine.items() for r in tickets(f"of-{asker}", many, direct=frozenset({asker}))]
    store, counted = in_run.Store(world), {}
    with in_run.offering(monkeypatch):
        for asker in (*w.ASKERS, w.ASKERS[0]):
            got = await tools.PreviewTool(_context(store, asker, {"apps": [], "kb": [K]}, [])).execute(definition=dashboard())
            assert got.success, got.error
            counted[asker] = got.data["tiles"][0].get("value")
            assert counted[asker] == sum(w.readable(r, asker) for r in world), asker
    assert counted == mine
