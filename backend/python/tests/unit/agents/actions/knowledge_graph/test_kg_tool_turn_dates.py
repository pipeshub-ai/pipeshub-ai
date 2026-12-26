"""The turn's dates hold the knowledge-graph tools that list records: navigate, list_files, find_records_by_person,
find_records_by_entity, find_records_by_value and the search_by_entities header.

The dates come from the turn's state only (``TURN_TIME_RANGE_STATE_KEY``), never from a tool's arguments, and reach the
store's own query: the listing service's ``created_at``/``updated_at``, the candidate query's ``time_range`` and the
value matcher's ``time_range``. A tool's own date bounds narrow inside them and cannot widen them. An undated turn
makes exactly the calls it made before. An empty or short dated answer says that only the dates were looked at.

The fakes bound their candidates by the time range as the stores do (``dated_scope.row_in_time_range``, the rule each
store's date filter follows); the stores themselves are tested in ``tests/integration/graph_db``.
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.navigator import (
    GraphNavigator,
    ListingFailedError,
)
from app.agents.actions.knowledge_graph.ops import (
    entity_filters,
    entity_records,
    entity_search,
    people,
    values,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.listing import execute_list_files
from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.agents.actions.knowledge_graph.ops.scope import KnowledgeScope
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.turn_filters import (
    TURN_DATES_NOTE,
    TURN_TIME_RANGE_STATE_KEY,
    window_cursor,
)
from app.services.graph_db.common.utils import KH_DATES_RECORDS_ONLY as RECORDS_ONLY
from app.services.graph_db.common.utils import EntityCandidateRows
from app.services.graph_db.dated_scope import DatedRow, row_in_time_range
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.record_access import InMemoryRecordAccess
from tests.unit.agents.actions.knowledge_graph.policy_fakes import full_mode
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph

pytestmark = pytest.mark.asyncio

JIRA = "jira-1"
DAY = 86_400_000
# The turn: records created in [D10, D20].
D10, D15, D20, D30 = 10 * DAY, 15 * DAY, 20 * DAY, 30 * DAY
TURN = {"source_created_after_ms": D10, "source_created_before_ms": D20}
CONTEXT = EntityAccessContext(
    org_id="org-1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira"},
)


def _w(cursor: str) -> str:
    """The cursor a tool prints for ``cursor`` in a turn held to ``TURN``."""
    return window_cursor(cursor, TURN)


PRIYA = {"id": "u-p", "fullName": "Priya Shah", "email": "priya@x.io"}


def _record(key: str, created: int) -> dict[str, Any]:
    return {"_key": key, "recordName": f"Ticket {key}", "recordType": "TICKET", "connectorId": JIRA,
            "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": created}


def _in_range(row: dict[str, Any], time_range: dict[str, Any] | None) -> bool:
    if not time_range:
        return True
    return row_in_time_range(DatedRow("v", row["_key"], row.get("sourceCreatedAtTimestamp"),
                                      row.get("sourceLastModifiedTimestamp")), time_range)


def _entity_state(candidates: dict[str, list[dict]], *, users: list[dict] = (), turn: dict | None = None,
                  readable: tuple[str, ...] | None = None) -> dict:
    """Candidates by entity id, newest first; the build bounds them by the time range before the offset."""
    async def build(refs: list[dict], org: str, *, limit_per_entity: int, offset: int,
                    time_range: dict | None = None, **_: object) -> dict:
        out = {}
        for ref in refs:
            rows = candidates.get(ref["id"], candidates.get(ref["id"].split(":", 1)[-1], []))
            rows = [r for r in rows if _in_range(r, time_range)]
            out[(ref["type"], ref["id"])] = EntityCandidateRows(rows[offset:offset + limit_per_entity])
        return out

    every = tuple(r["_key"] for rows in candidates.values() for r in rows)
    graph = entity_graph(build, permitted=every if readable is None else readable)
    graph.find_users = AsyncMock(side_effect=lambda org, query, **_: [
        u for u in users if query.casefold() in (u["email"].casefold(), u["fullName"].casefold())
    ])
    graph.find_people = AsyncMock(return_value=[])
    state = {"org_id": "org-1", "user_id": "user-1", "user_email": "me@x.io", "graph_provider": graph}
    if turn is not None:
        state[TURN_TIME_RANGE_STATE_KEY] = turn
    return state


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fresh context per test: its access cache (``_resolved_access``) must not carry one test's reads into another.
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(side_effect=lambda *_a, **_k: replace(CONTEXT, _resolved_access={})))
    for module in (people, entity_records):
        monkeypatch.setattr(module, "resolve_frontend_url", AsyncMock(return_value=None))
        monkeypatch.setattr(module, "cite_listed_records", AsyncMock(return_value={}))


def _time_ranges(state: dict) -> list[dict | None]:
    return state["graph_provider"].fake.time_range_calls


PRIYAS = {"u-p": [_record("in1", D15), _record("old", D30 - 25 * DAY), _record("new", D30)]}


class TestFindRecordsByPerson:
    async def test_a_dated_turn_lists_only_the_records_inside_its_dates(self) -> None:
        state = _entity_state(PRIYAS, users=[PRIYA], turn=TURN)
        ok, text = await execute_find_records_by_person(state, "Priya Shah")
        assert ok and "record_id=in1" in text and "record_id=old" not in text and "record_id=new" not in text
        assert "That is all 1 readable" in text and TURN_DATES_NOTE in text
        # Every candidate query, the visibility probe's too, carried the turn's dates.
        assert _time_ranges(state) and all(tr == TURN for tr in _time_ranges(state))

    async def test_an_undated_turn_makes_the_calls_and_answer_it_made_before(self) -> None:
        state = _entity_state(PRIYAS, users=[PRIYA])
        ok, text = await execute_find_records_by_person(state, "Priya Shah")
        assert ok and all(f"record_id={k}" in text for k in ("in1", "old", "new")) and TURN_DATES_NOTE not in text
        assert _time_ranges(state) and all(tr is None for tr in _time_ranges(state))
        for call in state["graph_provider"].get_permitted_entity_records.call_args_list:
            assert "time_range" not in call.kwargs

    async def test_a_person_with_records_only_outside_the_dates_reads_as_no_match_with_the_dates_note(self) -> None:
        candidates = {"u-p": [_record("new", D30)]}
        dated = await execute_find_records_by_person(_entity_state(candidates, users=[PRIYA], turn=TURN), "Priya Shah")
        nobody = await execute_find_records_by_person(_entity_state({}, users=[], turn=TURN), "Priya Shah")
        # Not named: the reply is the one a name matching no one gets, and it says the dates held it.
        assert dated == nobody and TURN_DATES_NOTE in dated[1] and "priya@x.io" not in dated[1]

    async def test_a_dated_page_with_more_remaining_offers_the_rest(self) -> None:
        candidates = {"u-p": [_record("new", D30), _record("a", D15), _record("b", D10 + DAY)]}
        ok, text = await execute_find_records_by_person(
            _entity_state(candidates, users=[PRIYA], turn=TURN), "Priya Shah", limit=1,
        )
        assert ok and "record_id=a" in text and "record_id=new" not in text
        assert "More records may exist" in text and 'cursor="' in text and "No readable" not in text

    async def test_the_turns_dates_are_not_taken_from_the_tools_arguments(self) -> None:
        # The tool has no date parameter; an unknown keyword is refused before anything is read.
        with pytest.raises(TypeError):
            await execute_find_records_by_person(
                _entity_state(PRIYAS, users=[PRIYA]), "Priya Shah", created_after="1970-01-01",  # type: ignore[call-arg]
            )


TOPIC = {"t1": [_record("in1", D15), _record("in2", D10), _record("out", D30)]}


class TestFindRecordsByEntity:
    async def test_a_dated_turn_lists_and_counts_only_the_records_inside_its_dates(self) -> None:
        state = _entity_state(TOPIC, turn=TURN)
        ok, text = await execute_find_records_by_entity(state, "t1", entity_type="topic")
        assert ok and "record_id=in1" in text and "record_id=in2" in text and "record_id=out" not in text
        assert "2 shown of 2 readable record(s) in all" in text and TURN_DATES_NOTE in text
        assert all(tr == TURN for tr in _time_ranges(state))

    async def test_an_undated_turn_is_unchanged(self) -> None:
        state = _entity_state(TOPIC)
        ok, text = await execute_find_records_by_entity(state, "t1", entity_type="topic")
        assert ok and "record_id=out" in text and "3 shown of 3" in text and TURN_DATES_NOTE not in text
        assert all("time_range" not in c.kwargs for c in state["graph_provider"].get_permitted_entity_records.call_args_list)

    async def test_an_entity_with_records_only_outside_the_dates_reads_as_an_unknown_one(self) -> None:
        dated = await execute_find_records_by_entity(_entity_state({"t1": [_record("out", D30)]}, turn=TURN), "t1",
                                                     entity_type="topic")
        unknown = await execute_find_records_by_entity(_entity_state({}, turn=TURN), "t-none", entity_type="topic")
        assert dated == unknown and TURN_DATES_NOTE in dated[1]

    async def test_a_dated_page_with_more_remaining_offers_the_rest(self) -> None:
        ok, text = await execute_find_records_by_entity(_entity_state(TOPIC, turn=TURN), "t1", entity_type="topic",
                                                        limit=1)
        assert ok and "More records may exist" in text and "1 shown of 2" in text


def _cursor_of(text: str) -> str:
    return text.split('cursor="', 1)[1].split('"', 1)[0]


OTHER_TURN = {"source_created_after_ms": D10 - DAY, "source_created_before_ms": D20}
MANY = {"u-p": [_record("a", D15), _record("b", D15 - DAY), _record("c", D10 + DAY)],
        "t1": [_record("a", D15), _record("b", D15 - DAY), _record("c", D10 + DAY)]}


async def _find(tool: str, state: dict, **kwargs: object) -> tuple[bool, str]:
    if tool == "person":
        return await execute_find_records_by_person(state, "Priya Shah", **kwargs)
    return await execute_find_records_by_entity(state, "t1", entity_type="topic", **kwargs)


@pytest.mark.parametrize("tool", ["person", "entity"])
class TestCursorsKeepTheirDates:
    """A person or entity cursor is an offset into the records of one window: in another it would skip some."""

    async def test_a_cursor_resumes_in_the_window_it_was_issued_for(self, tool: str) -> None:
        ok, first = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=TURN), limit=1)
        assert ok and "record_id=a" in first
        ok, text = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=TURN), limit=1, cursor=_cursor_of(first))
        assert ok and "record_id=b" in text and "record_id=a" not in text

    async def test_a_cursor_from_other_dates_is_refused(self, tool: str) -> None:
        _, first = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=OTHER_TURN), limit=1)
        ok, text = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=TURN), limit=1, cursor=_cursor_of(first))
        assert not ok and "other dates" in text and "record_id" not in text

    async def test_a_cursor_from_an_undated_turn_is_refused_in_a_dated_one_and_back(self, tool: str) -> None:
        _, undated = await _find(tool, _entity_state(MANY, users=[PRIYA]), limit=1)
        assert _cursor_of(undated).isdigit()        # an undated turn prints the cursor it printed before
        ok, text = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=TURN), limit=1, cursor=_cursor_of(undated))
        assert not ok and "other dates" in text
        _, dated = await _find(tool, _entity_state(MANY, users=[PRIYA], turn=TURN), limit=1)
        ok, text = await _find(tool, _entity_state(MANY, users=[PRIYA]), limit=1, cursor=_cursor_of(dated))
        assert not ok and "other dates" in text


class TestIsolation:
    async def test_a_record_the_user_cannot_read_inside_the_dates_never_appears(self) -> None:
        # "theirs" sits inside the dates but is not readable (another org's, or not shared): only "in1" is listed.
        candidates = {"t1": [_record("theirs", D15), _record("in1", D15)]}
        ok, text = await execute_find_records_by_entity(_entity_state(candidates, turn=TURN, readable=("in1",)), "t1",
                                                        entity_type="topic")
        assert ok and "record_id=in1" in text and "theirs" not in text and "1 shown of 1" in text

    async def test_an_id_with_no_readable_record_inside_the_dates_reads_as_unknown(self) -> None:
        candidates = {"t-foreign": [_record("theirs", D15)]}
        foreign = await execute_find_records_by_entity(_entity_state(candidates, turn=TURN, readable=()), "t-foreign",
                                                       entity_type="topic")
        unknown = await execute_find_records_by_entity(_entity_state({}, turn=TURN), "t-none", entity_type="topic")
        assert foreign == unknown and "theirs" not in foreign[1]

    async def test_the_query_is_asked_for_the_users_own_org_only(self) -> None:
        state = _entity_state(TOPIC, turn=TURN)
        state["org_id"] = "org-1"
        await execute_find_records_by_entity(state, "t1", entity_type="topic")
        calls = state["graph_provider"].get_permitted_entity_records.call_args_list
        assert calls and all((c.kwargs.get("org_id") or c.args[1]) == "org-1" for c in calls)


def _value_graph(rows: list[dict[str, Any]]) -> AsyncMock:
    """Hits come from a matcher that bounds them by ``time_range`` as the stores do."""
    graph = AsyncMock()

    async def records_for(org_id: str, entity_ids: object, query: object, **options: object) -> dict:
        tr = options.get("time_range")
        return {"hits": [{"recordId": r["_key"], "virtualRecordId": f"v-{r['_key']}", "connectorId": JIRA,
                          "recordType": "FILE", "sortTs": r["sourceLastModifiedTimestamp"]}
                         for r in rows if _in_range(r, tr)], "truncated": False}

    graph.get_records_for_named_entities = AsyncMock(side_effect=records_for)
    access = InMemoryRecordAccess().user("user-1", "org-1")
    for r in rows:
        access.record(r["_key"], "org-1", connectorId=JIRA)
        access.grant(r["_key"], user="user-1")
    access.serve(graph)
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, *_: [
        {**r, "recordType": "FILE"} for r in rows if r["_key"] in ids
    ])
    graph.get_named_entity_values_in_records = AsyncMock(return_value={})
    graph.get_named_entity_date_spans = AsyncMock(return_value={})
    return graph


class TestFindRecordsByValue:
    @pytest.fixture(autouse=True)
    def _values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(values, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        monkeypatch.setattr(values, "resolve_frontend_url", AsyncMock(return_value=None))
        monkeypatch.setattr(values, "cite_listed_records", AsyncMock(return_value={}))

    ROWS = [_record("in1", D15), _record("out", D30)]

    def _state(self, turn: dict | None = None) -> dict:
        state = {"graph_provider": _value_graph(self.ROWS), "org_id": "org-1", "user_id": "user-1",
                 "config_service": object()}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        return state

    async def test_a_dated_turn_lists_only_the_matched_records_inside_its_dates(self) -> None:
        state = self._state(TURN)
        ok, text = await values.execute_find_records_by_value(state, amount_min=10, currency="USD")
        assert ok and "in1" in text and "record_id=out" not in text and "That is all 1." in text
        assert TURN_DATES_NOTE in text
        calls = state["graph_provider"].get_records_for_named_entities.call_args_list
        assert calls and all(c.kwargs.get("time_range") == TURN for c in calls)

    async def test_an_undated_turn_is_unchanged(self) -> None:
        state = self._state()
        ok, text = await values.execute_find_records_by_value(state, amount_min=10, currency="USD")
        assert ok and "record_id=out" in text and TURN_DATES_NOTE not in text
        assert all("time_range" not in c.kwargs for c in state["graph_provider"].get_records_for_named_entities.call_args_list)

    async def test_the_mention_dates_argument_is_not_the_record_window_and_cannot_widen_it(self) -> None:
        state = self._state(TURN)
        await values.execute_find_records_by_value(state, kinds=["date"], date_from="1970-01-01", date_to="2100-01-01")
        calls = state["graph_provider"].get_records_for_named_entities.call_args_list
        assert calls and all(c.kwargs.get("time_range") == TURN for c in calls)

    async def test_nothing_inside_the_dates_says_so(self) -> None:
        state = {**self._state(TURN), TURN_TIME_RANGE_STATE_KEY: {"source_created_after_ms": D30 + DAY}}
        ok, text = await values.execute_find_records_by_value(state, amount_min=10, currency="USD")
        assert ok and text.startswith(values.NO_MATCH_MSG) and TURN_DATES_NOTE in text


class TestSearchByEntities:
    async def test_the_header_reads_the_dated_records_and_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[EntityAccessContext] = []

        async def readable(graph: object, context: EntityAccessContext, results: object, *, match_all: bool) -> SimpleNamespace:
            seen.append(context)
            return SimpleNamespace(virtual_record_ids=[], per_name=[], record_ids=[], record_names={}, together={},
                                   note="")

        linking = SimpleNamespace(results=[], names={})
        monkeypatch.setattr(entity_search, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        monkeypatch.setattr(entity_search, "load_named_entity_config", AsyncMock(return_value=SimpleNamespace(link_aliases=False)))
        monkeypatch.setattr(entity_search, "build_linker", lambda *a, **k: SimpleNamespace(link=AsyncMock(return_value=linking)))
        monkeypatch.setattr(entity_search, "readable_records", readable)
        monkeypatch.setattr(entity_search, "render_preamble", lambda linking, scope, *, notes, **_: " | ".join(notes))
        monkeypatch.setattr(entity_search, "_nothing_to_search", lambda *a, **k: " nothing")
        monkeypatch.setattr(entity_search, "_log", lambda *a, **k: None)
        state = {"org_id": "org-1", "user_id": "user-1", "graph_provider": MagicMock(), TURN_TIME_RANGE_STATE_KEY: TURN}

        ok, text = await entity_search.execute_search_by_entities(state, mentions=[{"name": "Acme"}])
        assert ok and seen[0].time_range == TURN and text.count(TURN_DATES_NOTE) == 1

        seen.clear()
        del state[TURN_TIME_RANGE_STATE_KEY]
        ok, text = await entity_search.execute_search_by_entities(state, mentions=[{"name": "Acme"}])
        assert ok and seen[0].time_range is None and TURN_DATES_NOTE not in text


# ---- navigate --------------------------------------------------------------------------------------------------

def _nav_state(turn: dict | None = None) -> dict:
    gp = AsyncMock()
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.check_access = AsyncMock(side_effect=lambda _k, _o, node_ids=(), **_: AccessCheck(
        node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids)))
    gp.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value={"nodeType": "recordGroup", "name": "Space"})
    # The nodes these listings open (the space, its apps) are org-1's record groups: the date gate keeps them.
    gp.org_node_kinds = AsyncMock(side_effect=lambda org, ids: dict.fromkeys(ids, "recordGroups") if org == "org-1" else {})
    state = {"org_id": "org-1", "user_id": "user-1", "graph_provider": gp, "logger": MagicMock(),
             "agent_knowledge": [{"connectorId": "conn-jira", "type": "JIRA"}]}
    if turn is not None:
        state[TURN_TIME_RANGE_STATE_KEY] = turn
    return state


def _nav_item(node_id: str, name: str, node_type: str) -> SimpleNamespace:
    return SimpleNamespace(id=node_id, name=name, nodeType=node_type, subType="FILE", createdAt=1, updatedAt=1, webUrl=None,
                           indexingStatus="COMPLETED", connector="Jira", recordType="FILE", hasChildren=node_type == "app",
                           origin="CONNECTOR", sizeInBytes=1, mimeType="application/pdf", extension="pdf", parentId=None,
                           connectorId="conn-jira", author=None, lastModifiedBy=None)


def _hub(applied: object = None) -> MagicMock:
    resp = MagicMock(success=True, items=[], error=None, breadcrumbs=[], typed_records=None)
    resp.pagination = MagicMock(page=1, limit=50, totalItems=0, hasNext=False, hasPrev=False, totalCapped=False,
                                nextCursor=None, startIndex=0)
    resp.filters = SimpleNamespace(applied=applied)
    return resp


async def _navigate(state: dict, response: MagicMock | None = None, **kwargs: object) -> tuple[tuple, AsyncMock]:
    get_nodes = AsyncMock(return_value=response or _hub())
    with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=get_nodes), \
         patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService._belongs_to", new=AsyncMock(return_value=False)):
        out = await KnowledgeGraph(state=state).navigate(**kwargs)
    return out, get_nodes


class TestNavigate:
    async def test_a_dated_turn_bounds_the_listing_by_its_dates(self) -> None:
        (ok, text), get_nodes = await _navigate(_nav_state(TURN), node_id="space-1")
        assert get_nodes.call_args.kwargs["created_at"] == {"gte": D10, "lte": D20, RECORDS_ONLY: True}
        assert get_nodes.call_args.kwargs["updated_at"] is None
        assert ok and TURN_DATES_NOTE in text and "retry without time filters" not in text

    async def test_an_undated_turn_passes_only_the_calls_own_dates(self) -> None:
        _, plain = await _navigate(_nav_state(), node_id="space-1")
        assert plain.call_args.kwargs["created_at"] is None and plain.call_args.kwargs["updated_at"] is None
        (ok, text), own = await _navigate(_nav_state(), node_id="space-1", created_after="1970-01-12")
        assert own.call_args.kwargs["created_at"] == {"gte": 11 * DAY, "lte": None}
        assert TURN_DATES_NOTE not in text and "retry without time filters" in text

    async def test_the_calls_own_narrower_bound_narrows_inside_the_turn(self) -> None:
        _, get_nodes = await _navigate(_nav_state(TURN), node_id="space-1", created_after="1970-01-16",
                                       modified_before="1970-01-31")
        assert get_nodes.call_args.kwargs["created_at"] == {"gte": D15, "lte": D20, RECORDS_ONLY: True}
        assert get_nodes.call_args.kwargs["updated_at"]["lte"] is not None
        assert get_nodes.call_args.kwargs["updated_at"][RECORDS_ONLY] is True

    async def test_the_calls_own_wider_bound_cannot_widen_the_turn(self) -> None:
        _, get_nodes = await _navigate(_nav_state(TURN), node_id="space-1", created_after="1970-01-02",
                                       created_before="1970-01-31")
        assert get_nodes.call_args.kwargs["created_at"] == {"gte": D10, "lte": D20, RECORDS_ONLY: True}

    async def test_the_root_listing_of_apps_is_not_held_to_the_turns_dates(self) -> None:
        _, get_nodes = await _navigate(_nav_state(TURN))
        assert get_nodes.call_args.kwargs["created_at"] is None

    async def test_a_cursor_issued_outside_the_turns_dates_is_refused(self) -> None:
        undated = SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None)
        (ok, text), _ = await _navigate(_nav_state(TURN), _hub(undated), node_id="space-1", cursor=_w("tok"))
        assert not ok and "Invalid cursor" in text
        inside = SimpleNamespace(connectorIds=["conn-jira"], createdAt={"gte": D10, "lte": D20}, updatedAt=None)
        (ok, _text), _ = await _navigate(_nav_state(TURN), _hub(inside), node_id="space-1", cursor=_w("tok"))
        assert ok

    async def test_a_root_cursor_from_an_undated_turn_is_refused(self) -> None:
        """navigate(cursor=X) at the root, depth 1: X was issued for navigate(depth=2) in an undated turn and resumes
        that listing of records, so the root's exemption from the dates must not let it through."""
        resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
        resp.items = [_nav_item("r-old", "Old report", "record")]
        (ok, text), get_nodes = await _navigate(_nav_state(TURN), resp, cursor=_w("tok"))
        assert get_nodes.call_args.kwargs["cursor"] == "tok"
        assert not ok and "Old report" not in text and "Invalid cursor" in text

    async def test_a_root_cursor_over_apps_alone_still_pages(self) -> None:
        resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
        resp.items = [_nav_item("conn-jira", "Jira", "app")]
        (ok, text), _ = await _navigate(_nav_state(TURN), resp, cursor=_w("tok"))
        assert ok and "Jira" in text

    async def test_a_long_root_list_of_apps_pages_to_its_end_and_an_undated_records_cursor_is_still_refused(self) -> None:
        applied = SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None)
        for page in range(1, 4):
            resp = _hub(applied)
            resp.items = [_nav_item("conn-jira", f"App {page}-{n}", "app") for n in range(3)]
            resp.pagination.hasNext, resp.pagination.nextCursor = page < 3, f"tok{page + 1}" if page < 3 else None
            (ok, text), get_nodes = await _navigate(_nav_state(TURN), resp, cursor=_w(f"tok{page}"))
            assert ok and f"App {page}-2" in text and get_nodes.call_args.kwargs["cursor"] == f"tok{page}"
        records = _hub(applied)
        records.items = [_nav_item("conn-jira", "App 4-0", "app"), _nav_item("r-old", "Old report", "record")]
        (ok, text), _ = await _navigate(_nav_state(TURN), records, cursor=_w("tok4"))
        assert not ok and "Old report" not in text and "Invalid cursor" in text


async def test_the_navigator_refuses_a_cursor_wider_than_the_dates() -> None:
    nav = GraphNavigator(graph_provider=AsyncMock(), user_id="u1", user_key="uk", org_id="o1")
    nav._graph.get_knowledge_hub_node_access = AsyncMock(return_value={"nodeType": "recordGroup", "name": "S"})
    wider = SimpleNamespace(connectorIds=None, createdAt={"gte": D10 - DAY, "lte": D20}, updatedAt=None)
    with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
               new=AsyncMock(return_value=_hub(wider))), \
         patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService._belongs_to", new=AsyncMock(return_value=False)), \
         pytest.raises(ListingFailedError):
        await nav.navigate(node_id="space-1", cursor="tok", cursor_dates=({"gte": D10, "lte": D20}, None))


# ---- list_files ------------------------------------------------------------------------------------------------

def _listing(applied: object = None, items: int = 1) -> SimpleNamespace:
    rows = [SimpleNamespace(nodeType=SimpleNamespace(value="record"), id=f"r{i}", name=f"Report {i}", webUrl=None)
            for i in range(items)]
    return SimpleNamespace(success=True, error=None, total=None, items=rows,
                           pagination=SimpleNamespace(hasNext=False, nextCursor=None),
                           filters=SimpleNamespace(applied=applied or SimpleNamespace(connectorIds=["app1"])))


async def _list(response: SimpleNamespace, turn: dict | None = None, **kwargs: object) -> tuple[bool, str, object]:
    service = AsyncMock()
    service.get_nodes = AsyncMock(return_value=response)
    state = {"graph_provider": AsyncMock(), "org_id": "o1", "user_id": "u1", "logger": logging.getLogger("t"),
             "config_service": MagicMock()}
    if turn is not None:
        state[TURN_TIME_RANGE_STATE_KEY] = turn
    with patch("app.agents.actions.knowledge_graph.ops.scope.resolve_scope", AsyncMock(
            return_value=KnowledgeScope(app_ids=("app1",), kb_ids=()))), \
         patch("app.agents.actions.knowledge_graph.ops.listing.KnowledgeHubService", return_value=service), \
         patch("app.modules.agents.qna.chat_state.remember_record_ids"), \
         patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
        ok, text = await execute_list_files(state, **kwargs)
    return ok, text, service.get_nodes.call_args


class TestListFiles:
    async def test_a_dated_turn_bounds_the_listing_by_its_dates(self) -> None:
        ok, text, call = await _list(_listing(items=0), TURN, source_ids=["app1"])
        assert call.kwargs["created_at"] == {"gte": D10, "lte": D20, RECORDS_ONLY: True} and "updated_at" not in call.kwargs
        assert ok and TURN_DATES_NOTE in text

    async def test_an_undated_turn_makes_the_call_it_made_before(self) -> None:
        ok, text, call = await _list(_listing(items=0), source_ids=["app1"])
        assert "created_at" not in call.kwargs and "updated_at" not in call.kwargs and TURN_DATES_NOTE not in text

    async def test_a_name_search_is_held_to_the_dates_too(self) -> None:
        _, _, call = await _list(_listing(), TURN, query="report")
        assert call.kwargs["created_at"] == {"gte": D10, "lte": D20, RECORDS_ONLY: True}

    async def test_the_root_listing_of_sources_is_not_held_to_the_dates(self) -> None:
        _, _, call = await _list(_listing(), TURN)
        assert call.kwargs["flattened"] is False and "created_at" not in call.kwargs

    async def test_a_cursor_issued_outside_the_turns_dates_is_refused(self) -> None:
        undated = SimpleNamespace(connectorIds=["app1"], createdAt=None, updatedAt=None)
        ok, text, _ = await _list(_listing(undated), TURN, source_ids=["app1"], cursor=_w("tok"))
        assert not ok and "Report" not in text
        inside = SimpleNamespace(connectorIds=["app1"], createdAt={"gte": D10, "lte": D20}, updatedAt=None)
        ok, text, _ = await _list(_listing(inside), TURN, source_ids=["app1"], cursor=_w("tok"))
        assert ok and "Report 0" in text

    async def test_a_root_cursor_from_an_undated_turn_is_refused(self) -> None:
        """list_files(cursor=X) alone in a dated turn computes a root listing (no query, no source), which the dates do
        not hold; X was issued for list_files(query=...) in an undated turn and resumes that listing of records."""
        undated = SimpleNamespace(connectorIds=["app1"], createdAt=None, updatedAt=None)
        ok, text, call = await _list(_listing(undated, items=2), TURN, cursor=_w("tok"))
        assert call.kwargs["cursor"] == "tok"
        assert not ok and "Report 0" not in text

    async def test_a_root_cursor_over_sources_alone_still_pages(self) -> None:
        sources = _listing(SimpleNamespace(connectorIds=["app1"], createdAt=None, updatedAt=None))
        sources.items = [SimpleNamespace(nodeType=SimpleNamespace(value="app"), id="app1", name="Drive", webUrl=None)]
        ok, text, _ = await _list(sources, TURN, cursor=_w("tok"))
        assert ok and "Drive" in text

    async def test_a_long_root_list_of_sources_pages_to_its_end_and_an_undated_records_cursor_is_still_refused(self) -> None:
        applied = SimpleNamespace(connectorIds=["app1"], createdAt=None, updatedAt=None)
        for page in range(1, 4):
            sources = _listing(applied)
            sources.items = [SimpleNamespace(nodeType=SimpleNamespace(value="app"), id="app1", name=f"Source {page}-{n}",
                                             webUrl=None) for n in range(3)]
            sources.pagination = SimpleNamespace(hasNext=page < 3, nextCursor=f"tok{page + 1}" if page < 3 else None)
            ok, text, call = await _list(sources, TURN, cursor=_w(f"tok{page}"))
            assert ok and f"Source {page}-2" in text and call.kwargs["cursor"] == f"tok{page}"
            assert (f'cursor="{_w(f"tok{page + 1}")}"' in text) == (page < 3)
        mixed = _listing(applied, items=1)
        mixed.items.append(SimpleNamespace(nodeType=SimpleNamespace(value="app"), id="app1", name="Source 4-0", webUrl=None))
        ok, text, _ = await _list(mixed, TURN, cursor=_w("tok4"))
        assert not ok and "Report 0" not in text


# ---- bulk_export (the same scoped listing as list_files) ---------------------------------------------------------

async def _export_call(turn: dict | None) -> object:
    from app.harness.knowledge.bulk_export import listing_pages_for

    service = AsyncMock()
    service.get_nodes = AsyncMock(return_value=_listing())
    state = {"graph_provider": AsyncMock(), "org_id": "o1", "user_id": "u1", "logger": logging.getLogger("t"),
             "config_service": MagicMock()}
    if turn is not None:
        state[TURN_TIME_RANGE_STATE_KEY] = turn
    with patch("app.agents.actions.knowledge_graph.ops.scope.resolve_scope", AsyncMock(
            return_value=KnowledgeScope(app_ids=("app1",), kb_ids=()))), \
         patch("app.agents.actions.knowledge_graph.ops.listing.KnowledgeHubService", return_value=service), \
         patch("app.harness.knowledge.bulk_export.export_row", side_effect=lambda item: item.id):
        pages = await listing_pages_for(state, MagicMock())({"source_ids": ["app1"]})
        page = await pages(None, 10)
    assert page.rows == ("r0",)
    return service.get_nodes.call_args


class TestBulkExport:
    async def test_an_undated_turn_exports_with_the_call_it_made_before(self) -> None:
        call = await _export_call(None)
        assert "created_at" not in call.kwargs and "updated_at" not in call.kwargs
        assert call.kwargs["flattened"] is True and call.kwargs["node_types"] == ["record"]

    async def test_a_dated_turn_exports_only_records_inside_its_dates(self) -> None:
        call = await _export_call(TURN)
        assert call.kwargs["created_at"] == {"gte": D10, "lte": D20, RECORDS_ONLY: True}


# ---- the other entity readers, value cursors, selections and notes ---------------------------------------------

def _scoped_record(key: str, created: int) -> dict[str, Any]:
    return {**_record(key, created), "virtualRecordId": f"v-{key}"}


class TestEntityScopeOfSearchAndTimeline:
    """``search(entity_ids=...)`` and the timeline search list the entity's records once and search only those: under
    the turn's dates its newest records outside them must not fill that list before the ones inside."""

    async def test_a_dated_turn_scopes_to_the_records_inside_its_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entity_records, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        rows = {"t1": [_scoped_record("new", D30), _scoped_record("in1", D15)]}
        state = _entity_state(rows, turn=TURN)
        scope = await entity_records.resolve_entity_virtual_ids(state, [("t1", "topic")])
        assert scope.virtual_ids == ["v-in1"]
        assert _time_ranges(state) and all(tr == TURN for tr in _time_ranges(state))

    async def test_an_undated_turn_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entity_records, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        state = _entity_state({"t1": [_scoped_record("new", D30), _scoped_record("in1", D15)]})
        scope = await entity_records.resolve_entity_virtual_ids(state, [("t1", "topic")])
        assert scope.virtual_ids == ["v-new", "v-in1"]
        assert all("time_range" not in c.kwargs for c in state["graph_provider"].get_permitted_entity_records.call_args_list)


class TestSearchEntities:
    async def _run(self, monkeypatch: pytest.MonkeyPatch, turn: dict | None) -> tuple[EntityAccessContext, dict]:
        from app.agents.actions.knowledge_graph.ops import entity_discovery

        seen: list[EntityAccessContext] = []

        async def search(_store: object, _graph: object, context: EntityAccessContext, _query: str, **_: object) -> list:
            seen.append(context)
            return []

        monkeypatch.setattr(entity_discovery, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        monkeypatch.setattr(entity_discovery, "search_entities_for_user", search)
        state = {"org_id": "org-1", "user_id": "user-1", "graph_provider": MagicMock(), "entity_vector_store": MagicMock()}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        ok, text = await entity_discovery.execute_search_entities(state, "Acme")
        assert ok
        import json
        return seen[0], json.loads(text)

    async def test_a_dated_turn_reads_hits_and_previews_inside_its_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context, payload = await self._run(monkeypatch, TURN)
        assert context.time_range == TURN and payload["datesNote"] == TURN_DATES_NOTE

    async def test_an_undated_turn_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context, payload = await self._run(monkeypatch, None)
        assert context.time_range is None and "datesNote" not in payload


class TestCoMentions:
    async def _run(self, monkeypatch: pytest.MonkeyPatch, turn: dict | None) -> tuple[EntityAccessContext, str]:
        from app.agents.actions.knowledge_graph.ops import co_mentions

        seen: list[EntityAccessContext] = []

        async def fill(_graph: object, context: EntityAccessContext, *_: object) -> None:
            seen.append(context)

        monkeypatch.setattr(co_mentions, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        monkeypatch.setattr(co_mentions, "_fill_readable", fill)
        graph = MagicMock()
        graph.resolve_named_entity_redirects = AsyncMock(return_value={})
        state = {"org_id": "org-1", "user_id": "user-1", "graph_provider": graph}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        ok, text = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=["ne-1"])
        assert ok
        return seen[0], text

    async def test_a_dated_turn_reads_the_records_inside_its_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.actions.knowledge_graph.ops.co_mentions import NO_RECORDS_MSG

        context, text = await self._run(monkeypatch, TURN)
        assert context.time_range == TURN and text == f"{NO_RECORDS_MSG} {TURN_DATES_NOTE}"

    async def test_an_undated_turn_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.actions.knowledge_graph.ops.co_mentions import NO_RECORDS_MSG

        context, text = await self._run(monkeypatch, None)
        assert context.time_range is None and text == NO_RECORDS_MSG


class TestValueCursorsKeepTheirDates:
    """A value cursor is a place in one window's hits: in another it would skip the hits that sort before it."""

    ROWS = [_record("a", D15), _record("b", D15 - DAY), _record("out", D30)]

    @pytest.fixture(autouse=True)
    def _values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(values, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
        monkeypatch.setattr(values, "resolve_frontend_url", AsyncMock(return_value=None))
        monkeypatch.setattr(values, "cite_listed_records", AsyncMock(return_value={}))

    def _state(self, turn: dict | None) -> dict:
        state = {"graph_provider": _value_graph(self.ROWS), "org_id": "org-1", "user_id": "user-1",
                 "config_service": object()}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        return state

    async def _page(self, turn: dict | None, cursor: str | None = None) -> tuple[bool, str]:
        return await values.execute_find_records_by_value(self._state(turn), amount_min=10, currency="USD", limit=1,
                                                          cursor=cursor)

    async def test_a_dated_cursor_resumes_in_its_window(self) -> None:
        ok, first = await self._page(TURN)
        assert ok and "record_id=a" in first
        ok, text = await self._page(TURN, _cursor_of(first))
        assert ok and "record_id=b" in text and "record_id=a" not in text

    async def test_a_cursor_from_an_undated_turn_is_refused_in_a_dated_one_and_back(self) -> None:
        _, undated = await self._page(None)
        assert "~" not in _cursor_of(undated)       # an undated turn prints the cursor it printed before
        ok, text = await self._page(TURN, _cursor_of(undated))
        assert not ok and "other dates" in text and "record_id" not in text
        _, dated = await self._page(TURN)
        ok, text = await self._page(None, _cursor_of(dated))
        assert not ok and "other dates" in text

    async def test_a_cursor_from_other_dates_is_refused(self) -> None:
        _, other = await self._page(OTHER_TURN)
        ok, text = await self._page(TURN, _cursor_of(other))
        assert not ok and "other dates" in text

    async def test_a_name_that_links_to_nothing_says_the_dates_held_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        unlinked = AsyncMock(return_value=([], f"{values._UNLINKED_PREFIX}- Acme: no match.", ""))
        monkeypatch.setattr(values, "_link_name", unlinked)
        ok, text = await values.execute_find_records_by_value(self._state(TURN), name="Acme")
        assert not ok and text.endswith(TURN_DATES_NOTE)
        ok, text = await values.execute_find_records_by_value(self._state(None), name="Acme")
        assert not ok and TURN_DATES_NOTE not in text
        monkeypatch.setattr(values, "_link_name", AsyncMock(return_value=([], values.NAME_TOO_SLOW_MSG, "")))
        ok, text = await values.execute_find_records_by_value(self._state(TURN), name="Acme")
        assert not ok and text == values.NAME_TOO_SLOW_MSG


    async def test_a_bad_cursor_on_an_undated_turn_is_refused_before_anything_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """As on main: the cursor is read first, so a bad one gets the cursor error and loads no access context."""
        load = AsyncMock(side_effect=AssertionError("loaded the access context"))
        monkeypatch.setattr(values, "load_entity_access_context", load)
        ok, text = await self._page(None, "not-a-cursor")
        assert not ok and "cursor" in text.lower() and "LOOKUP" not in text.upper()
        load.assert_not_awaited()
        state = self._state(TURN)
        ok, text = await values.execute_find_records_by_value(state, amount_min=10, currency="USD", limit=1, cursor="0~0123456789")
        assert not ok and "other dates" in text
        load.assert_not_awaited()


class TestCursorTags:
    def test_a_json_cursor_holding_a_tilde_is_kept_on_an_undated_turn(self) -> None:
        cursor = '{"offset":1,"label":"~"}'
        assert entity_filters.undated_cursor(cursor, CONTEXT) == cursor
        assert entity_filters.offset_of(cursor) == cursor

    def test_an_untagged_cursor_is_passed_on_as_given_on_an_undated_turn(self) -> None:
        assert entity_filters.undated_cursor(" ", CONTEXT) == " "

    async def test_a_blank_cursor_is_still_refused_on_an_undated_turn(self) -> None:
        ok, text = await execute_find_records_by_entity(_entity_state(TOPIC), "t1", entity_type="topic", cursor=" ")
        assert not ok and "cursor" in text.lower()

    def test_a_tag_is_taken_only_from_the_end(self) -> None:
        ctx = replace(CONTEXT, time_range=TURN)
        printed = entity_filters.dated_cursor('{"offset":1,"label":"~"}', ctx)
        assert entity_filters.undated_cursor(printed, ctx) == '{"offset":1,"label":"~"}'


class TestSelectedRecords:
    """A selection's records are records: under the turn's dates one outside them is not listed; a selected container
    is listed whatever its own dates."""

    async def _list(self, monkeypatch: pytest.MonkeyPatch, turn: dict | None) -> str | None:
        from app.agents.actions.knowledge_graph.ops import scope as scope_mod
        from app.agents.actions.knowledge_graph.ops import turn_people
        from app.modules.retrieval import selection_scope
        from app.modules.retrieval.selection_scope import NamedNode

        nodes = [
            NamedNode("recordGroups", "rg-1", {"groupName": "Old space", "createdAtTimestamp": 1}),
            NamedNode("records", "r-in", {"recordName": "Inside", "sourceCreatedAtTimestamp": D15}),
            NamedNode("records", "r-out", {"recordName": "Outside", "sourceCreatedAtTimestamp": D30}),
        ]
        monkeypatch.setattr(selection_scope, "resolve_user_key", AsyncMock(return_value="uk"))
        monkeypatch.setattr(selection_scope, "resolve_request_scopes", AsyncMock(return_value=(None, [])))
        monkeypatch.setattr(selection_scope, "readable_named_nodes", AsyncMock(return_value=nodes))
        monkeypatch.setattr(turn_people, "ids_by_turn_people", AsyncMock(return_value=None))
        state = {"org_id": "org-1", "user_id": "user-1",
                 "filters": {"recordGroups": ["rg-1"], "records": ["r-in", "r-out"]}}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        with patch("app.modules.agents.privacy.ledger.note_named"):
            return await scope_mod.list_selected_nodes(state, MagicMock(), "user-1", "org-1")

    async def test_a_dated_turn_leaves_out_a_selected_record_outside_its_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        text = await self._list(monkeypatch, TURN)
        assert text and "id=rg-1" in text and "id=r-in" in text and "id=r-out" not in text and TURN_DATES_NOTE in text

    async def test_an_undated_turn_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        text = await self._list(monkeypatch, None)
        assert text and "id=r-out" in text and TURN_DATES_NOTE not in text


class TestListingNotes:
    async def test_a_failed_dated_listing_does_not_say_the_dates_were_looked_at(self) -> None:
        failed = _listing(items=0)
        failed.success, failed.error = False, "Failed to browse knowledge files"
        ok, text, _ = await _list(failed, TURN, source_ids=["app1"])
        assert TURN_DATES_NOTE not in text

    async def test_a_preparing_dated_listing_does_not_say_the_dates_were_looked_at(self) -> None:
        preparing = _listing(items=0)
        preparing.preparing = True
        _, text, _ = await _list(preparing, TURN, source_ids=["app1"])
        assert TURN_DATES_NOTE not in text


async def test_a_root_cursor_whose_last_page_is_empty_is_not_refused() -> None:
    resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
    resp.items = []
    (ok, text), _ = await _navigate(_nav_state(TURN), resp, cursor=_w("tok"))
    assert ok and "Invalid cursor" not in text


async def test_an_empty_page_below_the_root_from_an_undated_cursor_is_still_refused() -> None:
    resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
    (ok, text), _ = await _navigate(_nav_state(TURN), resp, node_id="space-1", cursor=_w("tok"))
    assert not ok and "Invalid cursor" in text


async def test_an_empty_root_page_that_offers_more_is_still_refused() -> None:
    resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
    resp.pagination.hasNext, resp.pagination.nextCursor = True, "tok2"
    (ok, text), _ = await _navigate(_nav_state(TURN), resp, cursor=_w("tok"))
    assert not ok and "Invalid cursor" in text


async def test_a_root_list_files_cursor_whose_last_page_is_empty_is_not_refused() -> None:
    empty = _listing(SimpleNamespace(connectorIds=["app1"], createdAt=None, updatedAt=None), items=0)
    ok, text, _ = await _list(empty, TURN, cursor=_w("tok"))
    assert ok and "Invalid cursor" not in text
    ok, _text, _ = await _list(empty, TURN, source_ids=["app1"], cursor=_w("tok"))
    assert not ok


# ---- listing cursors name their window ---------------------------------------------------------------------------

FEB = {"source_created_after_ms": D15, "source_created_before_ms": D20}


class TestListingCursorsNameTheirWindow:
    """A navigate or list_files cursor resumes the listing it was printed for: one printed under narrower dates would
    page only those inside a wider turn, so it names its window and another window's is refused before anything is
    read."""

    async def test_navigate_prints_a_cursor_naming_the_turns_dates(self) -> None:
        resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt={"gte": D10, "lte": D20}, updatedAt=None))
        resp.items = [_nav_item("r1", "Report", "record")]
        resp.pagination.hasNext, resp.pagination.nextCursor = True, "tok2"
        (ok, text), _ = await _navigate(_nav_state(TURN), resp, node_id="space-1")
        assert ok and f'cursor="{_w("tok2")}"' in text

    async def test_navigate_refuses_a_cursor_from_narrower_dates_before_reading(self) -> None:
        inside = SimpleNamespace(connectorIds=["conn-jira"], createdAt={"gte": D15, "lte": D20}, updatedAt=None)
        (ok, text), get_nodes = await _navigate(_nav_state(TURN), _hub(inside), node_id="space-1",
                                                cursor=window_cursor("tok", FEB))
        assert not ok and "other dates" in text and not get_nodes.await_count

    async def test_navigate_refuses_an_untagged_cursor_in_a_dated_turn(self) -> None:
        (ok, text), get_nodes = await _navigate(_nav_state(TURN), node_id="space-1", cursor="tok")
        assert not ok and "other dates" in text and not get_nodes.await_count

    async def test_navigate_in_an_undated_turn_is_unchanged(self) -> None:
        resp = _hub(SimpleNamespace(connectorIds=["conn-jira"], createdAt=None, updatedAt=None))
        resp.items = [_nav_item("r1", "Report", "record")]
        resp.pagination.hasNext, resp.pagination.nextCursor = True, "tok2"
        (ok, text), get_nodes = await _navigate(_nav_state(), resp, node_id="space-1", cursor="tok")
        assert ok and 'cursor="tok2"' in text and get_nodes.call_args.kwargs["cursor"] == "tok"
        (ok, text), _ = await _navigate(_nav_state(), node_id="space-1", cursor=_w("tok"))
        assert not ok and "other dates" in text

    async def test_list_files_prints_and_checks_the_window(self) -> None:
        inside = SimpleNamespace(connectorIds=["app1"], createdAt={"gte": D10, "lte": D20}, updatedAt=None)
        more = _listing(inside, items=1)
        more.pagination = SimpleNamespace(hasNext=True, nextCursor="tok2")
        ok, text, call = await _list(more, TURN, source_ids=["app1"], cursor=_w("tok"))
        assert ok and call.kwargs["cursor"] == "tok" and f'cursor="{_w("tok2")}"' in text
        narrower = SimpleNamespace(connectorIds=["app1"], createdAt={"gte": D15, "lte": D20}, updatedAt=None)
        ok, text, call = await _list(_listing(narrower), TURN, source_ids=["app1"], cursor=window_cursor("tok", FEB))
        assert not ok and "other dates" in text and call is None

    async def test_list_files_in_an_undated_turn_is_unchanged(self) -> None:
        more = _listing(items=1)
        more.pagination = SimpleNamespace(hasNext=True, nextCursor="tok2")
        ok, text, call = await _list(more, source_ids=["app1"], cursor="tok")
        assert ok and call.kwargs["cursor"] == "tok" and 'cursor="tok2"' in text


class TestSelectedNodesUnderDates:
    async def _list(self, monkeypatch: pytest.MonkeyPatch, nodes: list, turn: dict | None, graph: object = None, **kwargs: object) -> str | None:
        from app.agents.actions.knowledge_graph.ops import scope as scope_mod
        from app.agents.actions.knowledge_graph.ops import turn_people
        from app.modules.retrieval import selection_scope

        monkeypatch.setattr(selection_scope, "resolve_user_key", AsyncMock(return_value="uk"))
        monkeypatch.setattr(selection_scope, "resolve_request_scopes", AsyncMock(return_value=(None, [])))
        monkeypatch.setattr(selection_scope, "readable_named_nodes", AsyncMock(return_value=nodes))
        monkeypatch.setattr(turn_people, "ids_by_turn_people", AsyncMock(return_value=None))
        state = {"org_id": "org-1", "user_id": "user-1", "filters": {"records": [n.id for n in nodes]}}
        if turn is not None:
            state[TURN_TIME_RANGE_STATE_KEY] = turn
        with patch("app.modules.agents.privacy.ledger.note_named"):
            return await scope_mod.list_selected_nodes(state, graph or MagicMock(), "user-1", "org-1", **kwargs)

    async def test_a_selected_folder_stays_whatever_its_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.retrieval.selection_scope import NamedNode

        nodes = [
            NamedNode("records", "f-old", {"recordName": "Old folder", "mimeType": "application/vnd.folder",
                                           "sourceCreatedAtTimestamp": D30}),
            NamedNode("records", "f-type", {"recordName": "Typed folder", "recordType": "FOLDER"}),
            NamedNode("records", "r-out", {"recordName": "Outside", "sourceCreatedAtTimestamp": D30}),
        ]
        text = await self._list(monkeypatch, nodes, TURN)
        assert text and "id=f-old" in text and "id=f-type" in text and "id=r-out" not in text

    async def test_a_selected_record_is_dated_by_the_listings_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.retrieval.selection_scope import NamedNode

        nodes = [
            # No source date: the listing dates it by when it was synced.
            NamedNode("records", "r-synced", {"recordName": "Synced", "createdAtTimestamp": D15}),
            # A collection item is dated by the file's own date first, as any record: added in range, dated out of it.
            NamedNode("records", "r-kb", {"recordName": "Added", "connectorName": "KB",
                                          "sourceCreatedAtTimestamp": D30, "createdAtTimestamp": D15}),
            # Added out of range, the file dated in range: kept.
            NamedNode("records", "r-kb-file-in", {"recordName": "File", "connectorName": "KB",
                                                  "sourceCreatedAtTimestamp": D15, "createdAtTimestamp": D30}),
            NamedNode("records", "r-none", {"recordName": "Undated"}),
        ]
        text = await self._list(monkeypatch, nodes, TURN)
        assert text and "id=r-synced" in text and "id=r-kb-file-in" in text
        assert not re.search(r"id=r-kb\b(?!-)", text) and "id=r-none" not in text

    async def test_on_postgresql_a_selected_record_is_dated_as_its_listing_dates_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PostgreSQL's listing dates every row by ``listing_ts`` (its own date first, a collection item too): the selection
        keeps and drops what a dated list_files on PostgreSQL keeps and drops."""
        from app.modules.retrieval.selection_scope import NamedNode
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        assert PostgresGraphProvider.kh_dates_non_numbers_as_zero is False
        graph = MagicMock()
        graph.kh_dates_non_numbers_as_zero = False
        nodes = [
            # File dated outside, added inside: the PostgreSQL listing drops it.
            NamedNode("records", "r-kb-out", {"recordName": "File old", "connectorName": "KB",
                                              "sourceCreatedAtTimestamp": D30, "createdAtTimestamp": D15}),
            # File dated inside, added outside: the PostgreSQL listing keeps it.
            NamedNode("records", "r-kb-in", {"recordName": "File new", "connectorName": "KB",
                                             "sourceCreatedAtTimestamp": D15, "createdAtTimestamp": D30}),
            NamedNode("records", "r-synced", {"recordName": "Synced", "createdAtTimestamp": D15}),
            # A date that is not a number is missing on PostgreSQL: no bound admits it.
            NamedNode("records", "r-text", {"recordName": "Text", "sourceCreatedAtTimestamp": True, "createdAtTimestamp": D15}),
        ]
        text = await self._list(monkeypatch, nodes, TURN, graph=graph)
        assert text and "id=r-kb-in" in text and "id=r-synced" in text
        assert "id=r-kb-out" not in text and "id=r-text" not in text
        # Neo4j and ArangoDB date a collection item the same way: by its own date first.
        text = await self._list(monkeypatch, nodes, TURN)
        assert text and "id=r-kb-in" in text and "id=r-kb-out" not in text

    async def test_a_missing_or_zero_date_reads_as_zero_as_in_the_listing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.retrieval.selection_scope import NamedNode

        nodes = [
            NamedNode("records", "r-none", {"recordName": "Undated"}),
            # A stored source date of 0 stays 0: the sync time does not replace it.
            NamedNode("records", "r-zero", {"recordName": "Zero", "sourceCreatedAtTimestamp": 0,
                                            "createdAtTimestamp": D15}),
        ]
        before_only = await self._list(monkeypatch, nodes, {"source_created_before_ms": D20})
        assert before_only and "id=r-none" in before_only and "id=r-zero" in before_only
        after_only = await self._list(monkeypatch, nodes, {"source_created_after_ms": D10})
        assert after_only and "id=r-none" not in after_only and "id=r-zero" not in after_only

    async def test_a_selection_cursor_names_the_turns_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.actions.knowledge_graph.ops.scope import _selection_cursor
        from app.modules.retrieval.selection_scope import NamedNode

        nodes = [NamedNode("records", f"r{i}", {"recordName": f"R{i}", "sourceCreatedAtTimestamp": D15}) for i in range(3)]
        dated = await self._list(monkeypatch, nodes, TURN, page_size=1)
        assert f'cursor="{_w(_selection_cursor(1))}"' in dated
        undated = await self._list(monkeypatch, nodes, None, page_size=1)
        assert f'cursor="{_selection_cursor(1)}"' in undated


async def test_a_dated_turn_holds_the_opened_records_links_to_its_dates() -> None:
    """The opened record's linked records are read inside the turn's dates (and the call's own within them), by the store
    before its cut. An undated turn reads them exactly as before, its own dates included."""
    def opened_record(turn: dict | None) -> dict:
        state = _nav_state(turn)
        state["graph_provider"].get_knowledge_hub_node_access = AsyncMock(return_value={"nodeType": "record", "name": "Doc"})
        state["graph_provider"].get_linked_records = AsyncMock(return_value=[])
        return state

    state = opened_record(TURN)
    await _navigate(state, node_id="rec-1")
    kwargs = state["graph_provider"].get_linked_records.call_args.kwargs
    assert kwargs["created_at"] == {"gte": D10, "lte": D20} and kwargs["updated_at"] is None
    state = opened_record(TURN)
    await _navigate(state, node_id="rec-1", modified_after="1970-01-12")
    kwargs = state["graph_provider"].get_linked_records.call_args.kwargs
    assert kwargs["created_at"] == {"gte": D10, "lte": D20} and kwargs["updated_at"] == {"gte": 11 * DAY}
    for own in ({}, {"created_after": "1970-01-12"}):
        state = opened_record(None)
        await _navigate(state, node_id="rec-1", **own)
        kwargs = state["graph_provider"].get_linked_records.call_args.kwargs
        assert "created_at" not in kwargs and "updated_at" not in kwargs, own


async def test_an_undated_navigation_with_its_own_dates_keeps_the_retry_hint_while_preparing() -> None:
    """As on main: a call's own dates that leave fewer than three rows get the retry hint on an undated turn, whether or
    not the listing is still being prepared. A dated turn gives its own note instead, and none while preparing."""
    for preparing in (True, False):
        resp = _hub()
        resp.preparing = preparing
        (ok, text), _ = await _navigate(_nav_state(), resp, node_id="space-1", created_after="1970-01-12")
        assert "retry without time filters" in text, (preparing, text)
    resp = _hub()
    resp.preparing = True
    (ok, text), _ = await _navigate(_nav_state(TURN), resp, node_id="space-1", created_after="1970-01-12")
    assert "retry without time filters" not in text and TURN_DATES_NOTE not in text


async def test_a_preparing_dated_navigation_does_not_say_the_dates_were_looked_at() -> None:
    resp = _hub()
    resp.preparing = True
    (ok, text), _ = await _navigate(_nav_state(TURN), resp, node_id="space-1")
    assert TURN_DATES_NOTE not in text
    done = _hub()
    done.preparing = False
    (ok, text), _ = await _navigate(_nav_state(TURN), done, node_id="space-1")
    assert ok and TURN_DATES_NOTE in text
