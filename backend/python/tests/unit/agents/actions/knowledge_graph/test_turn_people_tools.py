"""The turn's ``filters.people`` hold for every knowledge tool that returns records, not only for search.

A chat turn with an Author filter of Dominic must not cite a record Robert wrote and Dominic only edited, whichever
tool reached it: ``fetch_record``, ``search_entities``, ``find_records_by_entity``, ``navigate`` (without its own
``people``), ``list_files`` and ``lookup_record``. A filter naming nobody gives no records. A turn without people is
unchanged and asks the retrieval service nothing.

The tools run over the real entity listing and access check (``entity_access_fakes``); the retrieval service stands
in for the record-filter engine, admitting Dominic's record for a clause naming him and nothing for anyone else.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import (
    NavigationView,
    NodeRef,
    NodeRow,
    PaginationInfo,
)
from app.agents.actions.knowledge_graph.ops import (
    entity_discovery,
    entity_filters,
    entity_records,
    turn_people,
)
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    execute_search_entities,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    LOOKUP_FAILED_MSG,
    NO_ACCESSIBLE_RECORDS_MSG,
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.actions.knowledge_graph.ops.people_args import PeopleArgs
from app.agents.actions.knowledge_graph.ops.scope import (
    NODE_NOT_FOUND_MESSAGE,
    OUTSIDE_PEOPLE_FILTER_MESSAGE,
    ids_outside_scope,
    ids_within_scope,
    list_selected_nodes,
)
from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_scope
from app.agents.actions.knowledge_graph.views import render_navigation_view_with_ids
from app.core import org_context
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.allowed_scope import frozen_scope
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.selection_scope import NamedNode, SelectionScope
from app.services.graph_db.common.utils import EntityCandidateRows
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph

JIRA = "jira-1"
DOMINIC, ROBERT, NOBODY = "u-dom", "u-rob", "u-nobody"
# Dominic wrote r-dom. Robert wrote r-rob; Dominic only edited it last.
DOM_REC, ROB_REC = "r-dom", "r-rob"
VRID = {DOM_REC: "v-dom", ROB_REC: "v-rob"}
AUTHORED = {DOMINIC: {DOM_REC}, ROBERT: {ROB_REC}}
CONTEXT = EntityAccessContext(
    org_id="org-1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira"},
)


def _people(person: str) -> list[dict]:
    return [{"roles": ["author"], "ids": [person]}]


class FakeRecordFilter:
    """``allowed_scope`` as the record-filter engine answers a people filter: the records every clause's people
    wrote, decided per vrid; nothing matched is the engine's empty answer."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def allowed_scope(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.calls.append((args, kwargs))
        clauses = args[2]["people"]
        records = set(VRID)
        for clause in clauses:
            records &= {r for person in clause.get("ids", []) for r in AUTHORED.get(person, set())}
        if not records:
            return frozen_scope(early={"status": Status.EMPTY_RESPONSE.value, "message": "nothing"})
        checked = {VRID[r]: r for r in sorted(records)}
        return frozen_scope(checked=checked, accessible=checked, record_level=True, people_filtered=True)


def _filters(person: str | None) -> dict:
    return {"apps": [JIRA], "kb": [], **({"people": _people(person)} if person else {})}


def _row(key: str) -> dict:
    return {"_key": key, "recordName": f"Ticket {key}", "recordType": "TICKET", "connectorId": JIRA}


def _entity_state(person: str | None, candidates: dict[str, list[str]], **extra: Any) -> dict:  # noqa: ANN401
    async def build(refs: list[dict], org: str, *, limit_per_entity: int, offset: int, **_: object) -> dict:
        return {
            (ref["type"], ref["id"]): EntityCandidateRows(
                [_row(k) for k in candidates.get(ref["id"], [])][offset:offset + limit_per_entity],
            )
            for ref in refs
        }

    graph = entity_graph(build, permitted=(DOM_REC, ROB_REC))
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": graph, "apps": [JIRA], "kb": [],
        "filters": _filters(person), "retrieval_service": FakeRecordFilter(), **extra,
    }


# The direct people lookup for a record the scope misses, kept before ``_wiring`` stands it in for every test here.
_MATCHING_TURN_PEOPLE = turn_people._matching_turn_people


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=CONTEXT))
    # Every record here was indexed when the turn began, so the scope misses none (test_turn_filters_by_id covers one it misses).
    monkeypatch.setattr(turn_people, "_matching_turn_people", AsyncMock(return_value=set()))
    monkeypatch.setattr(entity_records, "resolve_frontend_url", AsyncMock(return_value=None))
    monkeypatch.setattr(entity_records, "cite_listed_records", AsyncMock(return_value={}))


# ---------------------------------------------------------------------------
# find_records_by_entity
# ---------------------------------------------------------------------------


class TestFindRecordsByEntity:
    async def _run(self, person: str | None) -> tuple[dict, str]:
        state = _entity_state(person, {"t1": [DOM_REC, ROB_REC]})
        ok, text = await execute_find_records_by_entity(state, "t1", entity_type="topic")
        assert ok, text
        return state, text

    async def test_a_turn_by_dominic_lists_only_his_records(self) -> None:
        _, text = await self._run(DOMINIC)
        assert DOM_REC in text
        assert ROB_REC not in text

    async def test_a_filter_naming_nobody_lists_nothing(self) -> None:
        _, text = await self._run(NOBODY)
        assert NO_ACCESSIBLE_RECORDS_MSG in text
        assert DOM_REC not in text and ROB_REC not in text

    async def test_a_turn_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, text = await self._run(None)
        assert DOM_REC in text and ROB_REC in text
        assert state["retrieval_service"].calls == []

    async def test_a_people_filter_that_cannot_be_checked_fails_not_widens(self) -> None:
        state = _entity_state(DOMINIC, {"t1": [DOM_REC, ROB_REC]})
        state["retrieval_service"] = None
        ok, text = await execute_find_records_by_entity(state, "t1", entity_type="topic")
        assert not ok
        assert text == LOOKUP_FAILED_MSG
        assert DOM_REC not in text and ROB_REC not in text


# ---------------------------------------------------------------------------
# search_entities
# ---------------------------------------------------------------------------


def _store(*hits: dict) -> MagicMock:
    store = MagicMock()

    async def _passes(query: str, org_id: str, passes: list, **_: object) -> list[list[dict]]:
        return [list(hits) for _ in passes]

    store.search_entities_passes = AsyncMock(side_effect=_passes)
    store.dense_similarities = AsyncMock(side_effect=lambda query, names: [0.9 for _ in names])
    return store


def _topic(entity_id: str) -> dict:
    return {"entityId": entity_id, "entityType": "topic", "name": entity_id, "score": 0.9}


class TestSearchEntities:
    async def _run(self, person: str | None) -> tuple[dict, list[str]]:
        state = _entity_state(
            person, {"t-dom": [DOM_REC], "t-rob": [ROB_REC]},
            entity_vector_store=_store(_topic("t-dom"), _topic("t-rob")),
        )
        with patch.object(entity_discovery, "_other_type_matches", AsyncMock(return_value=entity_discovery._OtherTypes())):
            ok, text = await execute_search_entities(state, "incident")
        assert ok, text
        payload = json.loads(text)
        return state, [r["entityId"] for r in payload["results"]]

    async def test_a_turn_by_dominic_finds_only_entities_on_his_records(self) -> None:
        _, found = await self._run(DOMINIC)
        assert found == ["t-dom"]

    async def test_a_filter_naming_nobody_finds_nothing(self) -> None:
        _, found = await self._run(NOBODY)
        assert found == []

    async def test_a_turn_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, found = await self._run(None)
        assert sorted(found) == ["t-dom", "t-rob"]
        assert state["retrieval_service"].calls == []


# ---------------------------------------------------------------------------
# fetch_record
# ---------------------------------------------------------------------------


class TestFetchRecord:
    async def _run(
        self, person: str | None, *, attached: list[str] = (), uploads: list[str] = (),
    ) -> tuple[Any, AsyncMock, dict]:
        fake_tool = MagicMock()

        async def _read(record_ids: list[str], reason: str) -> dict:
            return {"ok": True, "records": [{"id": r, "blocks": []} for r in record_ids], "not_available_ids": []}

        fake_tool.coroutine = AsyncMock(side_effect=_read)
        tool_state = {
            "org_id": "org-1", "user_id": "user-1", "filters": {"kb": [], **({"people": _people(person)} if person else {})},
            "retrieval_service": FakeRecordFilter(), "attachments": [{"recordId": r} for r in attached],
        }
        graph = AsyncMock()
        graph.check_access = AsyncMock(side_effect=_grant_asked)
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        # ``uploads`` are the ids the graph holds as this org's chat uploads.
        graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda _coll, _field, ids, **_: [
            {"id": r, "orgId": "org-1", "origin": "UPLOAD", "connectorId": "attachments_org-1"}
            if r in uploads else {"id": r, "orgId": "org-1", "origin": "CONNECTOR", "connectorId": JIRA}
            for r in ids
        ])
        graph.org_node_kinds = AsyncMock(side_effect=lambda org, ids: {r: "records" for r in ids if org == "org-1"})
        context = SimpleNamespace(
            model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=graph,
            full_records_fetched=set(), tool_state=tool_state, is_multimodal_llm=False, context_length=128_000,
            query="", retrieval_service=None,
        )
        with patch.dict(os.environ, {}, clear=False), patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.record_to_message_content",
            side_effect=lambda record, *a, **k: ([{"type": "text", "text": f"content of {record['id']}"}], MagicMock()),
        ), patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=[DOM_REC, ROB_REC],
            )
        return output, fake_tool.coroutine, tool_state

    async def test_a_turn_by_dominic_reads_only_his_record(self) -> None:
        output, read, _ = await self._run(DOMINIC)
        assert output.success
        assert read.await_args.kwargs["record_ids"] == [DOM_REC]
        assert f"content of {DOM_REC}" in str(output.data)
        assert f"content of {ROB_REC}" not in str(output.data)
        # A record the user can read that the turn's people leave out is said to be outside the filters.
        assert "outside the people filter" in str(output.data) and ROB_REC in str(output.data)
        assert "author" not in str(output.data).lower()

    async def test_a_filter_naming_nobody_reads_nothing(self) -> None:
        output, read, _ = await self._run(NOBODY)
        read.assert_not_awaited()
        assert "content of" not in str(output.data) + str(output.error)

    async def test_a_file_attached_to_the_conversation_is_read_whoever_wrote_it(self) -> None:
        output, read, _ = await self._run(DOMINIC, attached=[ROB_REC], uploads=[ROB_REC])
        assert read.await_args.kwargs["record_ids"] == [DOM_REC, ROB_REC]
        assert f"content of {ROB_REC}" in str(output.data)

    async def test_the_same_id_not_attached_is_refused(self) -> None:
        output, read, _ = await self._run(DOMINIC, attached=["other-file"], uploads=[ROB_REC, "other-file"])
        assert read.await_args.kwargs["record_ids"] == [DOM_REC]
        assert f"content of {ROB_REC}" not in str(output.data)

    async def test_an_attachment_naming_a_record_that_is_no_chat_upload_is_refused(self) -> None:
        output, read, _ = await self._run(DOMINIC, attached=[ROB_REC])
        assert read.await_args.kwargs["record_ids"] == [DOM_REC]
        assert f"content of {ROB_REC}" not in str(output.data)

    async def test_a_turn_without_people_is_unchanged_and_asks_nothing(self) -> None:
        output, read, state = await self._run(None)
        assert read.await_args.kwargs["record_ids"] == [DOM_REC, ROB_REC]
        assert f"content of {ROB_REC}" in str(output.data)
        assert state["retrieval_service"].calls == []


# ---------------------------------------------------------------------------
# navigate (no people argument), list_files, lookup_record
# ---------------------------------------------------------------------------


def _grant_asked(_user_key: str, _org_id: str, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
    ids = frozenset(i for i in (node_ids or ()) if i)
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


def _item(node_id: str, node_type: str = "record") -> MagicMock:
    item = MagicMock()
    item.id, item.name, item.nodeType = node_id, f"Name {node_id}", node_type
    item.recordType = "TICKET" if node_type == "record" else None
    item.recordGroupType = None
    item.connector = "JIRA"
    item.hasChildren = node_type != "record"
    item.indexingStatus = "COMPLETED"
    item.sizeInBytes = None
    item.webUrl = None
    item.createdAt = item.updatedAt = 0
    return item


def _hub(items: list[MagicMock]) -> MagicMock:
    resp = MagicMock()
    resp.success, resp.items, resp.error = True, items, None
    pag = MagicMock()
    pag.page, pag.limit, pag.totalItems = 1, 50, len(items)
    pag.hasNext = pag.hasPrev = pag.totalCapped = False
    pag.nextCursor = None
    resp.pagination = pag
    return resp


# The graph's record nodes: content records and one folder. Any other id (an app, a record group) is not a record.
RECORD_NODES = {
    DOM_REC: {"id": DOM_REC, "isFile": True, "mimeType": "text/plain"},
    ROB_REC: {"id": ROB_REC, "isFile": True, "mimeType": "text/plain"},
    "r-rob2": {"id": "r-rob2", "isFile": True, "mimeType": "text/plain"},
    "folder-1": {"id": "folder-1", "isFile": False},
}


def _record_rows(_collection: str, _field: str, ids: list[str], **_: object) -> list[dict]:
    return [RECORD_NODES[i] for i in ids if i in RECORD_NODES]


# org-1's apps and record groups (a knowledge base is a record group).
ORG_CONTAINERS = {JIRA: "apps", "rg-1": "recordGroups", "kb-1": "recordGroups"}


def _org_node_kinds(org_id: str, ids: list[str]) -> dict[str, str]:
    """``org_node_kinds`` as every store answers it: org-1's live records, then its record groups and apps."""
    kinds: dict[str, str] = {}
    for i in ids:
        row = RECORD_NODES.get(i)
        if row is not None and not row.get("isDeleted") and _ORG_OF.get(i, "org-1") == org_id:
            kinds[i] = "records"
        elif org_id == "org-1" and i in ORG_CONTAINERS:
            kinds[i] = ORG_CONTAINERS[i]
    return kinds


def _kg_state(person: str | None) -> dict:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(side_effect=_record_rows)
    graph.org_node_kinds = AsyncMock(side_effect=_org_node_kinds)
    graph.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    graph.check_access = AsyncMock(side_effect=_grant_asked)
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    graph.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    graph.get_knowledge_hub_node_access = AsyncMock(return_value=None)
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": graph, "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": JIRA, "type": "JIRA"}], "has_knowledge": True,
        "filters": {"kb": [], **({"people": _people(person)} if person else {})},
        "retrieval_service": FakeRecordFilter(),
    }


_LISTED = [_item("folder-1", "folder"), _item(DOM_REC), _item(ROB_REC)]


class TestNavigate:
    async def _run(self, person: str | None, items: list | None = None, **kwargs: Any) -> tuple[dict, bool, str]:  # noqa: ANN401
        state = _kg_state(person)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_hub(list(_LISTED if items is None else items))),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(**kwargs)
        return state, ok, text

    async def test_a_turn_by_dominic_lists_only_his_records_and_keeps_the_folders(self) -> None:
        _, ok, text = await self._run(DOMINIC)
        assert ok, text
        assert DOM_REC in text and "folder-1" in text
        assert ROB_REC not in text

    async def test_a_filter_naming_nobody_lists_no_record(self) -> None:
        _, ok, text = await self._run(NOBODY)
        assert ok, text
        assert DOM_REC not in text and ROB_REC not in text

    async def test_a_turn_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, ok, text = await self._run(None)
        assert ok and DOM_REC in text and ROB_REC in text
        assert state["retrieval_service"].calls == []

    async def test_the_tools_own_people_never_widen_past_the_turns(self) -> None:
        robert = PeopleArgs(clauses=[{"roles": ["author"], "ids": [ROBERT]}])
        with patch("app.agents.actions.knowledge_graph.ops.people_args.author_ids_for", AsyncMock(return_value=robert)):
            # The listing answers the tool's own people (Robert's record); the turn's Dominic still holds.
            _, ok, text = await self._run(
                DOMINIC, items=[_item(ROB_REC)], people=[{"person": "Robert", "roles": ["author"]}],
            )
        assert ok, text
        assert ROB_REC not in text

    async def test_opening_a_record_outside_the_turns_people_says_it_is_outside_the_filters(self) -> None:
        state = _kg_state(DOMINIC)
        view = NavigationView(
            current=NodeRef(id=ROB_REC, name="Runbook", node_type="record", sub_type="TICKET", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None, connector=None,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id=ROB_REC)
        assert (ok, text) == (True, OUTSIDE_PEOPLE_FILTER_MESSAGE)


class TestNavigateAndLookupTextKeepToThePeople:
    """The text of an opened record, its rows and a lookup match names no record the turn's people do not admit."""

    _BLOCK = "Record ID: r-dom\n* Status: Open\n* Linked Record ID: r-rob\n* [1] from records/r-rob2; product: Gadget"
    _SUMMARY = "Status: Open, Linked Record ID: r-rob"

    def _view(self) -> NavigationView:
        return NavigationView(
            current=NodeRef(id=DOM_REC, name="Deal", node_type="record", sub_type="TICKET", is_record=True),
            breadcrumbs=[], related=[], web_url=None, indexing_status=None, connector=None,
            rows=[NodeRow(id=DOM_REC, name="Deal row", node_type="record", sub_type="TICKET", is_record=True,
                          has_children=False, detail=None, context_summary=self._SUMMARY)],
            pagination=None, context_block=self._BLOCK,
        )

    async def _navigate(self, person: str | None) -> tuple[dict, str]:
        state = _kg_state(person)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
            new=AsyncMock(return_value=self._view()),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id=DOM_REC)
        assert ok, text
        return state, text

    async def _lookup(self, person: str | None) -> tuple[dict, str]:
        from app.agents.actions.knowledge_graph.models import LookupMatch, LookupResult

        state = _kg_state(person)
        match = LookupMatch(
            id=DOM_REC, name="Deal", record_type="TICKET", connector_name="Jira", web_url=None,
            indexing_status=None, identifier_used="DEAL-1", external_id="DEAL-1", context_block=self._BLOCK,
        )
        result = LookupResult(matches=[match], ambiguous=False, not_found_identifiers=[])
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver.resolve_many",
            new=AsyncMock(return_value=result),
        ):
            ok, text = await KnowledgeGraph(state=state).lookup_record(identifiers=["DEAL-1"])
        assert ok, text
        return state, text

    async def test_navigate_drops_the_names_outside_the_people(self) -> None:
        _, text = await self._navigate(DOMINIC)
        assert "* Status: Open" in text and "Status: Open" in text
        assert "r-rob" not in text and "r-rob2" not in text

    async def test_navigate_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, text = await self._navigate(None)
        assert "r-rob" in text and "r-rob2" in text
        assert state["retrieval_service"].calls == []

    async def test_lookup_drops_the_names_outside_the_people(self) -> None:
        _, text = await self._lookup(DOMINIC)
        assert "* Status: Open" in text
        assert "r-rob" not in text and "r-rob2" not in text

    async def test_lookup_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, text = await self._lookup(None)
        assert "r-rob" in text and "r-rob2" in text
        assert state["retrieval_service"].calls == []


class TestNavigateById:
    """A node outside the turn's people reads exactly as an id that does not exist, and a copy outside them is
    never named."""

    async def _open(self, person: str | None, node_id: str) -> tuple[bool, str]:
        state = _kg_state(person)
        state["graph_provider"].check_access = AsyncMock(side_effect=_grant_asked)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
            new=AsyncMock(side_effect=AssertionError("must be refused before the listing")),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id=node_id)

    async def test_a_record_outside_the_people_is_refused_before_listing(self) -> None:
        assert await self._open(DOMINIC, ROB_REC) == (True, OUTSIDE_PEOPLE_FILTER_MESSAGE)

    async def test_a_record_the_user_cannot_open_reads_as_not_found(self) -> None:
        state = _kg_state(DOMINIC)
        state["graph_provider"].check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset()))
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
            new=AsyncMock(side_effect=AssertionError("must be refused before the listing")),
        ):
            assert await KnowledgeGraph(state=state).navigate(node_id=ROB_REC) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_a_copy_found_by_key_outside_the_people_is_said_to_be_outside_and_not_named(self) -> None:
        state = _kg_state(DOMINIC)
        match = SimpleNamespace(id=ROB_REC, name="Robert's runbook", connector_name="Jira")
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver.resolve_many",
            new=AsyncMock(return_value=SimpleNamespace(matches=[match])),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id="OPS-12")
        # The person can open it, so the answer is the one a read by id gets; it still names nothing.
        assert (ok, text) == (True, OUTSIDE_PEOPLE_FILTER_MESSAGE)
        assert ROB_REC not in text and "runbook" not in text


class TestListFiles:
    async def _run(self, person: str | None) -> tuple[dict, bool, str]:
        state = _kg_state(person)
        with patch(
            "app.connectors.sources.localKB.handlers.knowledge_hub_service.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=SimpleNamespace(success=True, error=None, total=3, items=[
                SimpleNamespace(nodeType=SimpleNamespace(value=kind), id=node_id, name=f"Name {node_id}")
                for node_id, kind in (("folder-1", "folder"), (DOM_REC, "record"), (ROB_REC, "record"))
            ])),
        ):
            ok, text = await KnowledgeGraph(state=state).list_files()
        return state, ok, text

    async def test_a_turn_by_dominic_lists_only_his_files_and_keeps_the_folders(self) -> None:
        _, ok, text = await self._run(DOMINIC)
        assert ok, text
        assert DOM_REC in text and "folder-1" in text
        assert ROB_REC not in text

    async def test_a_filter_naming_nobody_lists_no_file(self) -> None:
        _, ok, text = await self._run(NOBODY)
        assert ok, text
        assert DOM_REC not in text and ROB_REC not in text

    async def test_a_turn_without_people_is_unchanged_and_asks_nothing(self) -> None:
        state, ok, text = await self._run(None)
        assert ok and DOM_REC in text and ROB_REC in text
        assert state["retrieval_service"].calls == []


class TestLookupRecord:
    async def test_the_resolver_is_held_to_the_turns_people(self) -> None:
        state = _kg_state(DOMINIC)
        inside = await ids_within_scope(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC])
        assert inside == {DOM_REC}

    async def test_a_filter_naming_nobody_resolves_nothing(self) -> None:
        state = _kg_state(NOBODY)
        assert await ids_within_scope(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC]) == set()

    async def test_without_people_it_is_the_turns_limit_alone(self) -> None:
        state = _kg_state(None)
        assert await ids_within_scope(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC]) == {
            DOM_REC, ROB_REC,
        }
        assert state["retrieval_service"].calls == []


# ---------------------------------------------------------------------------
# turn_people_scope
# ---------------------------------------------------------------------------


class TestTurnPeopleScope:
    async def test_it_asks_the_record_filter_engine_with_the_turns_people_and_identities(self) -> None:
        state = _kg_state(DOMINIC)
        state["user_info"] = {"userId": "user-1"}
        scope = await turn_people_scope(state)
        assert set(scope.records) == {DOM_REC}
        (args, kwargs), = state["retrieval_service"].calls
        assert args[0] == "user-1" and args[1] == "org-1"
        assert args[2]["people"] == _people(DOMINIC)
        assert kwargs["people_self_user_id"] == "user-1"

    async def test_it_is_read_once_per_turn(self) -> None:
        state = _kg_state(DOMINIC)
        await turn_people_scope(state)
        await turn_people_scope(state)
        assert len(state["retrieval_service"].calls) == 1

    async def test_without_people_it_is_none(self) -> None:
        state = _kg_state(None)
        assert await turn_people_scope(state) is None
        state["filters"]["people"] = []
        assert await turn_people_scope(state) is None
        assert state["retrieval_service"].calls == []

    @pytest.mark.parametrize("status", [
        Status.INVALID_FILTER.value, Status.SEARCH_TIMED_OUT.value, Status.PERMISSION_CHECK_UNAVAILABLE.value,
    ])
    async def test_any_other_early_answer_fails_closed(self, status: str) -> None:
        state = _kg_state(DOMINIC)
        state["retrieval_service"] = MagicMock()
        state["retrieval_service"].allowed_scope = AsyncMock(return_value=frozen_scope(early={"status": status}))
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people_scope(state)

    async def test_no_retrieval_service_fails_closed(self) -> None:
        state = _kg_state(DOMINIC)
        state["retrieval_service"] = None
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people_scope(state)


# ---------------------------------------------------------------------------
# The shared gate (ids_by_turn_people): every id-checking tool inherits it
# ---------------------------------------------------------------------------


class TestSharedGate:
    async def test_a_record_is_held_and_folders_and_non_records_pass(self) -> None:
        state = _kg_state(DOMINIC)
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [DOM_REC, ROB_REC, "folder-1", JIRA])
        assert held == {DOM_REC, "folder-1", JIRA}

    async def test_a_turn_without_people_asks_nothing(self) -> None:
        state = _kg_state(None)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [DOM_REC, ROB_REC]) is None
        state["graph_provider"].get_nodes_by_field_in.assert_not_awaited()
        assert state["retrieval_service"].calls == []

    async def test_a_node_kind_that_cannot_be_read_fails_closed(self) -> None:
        state = _kg_state(DOMINIC)
        state["graph_provider"].get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph down"))
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [DOM_REC, ROB_REC])

    async def test_a_scope_in_hand_holds_the_same_ids_as_the_turns(self) -> None:
        state = _kg_state(DOMINIC)
        people = turn_people.people_scope_of_checked({"v-dom": DOM_REC})
        held = await turn_people.ids_by_people_scope(
            people, None, state["graph_provider"], "org-1", [DOM_REC, ROB_REC, "folder-1", JIRA],
        )
        assert held == {DOM_REC, "folder-1", JIRA}

    async def test_no_scope_in_hand_holds_everything_and_asks_nothing(self) -> None:
        state = _kg_state(None)
        assert await turn_people.ids_by_people_scope(None, None, state["graph_provider"], "org-1", [ROB_REC]) is None
        state["graph_provider"].get_nodes_by_field_in.assert_not_awaited()

    async def test_a_scope_in_hand_fails_closed_when_the_node_kinds_cannot_be_read(self) -> None:
        state = _kg_state(DOMINIC)
        state["graph_provider"].get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph down"))
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_people_scope(
                turn_people.people_scope_of_checked({"v-dom": DOM_REC}), None, state["graph_provider"], "org-1", [ROB_REC],
            )

    async def test_ids_outside_scope_names_a_record_not_by_the_people(self) -> None:
        # A turn with people and no other limit: the check is asked, not skipped.
        state = _kg_state(DOMINIC)
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
        assert await ids_outside_scope(state, state["graph_provider"], "user-1", "org-1", [DOM_REC, ROB_REC]) == [
            ROB_REC,
        ]

    async def test_the_cached_scope_is_not_reused_for_another_org(self) -> None:
        state = _kg_state(DOMINIC)
        await turn_people_scope(state)
        state["org_id"] = "org-2"
        await turn_people_scope(state)
        assert [args[1] for args, _ in state["retrieval_service"].calls] == ["org-1", "org-2"]

    async def test_with_no_org_bound_the_scope_is_read_inside_the_runs_org(self) -> None:
        state = _kg_state(DOMINIC)
        bound: list[str | None] = []

        async def allowed_scope(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            bound.append(org_context.bound_org_id())
            return await FakeRecordFilter().allowed_scope(*args, **kwargs)

        state["retrieval_service"] = SimpleNamespace(allowed_scope=allowed_scope)
        assert org_context.bound_org_id() is None
        scope = await turn_people_scope(state)
        assert set(scope.records) == {DOM_REC}
        assert bound == ["org-1"]

    async def test_a_run_with_no_org_is_refused_not_unfiltered(self) -> None:
        state = _kg_state(DOMINIC)
        state["org_id"] = ""
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people_scope(state)
        # A lookup by id answers nothing rather than everything.
        with pytest.raises(PermissionVerificationUnavailableError):
            await ids_within_scope(state, state["graph_provider"], "ukey", "", [DOM_REC, ROB_REC])
        assert state["retrieval_service"].calls == []


# ---------------------------------------------------------------------------
# The turn's selection listed (list_selected_nodes)
# ---------------------------------------------------------------------------


class TestSelectedNodes:
    async def _run(self, person: str | None) -> str:
        state = _kg_state(person)
        state["filters"]["records"] = [DOM_REC, ROB_REC, "folder-1"]
        named = [
            NamedNode(key="records", id=DOM_REC, doc={"recordName": "Dom ticket"}),
            NamedNode(key="records", id=ROB_REC, doc={"recordName": "Rob ticket"}),
            NamedNode(key="records", id="folder-1", doc={"recordName": "Folder"}),
        ]
        with patch(
            "app.modules.retrieval.selection_scope.readable_named_nodes", AsyncMock(return_value=named),
        ), patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [])),
        ), patch("app.modules.retrieval.selection_scope.resolve_user_key", AsyncMock(return_value="ukey")):
            return await list_selected_nodes(state, state["graph_provider"], "user-1", "org-1") or ""

    async def test_a_selected_record_not_by_the_turns_people_is_not_listed(self) -> None:
        text = await self._run(DOMINIC)
        assert DOM_REC in text and "folder-1" in text
        assert ROB_REC not in text

    async def test_without_people_every_selected_node_is_listed(self) -> None:
        text = await self._run(None)
        assert DOM_REC in text and ROB_REC in text and "folder-1" in text

    async def test_the_prompt_names_the_selection_held_to_the_turns_people(self) -> None:
        """The hook that names the selection in the prompt gives the people check the request's own state."""
        from app.agent_loop_lib.hooks.middleware.context import AgentLifecycleContext
        from app.agents.agent_loop.hooks.selected_nodes import selected_nodes_prompt
        from app.modules.agents.privacy.ledger import NAMED_STATE_KEY

        state = _kg_state(DOMINIC)
        state["filters"]["records"] = [DOM_REC, ROB_REC]
        named = [
            NamedNode(key="records", id=DOM_REC, doc={"recordName": "Dom ticket"}),
            NamedNode(key="records", id=ROB_REC, doc={"recordName": "Rob ticket"}),
        ]
        context = SimpleNamespace(
            graph_provider=state["graph_provider"], filters=state["filters"], user_id="user-1", org_id="org-1",
            tool_state=state,
        )
        run_scope = SimpleNamespace(extra_prompt_sections={})
        went_on = AsyncMock()
        with patch(
            "app.modules.retrieval.selection_scope.readable_named_nodes", AsyncMock(return_value=named),
        ), patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [])),
        ), patch("app.modules.retrieval.selection_scope.resolve_user_key", AsyncMock(return_value="ukey")):
            await selected_nodes_prompt(context)(AgentLifecycleContext(scope=run_scope), went_on)
        went_on.assert_awaited_once()
        text = run_scope.extra_prompt_sections["selected_nodes"]
        assert DOM_REC in text and ROB_REC not in text
        assert state[NAMED_STATE_KEY] == {DOM_REC}
        # The people scope read here serves the turn's tools too.
        await turn_people_scope(state)
        assert len(state["retrieval_service"].calls) == 1

    async def test_only_the_returned_page_is_named_in_the_label(self) -> None:
        from app.modules.agents.privacy.ledger import NAMED_STATE_KEY

        state = _kg_state(None)
        state["filters"]["records"] = [DOM_REC, ROB_REC, "folder-1"]
        named = [
            NamedNode(key="records", id=DOM_REC, doc={"recordName": "Dom ticket"}),
            NamedNode(key="records", id=ROB_REC, doc={"recordName": "Rob ticket"}),
            NamedNode(key="records", id="folder-1", doc={"recordName": "Folder"}),
        ]
        with patch(
            "app.modules.retrieval.selection_scope.readable_named_nodes", AsyncMock(return_value=named),
        ), patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [])),
        ), patch("app.modules.retrieval.selection_scope.resolve_user_key", AsyncMock(return_value="ukey")):
            bad = await list_selected_nodes(state, state["graph_provider"], "user-1", "org-1", cursor="not-a-cursor")
            assert "not a page" in (bad or "")
            assert not state.get(NAMED_STATE_KEY)
            await list_selected_nodes(state, state["graph_provider"], "user-1", "org-1", page_size=2)
        assert set(state[NAMED_STATE_KEY]) >= {DOM_REC, ROB_REC}
        assert "folder-1" not in state[NAMED_STATE_KEY]


    async def test_a_saved_agents_files_listed_at_the_root_are_held_to_the_people(self) -> None:
        """A saved agent bound to two files inside one app lists what the bound names at the root
        (``_bound_as_selection``): the turn's people still hold there."""
        state = _kg_state(DOMINIC)
        state["filters"].update({"apps": [], "allowedApps": [], "allowedRecordGroups": [], "allowedRecords": [
            DOM_REC, ROB_REC,
        ]})
        named = [
            NamedNode(key="records", id=DOM_REC, doc={"recordName": "Dom ticket"}),
            NamedNode(key="records", id=ROB_REC, doc={"recordName": "Rob ticket"}),
        ]
        # Two files of one app, named by the bound (no app taken whole).
        bound = SelectionScope(records={DOM_REC: ("v-dom", JIRA), ROB_REC: ("v-rob", JIRA)})
        with patch(
            "app.modules.retrieval.selection_scope.readable_named_nodes", AsyncMock(return_value=named),
        ), patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [bound])),
        ), patch(
            "app.modules.retrieval.selection_scope.resolve_user_key", AsyncMock(return_value="ukey"),
        ), patch(
            "app.agents.actions.knowledge_graph.ops.scope.resolve_scope", AsyncMock(return_value=None),
        ), patch("app.agents.actions.knowledge_graph.ops.scope.browsable_app_ids", return_value=[JIRA]), \
                org_context.for_org("org-1", job="test"):
            # The listing reads the org it lists for from the bound one, as every request binds it.
            ok, text = await KnowledgeGraph(state=state).list_files()
        assert ok, text
        assert DOM_REC in text
        assert ROB_REC not in text


# ---------------------------------------------------------------------------
# Totals under the people: never the unfiltered count
# ---------------------------------------------------------------------------


class TestTotalsUnderPeople:
    async def _list(self, person: str | None, total: int, page: int = 1) -> str:
        state = _kg_state(person)
        with patch(
            "app.connectors.sources.localKB.handlers.knowledge_hub_service.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=SimpleNamespace(success=True, error=None, total=total, items=[
                SimpleNamespace(nodeType=SimpleNamespace(value="record"), id=node_id, name=f"Name {node_id}")
                for node_id in (DOM_REC, ROB_REC)
            ])),
        ):
            ok, text = await KnowledgeGraph(state=state).list_files(page=page)
        assert ok, text
        return text

    async def test_list_files_shows_no_unfiltered_count_only_that_more_may_match(self) -> None:
        text = await self._list(DOMINIC, total=40)
        assert "more items" not in text and "38" not in text
        assert "later pages may hold matches" in text

    async def test_list_files_without_people_keeps_its_count(self) -> None:
        text = await self._list(None, total=40)
        assert "38 more items" in text

    @pytest.mark.parametrize(("total", "page"), [(2, 1), (22, 2)])
    async def test_list_files_on_the_last_page_offers_no_more(self, total: int, page: int) -> None:
        text = await self._list(DOMINIC, total=total, page=page)
        assert "later pages" not in text and "more items" not in text

    def _view(self, *, rows_filtered: bool, rows: list[str]) -> NavigationView:
        return NavigationView(
            current=NodeRef(id="folder-1", name="Folder", node_type="folder", sub_type=None, is_record=True),
            breadcrumbs=[], related=[], web_url=None, indexing_status=None, connector=None,
            rows=[
                NodeRow(id=r, name=f"Name {r}", node_type="record", sub_type="TICKET", is_record=True,
                        has_children=False, detail=None)
                for r in rows
            ],
            pagination=PaginationInfo(page=1, limit=50, total=500, has_next=True, has_prev=False),
            rows_filtered=rows_filtered,
        )

    def test_navigate_shows_no_total_under_the_people(self) -> None:
        text, _ = render_navigation_view_with_ids(self._view(rows_filtered=True, rows=[DOM_REC]), 1)
        assert "500" not in text
        assert "later pages may hold matches" in text

    def test_navigate_with_no_match_on_the_page_offers_the_next(self) -> None:
        text, _ = render_navigation_view_with_ids(self._view(rows_filtered=True, rows=[]), 1)
        assert "500" not in text and "(no children)" not in text
        assert "later pages may hold matches" in text

    def test_navigate_without_people_keeps_its_total(self) -> None:
        text, _ = render_navigation_view_with_ids(self._view(rows_filtered=False, rows=[DOM_REC]), 1)
        assert "of 500" in text

    async def test_navigate_marks_a_paged_view_filtered_under_the_people(self) -> None:
        state = _kg_state(DOMINIC)
        view = self._view(rows_filtered=False, rows=[DOM_REC, ROB_REC])
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id="folder-1")
        assert ok, text
        assert DOM_REC in text and ROB_REC not in text
        assert "500" not in text and "later pages may hold matches" in text


# ---------------------------------------------------------------------------
# Record tools outside the knowledge graph: storage search, code graph
# ---------------------------------------------------------------------------


class TestStorageSearch:
    def _tool(self, person: str | None, **extra: Any) -> Any:  # noqa: ANN401
        from tests.unit.agents.actions.test_storage_search import _make_tool

        return _make_tool(**{
            "org_id": "org-1", "user_id": "user-1", "filters": _filters(person) | {"apps": [], "kb": []},
            "retrieval_service": FakeRecordFilter(), **extra,
        })

    async def test_a_turn_by_dominic_cites_only_his_records(self) -> None:
        tool = self._tool(DOMINIC)
        scopes = await tool._turn_scopes(tool.state["graph_provider"], "user-1", "org-1")
        assert len(scopes) == 1
        assert scopes[0].admits({"id": DOM_REC}) and not scopes[0].admits({"id": ROB_REC})

    async def test_a_filter_naming_nobody_cites_nothing(self) -> None:
        tool = self._tool(NOBODY)
        scopes = await tool._turn_scopes(tool.state["graph_provider"], "user-1", "org-1")
        assert scopes and not any(s.admits({"id": DOM_REC}) for s in scopes)

    async def test_a_people_filter_that_cannot_be_checked_cites_nothing(self) -> None:
        tool = self._tool(DOMINIC, retrieval_service=None)
        assert await tool._turn_scopes(tool.state["graph_provider"], "user-1", "org-1") is None

    async def test_without_people_it_is_unchanged(self) -> None:
        tool = self._tool(None)
        assert await tool._turn_scopes(tool.state["graph_provider"], "user-1", "org-1") == []

    def test_turns_with_other_people_do_not_share_a_permission_answer(self) -> None:
        assert self._tool(DOMINIC)._row_limit_key() != self._tool(ROBERT)._row_limit_key()
        assert self._tool(None)._row_limit_key() != self._tool(DOMINIC)._row_limit_key()


class TestCodeGraph:
    def _tool(self, person: str | None) -> Any:  # noqa: ANN401
        from app.agents.actions.code_graph import code_graph as cg

        return cg.CodeGraph({
            "org_id": "org-1", "user_id": "user-1", "graph_provider": MagicMock(), "blob_store": object(),
            "filters": {"people": _people(person)} if person else {},
        })

    def test_a_turn_with_people_gets_no_code_graph_answer(self) -> None:
        refused = self._tool(DOMINIC)._in_scope("conn-1")
        assert refused and "people" in refused["error"]

    def test_without_people_it_is_unchanged(self) -> None:
        assert self._tool(None)._in_scope("conn-1") is None


# ---------------------------------------------------------------------------
# Records not indexed yet: the engine never lists them, the gate reads their own person edges
# ---------------------------------------------------------------------------

# Not indexed yet, each with a status a read may parse on demand. Dominic wrote Q_DOM; Robert wrote Q_ROB and Dominic
# only edited it. Q_OTHER_ORG is another org's record whose author has Dominic's id there.
Q_DOM, Q_ROB, Q_OTHER_ORG = "q-dom", "q-rob", "q-other-org"
# Records the gate must refuse whoever wrote them: in the trash, a placeholder, a parse that ended for good, no status.
Q_GONE, Q_STUB, Q_EMPTY, Q_NO_STATUS = "q-gone", "q-stub", "q-empty", "q-no-status"
_UNINDEXED_EDGES = {
    Q_DOM: [("AUTHORED_BY", DOMINIC)],
    Q_ROB: [("AUTHORED_BY", ROBERT), ("LAST_MODIFIED_BY", DOMINIC)],
    Q_OTHER_ORG: [("AUTHORED_BY", DOMINIC)],
    Q_GONE: [("AUTHORED_BY", DOMINIC)], Q_STUB: [("AUTHORED_BY", DOMINIC)], Q_EMPTY: [("AUTHORED_BY", DOMINIC)],
    Q_NO_STATUS: [("AUTHORED_BY", DOMINIC)],
}
_ORG_OF = {Q_OTHER_ORG: "org-2"}


def _pending(record_id: str, status: str | None = "QUEUED", **extra: Any) -> dict:  # noqa: ANN401
    return {"id": record_id, "isFile": True, "mimeType": "text/html", "indexingStatus": status, **extra}


# Another org's indexed record and folder, as Neo4j and ArangoDB hold them beside org-1's (one graph for every org).
R_ORG2, F_ORG2 = "r-org2", "f-org2"
_ORG_OF.update({R_ORG2: "org-2", F_ORG2: "org-2"})

RECORD_NODES.update({
    R_ORG2: {"id": R_ORG2, "isFile": True, "mimeType": "text/plain", "indexingStatus": "COMPLETED"},
    F_ORG2: {"id": F_ORG2, "isFile": False},
    Q_DOM: _pending(Q_DOM), Q_ROB: _pending(Q_ROB), Q_OTHER_ORG: _pending(Q_OTHER_ORG),
    Q_GONE: _pending(Q_GONE, isDeleted=True), Q_STUB: _pending(Q_STUB, isPlaceholder=True),
    Q_EMPTY: _pending(Q_EMPTY, "EMPTY"), Q_NO_STATUS: _pending(Q_NO_STATUS, None),
})


class FakePeoplePredicate:
    """``get_record_ids_matching`` as every store answers it: a live record of ``org_id`` (not a placeholder or
    internal) on which every person ref holds, through an edge of the ref's types to one of its users. Records the
    orgs it was read for and the org bound at the time."""

    def __init__(self, edges: dict[str, list[tuple[str, str]]] | None = None) -> None:
        self.edges = _UNINDEXED_EDGES if edges is None else edges
        self.calls: list[tuple[str, str | None, list[str]]] = []

    async def __call__(self, record_ids: list[str], org_id: str, *, people: list[dict]) -> frozenset[str]:
        self.calls.append((org_id, org_context.bound_org_id(), list(record_ids)))
        def plain(r: str) -> bool:
            row = RECORD_NODES.get(r, {})
            return not any(row.get(f) is True for f in ("isDeleted", "isPlaceholder", "isInternal"))
        return frozenset(
            r for r in record_ids
            if _ORG_OF.get(r, "org-1") == org_id and plain(r)
            and all(any(t in ref["outTypes"] and u in ref["userIds"] for t, u in self.edges.get(r, [])) for ref in people)
        )


async def _refs(_graph: Any, *, org_id: str, user_id: str, clauses: list[dict]) -> list[dict] | None:  # noqa: ANN401
    """``resolve_people_refs`` over the users of the fixtures, with the product's role mapping."""
    from app.modules.retrieval.entity_permissions import _person_ref
    from app.modules.retrieval.person_roles import edge_types_for

    known = {DOMINIC, ROBERT}
    nodes = [[("users", i) for i in clause["ids"] if i in known] for clause in clauses]
    if not all(nodes):
        return None
    return [_person_ref(n, edge_types_for(clause["roles"])) for n, clause in zip(nodes, clauses, strict=True)]


@pytest.fixture
def predicate(monkeypatch: pytest.MonkeyPatch) -> FakePeoplePredicate:
    monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", _refs)
    monkeypatch.setattr(turn_people, "_matching_turn_people", _MATCHING_TURN_PEOPLE)
    return FakePeoplePredicate()


def _unindexed_state(person: str | None, predicate: FakePeoplePredicate, *, roles: tuple[str, ...] = ("author",)) -> dict:
    state = _kg_state(person)
    if person:
        state["filters"]["people"] = [{"roles": list(roles), "ids": [person]}]
    state["graph_provider"].get_record_ids_matching = predicate
    return state


class TestRecordsTheScopeMissesUnderPeople:
    """The production case: a Confluence page still QUEUED, linked AUTHORED_BY to the filtered person, was refused by
    every tool that reaches records by id, so ``fetch_record`` never reached parse-now. A record the scope misses is
    asked about directly (``get_record_ids_matching``), for the turn's org only."""

    @pytest.mark.parametrize("status", ["QUEUED", "AUTO_INDEX_OFF", "NOT_STARTED", "FAILED", "IN_PROGRESS"])
    async def test_an_unindexed_record_by_the_person_is_admitted(self, predicate: FakePeoplePredicate, status: str) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        RECORD_NODES["q-status"] = _pending("q-status", status)
        predicate.edges = {**_UNINDEXED_EDGES, "q-status": [("AUTHORED_BY", DOMINIC)]}
        try:
            held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ["q-status"])
        finally:
            del RECORD_NODES["q-status"]
        assert held == {"q-status"}

    async def test_an_unindexed_record_by_someone_else_is_refused(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM, Q_ROB])
        assert held == {Q_DOM}

    async def test_the_role_mapping_is_the_engines(self, predicate: FakePeoplePredicate) -> None:
        # Dominic only edited Q_ROB: an editor clause admits it, an author clause does not.
        state = _unindexed_state(DOMINIC, predicate, roles=("editor",))
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM, Q_ROB]) == {Q_ROB}

    async def test_every_clause_must_hold(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        state["filters"]["people"] = [{"roles": ["author"], "ids": [ROBERT]}, {"roles": ["editor"], "ids": [DOMINIC]}]
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM, Q_ROB]) == {Q_ROB}

    async def test_another_orgs_record_is_refused(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_OTHER_ORG]) == set()
        assert all(org == "org-1" for org, _, _ in predicate.calls)

    async def test_the_edges_are_read_for_the_turns_org_inside_it(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM])
        assert [(org, bound) for org, bound, _ in predicate.calls] == [("org-1", "org-1")]

    @pytest.mark.parametrize("record_id", [Q_GONE, Q_STUB])
    async def test_a_trashed_or_placeholder_record_is_refused(self, predicate: FakePeoplePredicate, record_id: str) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [record_id]) == set()

    async def test_a_filter_naming_nobody_admits_no_unindexed_record(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(NOBODY, predicate)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM, Q_ROB]) == set()

    async def test_an_edge_read_that_fails_fails_closed(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        state["graph_provider"].get_record_ids_matching = AsyncMock(side_effect=RuntimeError("graph down"))
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM])

    async def test_another_org_bound_fails_closed(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        await turn_people_scope(state)
        with org_context.for_org("org-2", job="test"), pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM])
        assert predicate.calls == []

    async def test_a_scope_in_hand_without_the_turn_keeps_only_what_it_names(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        people = turn_people.people_scope_of_checked({"v-dom": DOM_REC})
        held = await turn_people.ids_by_people_scope(people, None, state["graph_provider"], "org-1", [DOM_REC, Q_DOM])
        assert held == {DOM_REC}
        assert predicate.calls == []

    async def test_an_indexed_record_outside_the_people_stays_refused(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [DOM_REC, ROB_REC, "folder-1"])
        assert held == {DOM_REC, "folder-1"}

    @pytest.mark.parametrize("asked_org", ["org-2", ""])
    async def test_the_turns_scope_admits_nothing_for_another_org(
        self, predicate: FakePeoplePredicate, asked_org: str,
    ) -> None:
        # The scope is read for the turn's org; asked for any other org, the gate fails closed and keeps none of it.
        state = _unindexed_state(DOMINIC, predicate)
        await turn_people_scope(state)
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], asked_org, [DOM_REC, Q_DOM, "folder-1"])
        state["graph_provider"].org_node_kinds.assert_not_awaited()
        assert predicate.calls == []

    async def test_a_turn_without_people_reads_nothing(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(None, predicate)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM, Q_ROB]) is None
        state["graph_provider"].get_nodes_by_field_in.assert_not_awaited()
        assert predicate.calls == [] and state["retrieval_service"].calls == []


class TestTheGateReadsOncePerToolCall:
    """One tool call runs the people gate from one read per id, however many of its checks ask (navigate and
    fetch_record ask two or three times); the next call reads again, so a record linked since then is seen."""

    async def test_one_call_reads_each_id_once(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        with turn_people.one_tool_call():
            for _ in range(3):
                held = await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM, Q_ROB, "folder-1"])
                assert held == {Q_DOM, "folder-1"}
            # A new id in the same call is read once more, alone.
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM, ROB_REC]) == {Q_DOM}
        assert [ids for *_, ids in predicate.calls] == [[Q_DOM, Q_ROB], [ROB_REC]]
        assert [sorted(c.args[1]) for c in graph.org_node_kinds.await_args_list] == [
            sorted([Q_DOM, Q_ROB, "folder-1"]), [ROB_REC],
        ]

    async def test_the_next_call_reads_again(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        with turn_people.one_tool_call():
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_ROB]) == set()
        predicate.edges = {**_UNINDEXED_EDGES, Q_ROB: [("AUTHORED_BY", DOMINIC)]}  # linked between two calls
        with turn_people.one_tool_call():
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_ROB]) == {Q_ROB}
        assert len(predicate.calls) == 2

    async def test_without_a_call_nothing_is_remembered(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        for _ in range(2):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [Q_DOM])
        assert len(predicate.calls) == 2

    async def test_a_call_remembers_per_org(self, predicate: FakePeoplePredicate) -> None:
        # The memo is keyed by org (and, for the people, by the clauses and reader): org-1's answer is never org-2's.
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        with turn_people.one_tool_call():
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM]) == {Q_DOM}
            with pytest.raises(PermissionVerificationUnavailableError), org_context.for_org("org-2", job="test"):
                await turn_people._org_node_kinds(graph, "org-1", [Q_DOM])
            assert await turn_people._org_node_kinds(graph, "org-2", [Q_DOM]) == {}

    async def test_a_failed_read_is_not_remembered(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        working = graph.get_record_ids_matching
        with turn_people.one_tool_call():
            graph.get_record_ids_matching = AsyncMock(side_effect=RuntimeError("graph down"))
            with pytest.raises(PermissionVerificationUnavailableError):
                await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM])
            graph.get_record_ids_matching = working
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM]) == {Q_DOM}

    async def test_a_failed_kinds_read_is_not_remembered(self, predicate: FakePeoplePredicate) -> None:
        # A node-kinds read that fails is read again by the next check in the same call, not kept as "no node".
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        working = graph.org_node_kinds
        with turn_people.one_tool_call():
            graph.org_node_kinds = AsyncMock(side_effect=RuntimeError("graph down"))
            with pytest.raises(PermissionVerificationUnavailableError):
                await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM])
            graph.org_node_kinds = working
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM]) == {Q_DOM}
        working.assert_awaited()

    async def test_a_match_kept_for_one_caller_is_not_reused_for_another(self, predicate: FakePeoplePredicate) -> None:
        # The people lookup's answer is cut to what the run's caller can open: in one call, a run for a caller that
        # resolves to no one (so opens nothing) must not reuse the answer kept for a run with no caller.
        state = _unindexed_state(DOMINIC, predicate)
        graph = state["graph_provider"]
        known = graph.get_user_by_user_id.return_value
        graph.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, *_a, **_k: None if user_id == "ghost" else known)
        with turn_people.one_tool_call():
            assert await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM]) == {Q_DOM}
            state["user_info"] = {**(state.get("user_info") or {}), "callerUserId": "ghost"}
            assert Q_DOM not in await turn_people.ids_by_turn_people(state, graph, "org-1", [Q_DOM])

    async def test_the_kinds_page_is_capped(self, predicate: FakePeoplePredicate, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.retrieval.record_filter import budget

        monkeypatch.setattr(budget, "page_size", lambda: 50_000)
        graph = _unindexed_state(DOMINIC, predicate)["graph_provider"]
        graph.org_node_kinds = AsyncMock(return_value={})
        await turn_people._org_node_kinds(graph, "org-1", [f"id-{n}" for n in range(2500)])
        assert [len(c.args[1]) for c in graph.org_node_kinds.await_args_list] == [1000, 1000, 500]

    async def test_the_people_lookup_runs_a_bounded_number_of_batches_at_once(
        self, predicate: FakePeoplePredicate, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import asyncio

        state = _unindexed_state(DOMINIC, predicate)
        ids = [f"bulk-{n}" for n in range(1000)]
        RECORD_NODES.update({i: _pending(i) for i in ids})
        live = peak = 0

        async def slow(record_ids: list[str], org_id: str, *, people: list[dict]) -> frozenset[str]:
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0)
            live -= 1
            return frozenset()

        state["graph_provider"].get_record_ids_matching = slow
        try:
            assert await turn_people._matching_turn_people(state, state["graph_provider"], "org-1", ids) == set()
        finally:
            for i in ids:
                del RECORD_NODES[i]
        # A literal, not the module's constant: raising the constant must fail here.
        assert 1 < peak <= 4

    @staticmethod
    def _runs_as_one_call(fn: Any) -> bool:  # noqa: ANN401
        while fn is not None:
            if getattr(fn, "runs_as_one_tool_call", False):
                return True
            fn = getattr(fn, "__wrapped__", None)
        return False

    @pytest.mark.parametrize("tool", [
        "navigate", "lookup_record", "list_files", "search", "summarize", "search_timeline",
        "search_entities", "_search_entities_with_queries", "search_by_entities", "find_co_mentioned_entities",
        "find_records", "find_records_by_entity", "find_records_by_person", "find_records_by_value",
        "_merged_find_records_by_entity", "_merged_find_records_by_person", "_merged_find_records_by_value",
    ])
    def test_each_tool_runs_as_one_call(self, tool: str) -> None:
        assert self._runs_as_one_call(getattr(KnowledgeGraph, tool)), tool

    def test_fetch_record_runs_as_one_call(self) -> None:
        assert self._runs_as_one_call(execute_fetch_record)


class TestUnindexedRecordsReachTheTools:
    async def test_fetch_record_hands_the_unindexed_record_to_the_reader(self, predicate: FakePeoplePredicate) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": []})
        graph = AsyncMock()
        graph.get_nodes_by_field_in = AsyncMock(side_effect=_record_rows)
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
        graph.get_record_ids_matching = predicate
        graph.org_node_kinds = AsyncMock(side_effect=_org_node_kinds)
        tool_state = {
            "org_id": "org-1", "user_id": "user-1", "filters": {"kb": [], "people": _people(DOMINIC)},
            "retrieval_service": FakeRecordFilter(),
        }
        context = SimpleNamespace(
            model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=graph,
            full_records_fetched=set(), tool_state=tool_state, is_multimodal_llm=False, context_length=128_000,
            query="", retrieval_service=None,
        )
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=fake_tool), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None,
        ):
            await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=[Q_DOM, Q_ROB],
            )
        assert fake_tool.coroutine.await_args.kwargs["record_ids"] == [Q_DOM]

    async def _fetch_through_the_reader(self, predicate: FakePeoplePredicate, *, readable: bool) -> tuple[Any, AsyncMock]:
        """``fetch_record`` with the real reader (``fetch_full_record``: its access gate and parse-now)."""
        from app.modules.pipeline.parse_now import ParseNow
        from tests.support.record_access import InMemoryRecordAccess

        doc = {"recordName": "Launch plan", "recordType": "WEBPAGE", "connectorId": JIRA, "isFile": True,
               "mimeType": "text/html", "indexingStatus": "QUEUED", "contentRev": "rev-1", "virtualRecordId": "v-q"}
        access = InMemoryRecordAccess().user("user-1", "org-1").record(Q_DOM, "org-1", **doc)
        if readable:
            access.grant(Q_DOM, user="user-1", role="READER")
        graph = AsyncMock()
        graph.config_service = None
        access.serve(graph)
        graph.get_document = AsyncMock(return_value={"id": Q_DOM, "orgId": "org-1", **doc})
        graph.get_record_ids_matching = predicate
        graph.org_node_kinds = AsyncMock(side_effect=_org_node_kinds)
        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        tool_state = {
            "org_id": "org-1", "user_id": "user-1", "filters": {"kb": [], "people": _people(DOMINIC)},
            "retrieval_service": FakeRecordFilter(),
        }
        context = SimpleNamespace(
            model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=graph, config_service=config,
            full_records_fetched=set(), tool_state=tool_state, is_multimodal_llm=False, context_length=128_000,
            query="", retrieval_service=None,
        )
        asked = AsyncMock(return_value=True)
        with patch.object(ParseNow, "request", asked), patch(
            "app.modules.pipeline.parse_now.optional_redis", AsyncMock(return_value=None),
        ), patch("app.utils.fetch_full_record.parse_now_wait_seconds", AsyncMock(return_value=0.05)), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None,
        ):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=[Q_DOM],
            )
        return output, asked

    async def test_fetch_record_reaches_parse_now_for_a_reader_who_can_open_it(self, predicate: FakePeoplePredicate) -> None:
        output, asked = await self._fetch_through_the_reader(predicate, readable=True)
        asked.assert_awaited_once()
        assert asked.await_args.args[0] == Q_DOM and asked.await_args.args[2] == "org-1"
        assert "being prepared" in str(output.error or output.data)

    async def test_fetch_record_refuses_a_reader_who_cannot_open_it(self, predicate: FakePeoplePredicate) -> None:
        output, asked = await self._fetch_through_the_reader(predicate, readable=False)
        asked.assert_not_awaited()
        text = str(output.error or "") + str(output.data or "")
        assert "Launch plan" not in text and "being prepared" not in text

    async def test_list_files_lists_the_unindexed_record_by_the_person(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        with patch(
            "app.connectors.sources.localKB.handlers.knowledge_hub_service.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=SimpleNamespace(success=True, error=None, total=3, items=[
                SimpleNamespace(nodeType=SimpleNamespace(value=kind), id=node_id, name=f"Name {node_id}")
                for node_id, kind in (("folder-1", "folder"), (Q_DOM, "record"), (Q_ROB, "record"))
            ])),
        ):
            ok, text = await KnowledgeGraph(state=state).list_files()
        assert ok, text
        assert Q_DOM in text and "folder-1" in text
        assert Q_ROB not in text

    async def test_navigate_lists_the_unindexed_record_by_the_person(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_hub([_item("folder-1", "folder"), _item(Q_DOM), _item(Q_ROB)])),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate()
        assert ok, text
        assert Q_DOM in text and Q_ROB not in text

    async def test_navigate_opens_the_unindexed_record_by_the_person(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        view = NavigationView(
            current=NodeRef(id=Q_DOM, name="Launch plan", node_type="record", sub_type="WEBPAGE", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status="QUEUED", connector=None,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id=Q_DOM)
        assert ok, text
        assert "Launch plan" in text

    async def test_lookup_resolves_the_unindexed_record_by_the_person(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        inside = await ids_within_scope(state, state["graph_provider"], "ukey", "org-1", [Q_DOM, Q_ROB, ROB_REC])
        assert inside == {Q_DOM}


# ---------------------------------------------------------------------------
# An id the turn's org has no live node for: refused by the gate, as the tools' own checks refuse it
# ---------------------------------------------------------------------------


class KindsSpy:
    """``org_node_kinds`` over the fixtures, recording the org asked and the org bound at the time."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, list[str]]] = []

    async def __call__(self, org_id: str, ids: list[str]) -> dict[str, str]:
        self.calls.append((org_id, org_context.bound_org_id(), list(ids)))
        return _org_node_kinds(org_id, ids)


class TestIdsTheOrgHasNoNodeFor:
    """On PostgreSQL the gate's record read is org-scoped, so another org's record came back as no row and the gate
    kept it as "not a record". Now an id counts only when the store finds a live record, record group or app of the
    turn's org; everything else is refused before any other read."""

    async def test_the_orgs_apps_record_groups_knowledge_bases_and_folders_are_kept(
        self, predicate: FakePeoplePredicate,
    ) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        held = await turn_people.ids_by_turn_people(
            state, state["graph_provider"], "org-1", [JIRA, "rg-1", "kb-1", "folder-1"],
        )
        assert held == {JIRA, "rg-1", "kb-1", "folder-1"}

    @pytest.mark.parametrize("node_id", [
        "guessed-id", R_ORG2, F_ORG2, Q_OTHER_ORG, "app-of-org-2", "rg-of-org-2", Q_GONE,
    ])
    async def test_an_id_the_org_has_no_live_node_for_is_refused(
        self, predicate: FakePeoplePredicate, node_id: str,
    ) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [node_id, DOM_REC])
        assert held == {DOM_REC}
        # The people lookup for what the scope misses reads the turn's org alone, so it finds nothing here either.
        assert {(org, bound) for org, bound, _ in predicate.calls} <= {("org-1", "org-1")}
        asked_rows = [i for call in state["graph_provider"].get_nodes_by_field_in.await_args_list for i in call.args[2]]
        assert node_id not in asked_rows

    async def test_a_scope_in_hand_refuses_them_too(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        people = turn_people.people_scope_of_checked({"v-dom": DOM_REC})
        held = await turn_people.ids_by_people_scope(
            people, None, state["graph_provider"], "org-1", [DOM_REC, R_ORG2, F_ORG2, "guessed-id", JIRA],
        )
        assert held == {DOM_REC, JIRA}

    async def test_the_store_is_asked_for_the_turns_org_inside_it(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        spy = KindsSpy()
        state["graph_provider"].org_node_kinds = spy
        await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [ROB_REC, R_ORG2, JIRA])
        assert [(org, bound) for org, bound, _ in spy.calls] == [("org-1", "org-1")]
        assert sorted(spy.calls[0][2]) == sorted([ROB_REC, R_ORG2, JIRA])

    async def test_an_empty_org_fails_closed(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        await turn_people_scope(state)
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "", [JIRA])
        state["graph_provider"].org_node_kinds.assert_not_awaited()

    async def test_another_org_bound_fails_closed_before_the_kinds_are_read(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        await turn_people_scope(state)
        with org_context.for_org("org-2", job="test"), pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [JIRA])
        state["graph_provider"].org_node_kinds.assert_not_awaited()

    @pytest.mark.parametrize("answer", [RuntimeError("graph down"), None, ["r-dom"]])
    async def test_a_kinds_read_that_fails_or_answers_nonsense_fails_closed(
        self, predicate: FakePeoplePredicate, answer: object,
    ) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        state["graph_provider"].org_node_kinds = (
            AsyncMock(side_effect=answer) if isinstance(answer, BaseException) else AsyncMock(return_value=answer)
        )
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [JIRA])


def _grant_existing(_user_key: str, org_id: str, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
    """The access check as the stores answer it: only nodes of ``org_id`` that exist are ever readable."""
    ids = frozenset(i for i in (node_ids or ()) if i in _org_node_kinds(org_id, [i]))
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


class TestUnknownIdsReadTheSameInEveryTool:
    """What a tool says about an id the org has no node for does not change: the gate's refusal reads exactly as the
    tool's own "not found"."""

    async def _fetch(self, person: str | None, record_id: str) -> str:
        """``fetch_record`` with the real reader over a world that holds only org-1's Q_DOM and org-2's R_ORG2."""
        from tests.support.record_access import InMemoryRecordAccess

        access = (
            InMemoryRecordAccess().user("user-1", "org-1")
            .record(Q_DOM, "org-1", connectorId=JIRA, indexingStatus="QUEUED")
            .record(R_ORG2, "org-2", connectorId="jira-2", indexingStatus="COMPLETED")
            .grant(Q_DOM, user="user-1").grant(R_ORG2, org="org-2")
        )
        graph = AsyncMock()
        graph.config_service = None
        access.serve(graph)
        graph.get_document = AsyncMock(return_value=None)
        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        tool_state = {
            "org_id": "org-1", "user_id": "user-1",
            "filters": {"kb": [], **({"people": _people(person)} if person else {})},
            "retrieval_service": FakeRecordFilter(),
        }
        context = SimpleNamespace(
            model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=graph, config_service=config,
            full_records_fetched=set(), tool_state=tool_state, is_multimodal_llm=False, context_length=128_000,
            query="", retrieval_service=None,
        )
        with patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=[record_id],
            )
        return f"{output.success}|{output.error}|{output.data}"

    @pytest.mark.parametrize("record_id", ["guessed-id", R_ORG2])
    async def test_fetch_record(self, record_id: str) -> None:
        with_people = await self._fetch(DOMINIC, record_id)
        assert with_people == await self._fetch(None, record_id)
        assert with_people.startswith("False|")

    async def test_navigate_opening_an_unknown_id(self) -> None:
        texts = []
        for person in (DOMINIC, None):
            state = _kg_state(person)
            state["graph_provider"].check_access = AsyncMock(side_effect=_grant_existing)
            view = NavigationView(
                current=None, breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None,
                indexing_status=None, connector=None,
            )
            with patch(
                "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
            ):
                texts.append(await KnowledgeGraph(state=state).navigate(node_id="guessed-id"))
        assert texts[0] == texts[1] == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_navigate_opening_another_orgs_id_reads_as_not_found(self) -> None:
        # Were a listing ever to hand back another org's node, the gate answers what an unknown id gets.
        state = _kg_state(DOMINIC)
        state["graph_provider"].check_access = AsyncMock(side_effect=_grant_existing)
        view = NavigationView(
            current=NodeRef(id=F_ORG2, name="Payroll", node_type="folder", sub_type=None, is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None, connector=None,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
        ):
            assert await KnowledgeGraph(state=state).navigate(node_id=F_ORG2) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_list_files_leaves_no_trace_of_an_id_the_org_has_no_node_for(self) -> None:
        def items(*extra: tuple[str, str]) -> Any:  # noqa: ANN401
            listed = (("folder-1", "folder"), (JIRA, "app"), ("kb-1", "recordGroup"), (DOM_REC, "record"), *extra)
            return SimpleNamespace(success=True, error=None, total=0, items=[
                SimpleNamespace(nodeType=SimpleNamespace(value=kind), id=node_id, name="Name")
                for node_id, kind in listed
            ])

        texts = []
        for listed in (items(), items((R_ORG2, "record"), ("guessed-id", "record"))):
            state = _kg_state(DOMINIC)
            with patch(
                "app.connectors.sources.localKB.handlers.knowledge_hub_service.KnowledgeHubService.get_nodes",
                new=AsyncMock(return_value=listed),
            ):
                ok, text = await KnowledgeGraph(state=state).list_files()
            assert ok, text
            texts.append(text)
        assert DOM_REC in texts[0] and JIRA in texts[0] and "kb-1" in texts[0] and "folder-1" in texts[0]
        assert texts[1] == texts[0]

    async def test_lookup_keeps_no_id_the_org_has_no_node_for(self) -> None:
        state = _kg_state(DOMINIC)
        inside = await ids_within_scope(
            state, state["graph_provider"], "ukey", "org-1", [DOM_REC, R_ORG2, F_ORG2, "guessed-id"],
        )
        assert inside == {DOM_REC}


class TestIdsWithANulByte:
    """No stored id holds a NUL byte (PostgreSQL text refuses one): such an id is refused as unknown, before any read,
    so it never fails a store's read and never counts as a failed check."""

    async def test_it_is_refused_unread_and_the_rest_still_answer(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        spy = KindsSpy()

        async def strict(org_id: str, ids: list[str]) -> dict[str, str]:
            if any("\x00" in i for i in ids):
                raise RuntimeError("invalid byte sequence for encoding UTF8: 0x00")
            return await spy(org_id, ids)

        state["graph_provider"].org_node_kinds = strict
        asked = [f"{ROB_REC}\x00", f"{JIRA}\x00", "\x00", JIRA, DOM_REC]
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", asked)
        assert held == {JIRA, DOM_REC}
        read = [i for _, _, ids in spy.calls for i in ids]
        read += [i for call in state["graph_provider"].get_nodes_by_field_in.await_args_list for i in call.args[2]]
        assert not any("\x00" in i for i in read)

    async def test_a_scope_in_hand_refuses_it_too(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        people = turn_people.people_scope_of_checked({"v-dom": DOM_REC})
        held = await turn_people.ids_by_people_scope(
            people, None, state["graph_provider"], "org-1", [f"{DOM_REC}\x00", DOM_REC],
        )
        assert held == {DOM_REC}


class TestIdsWithinScopeNarrowsAndDoesNotGrant:
    """``ids_within_scope`` runs no access check on a turn with no selection, picked apps or bound, and the people gate
    keeps records that are not indexed yet without one. So every caller must check access itself; a new caller has to
    be added here, with the check it relies on, so its author reads that contract."""

    # Each caller and the access check it applies to what ids_within_scope returns.
    CALLERS = {
        "app/agents/actions/knowledge_graph/ops/id_recovery.py",  # ids_the_user_can_read
        "app/agents/actions/knowledge_graph/ops/index_pending.py",  # RecordReadGate.decide_grants checks the reader
        "app/agents/actions/knowledge_graph/knowledge_graph.py",  # RecordResolver matches only what the reader may open
        "app/agents/actions/knowledge_graph/ops/listing.py",  # user-scoped hub listings
        "app/agents/actions/knowledge_graph/ops/scope.py",  # the read gate and hub node access check the reader
        "app/utils/fetch_slack_nearby_messages.py",  # filter_accessible_record_ids
        "app/utils/fetch_slack_thread.py",  # filter_accessible_record_ids
    }

    def test_every_caller_is_listed_with_its_own_access_check(self) -> None:
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parents[5]
        calls = re.compile(r"\bids_within_scope\(")
        found = {
            str(path.relative_to(root)) for path in (root / "app").rglob("*.py")
            if any(calls.search(line) and "def ids_within_scope" not in line for line in path.read_text().splitlines())
        }
        assert found == self.CALLERS

    async def test_on_a_people_only_turn_it_checks_no_access(self, predicate: FakePeoplePredicate) -> None:
        state = _unindexed_state(DOMINIC, predicate)
        state["graph_provider"].check_access = AsyncMock(side_effect=AssertionError("no access check here"))
        inside = await ids_within_scope(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, Q_DOM])
        assert inside == {DOM_REC, Q_DOM}
        state["graph_provider"].check_access.assert_not_awaited()
