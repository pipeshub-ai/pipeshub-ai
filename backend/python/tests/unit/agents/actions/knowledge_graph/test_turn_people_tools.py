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

from app.agents.actions.knowledge_graph.knowledge_graph import (
    KnowledgeGraph,
    _within_scope_and_people,
)
from app.agents.actions.knowledge_graph.models import NavigationView, NodeRef
from app.agents.actions.knowledge_graph.ops import (
    entity_discovery,
    entity_filters,
    entity_records,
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
from app.agents.actions.knowledge_graph.ops.scope import NODE_NOT_FOUND_MESSAGE
from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_scope
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.allowed_scope import frozen_scope
from app.modules.retrieval.entity_permissions import EntityAccessContext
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


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=CONTEXT))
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
        # ``uploads`` are the ids the graph holds as this org's chat uploads.
        graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda _coll, _field, ids, **_: [
            {"id": r, "orgId": "org-1", "origin": "UPLOAD", "connectorId": "attachments_org-1"}
            if r in uploads else {"id": r, "orgId": "org-1", "origin": "CONNECTOR", "connectorId": JIRA}
            for r in ids
        ])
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
        # Answered as an id that does not exist, without saying why.
        assert "not available" in str(output.data) and ROB_REC in str(output.data)
        assert "people" not in str(output.data).lower() and "author" not in str(output.data).lower()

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


def _kg_state(person: str | None) -> dict:
    graph = AsyncMock()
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

    async def test_opening_a_record_outside_the_turns_people_reads_as_not_found(self) -> None:
        state = _kg_state(DOMINIC)
        view = NavigationView(
            current=NodeRef(id=ROB_REC, name="Runbook", node_type="record", sub_type="TICKET", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None, connector=None,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id=ROB_REC)
        assert (ok, text) == (False, NODE_NOT_FOUND_MESSAGE)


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
        inside = await _within_scope_and_people(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC])
        assert inside == {DOM_REC}

    async def test_a_filter_naming_nobody_resolves_nothing(self) -> None:
        state = _kg_state(NOBODY)
        assert await _within_scope_and_people(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC]) == set()

    async def test_without_people_it_is_the_turns_limit_alone(self) -> None:
        state = _kg_state(None)
        assert await _within_scope_and_people(state, state["graph_provider"], "ukey", "org-1", [DOM_REC, ROB_REC]) == {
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
