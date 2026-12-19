"""The dates a user sets on a chat turn hold for the knowledge tools that reach a record by id.

Search held a dated turn to its dates, but ``fetch_record``, ``lookup_record`` and the record ``navigate`` opens did
not, so an answer could cite a record from outside the dates whenever the model took one of those paths. A record
outside the dates now reads as one that is not there, as a record outside the turn's people already does.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import NavigationView, NodeRef
from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.actions.knowledge_graph.ops.scope import (
    NODE_NOT_FOUND_MESSAGE,
    ids_by_turn_dates,
    ids_within_scope,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.interface.graph_db_provider import AccessCheck

DAY = 86_400_000
D10, D15, D20, D30 = (1_760_000_000_000 + n * DAY for n in (10, 15, 20, 30))
TURN = {"source_created_after_ms": D10, "source_created_before_ms": D20}
JIRA = "jira-1"
IN, OUT, FOLDER, ATTACHED = "r-in", "r-out", "folder-1", "r-att"


def _file(key: str, created: int, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": key, "isFile": True, "mimeType": "text/plain", "orgId": "org-1", "origin": "CONNECTOR",
        "connectorId": JIRA, "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": created, **extra,
    }


RECORDS = {
    IN: _file(IN, D15),
    OUT: _file(OUT, D30),
    FOLDER: {"id": FOLDER, "isFile": False, "orgId": "org-1"},
    ATTACHED: _file(ATTACHED, D30, origin="UPLOAD", connectorId="attachments_org-1"),
}


def _rows(_collection: str, _field: str, ids: list[str], **_: object) -> list[dict]:
    return [RECORDS[i] for i in ids if i in RECORDS]


def _grant(_user_key: str, _org_id: str, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
    ids = frozenset(i for i in (node_ids or ()) if i)
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


def _graph() -> MagicMock:
    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(side_effect=_rows)
    graph.check_access = AsyncMock(side_effect=_grant)
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
    graph.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    graph.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    graph.get_knowledge_hub_node_access = AsyncMock(return_value=None)
    return graph


def _state(*, dates: dict | None = None, attached: list[str] = ()) -> dict[str, Any]:
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": _graph(), "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": JIRA, "type": "JIRA"}], "has_knowledge": True,
        "filters": {"kb": []}, "attachments": [{"recordId": r} for r in attached],
        **({TURN_TIME_RANGE_STATE_KEY: dates} if dates else {}),
    }


async def _fetch(state: dict[str, Any], ids: list[str]) -> tuple[Any, AsyncMock]:
    tool = MagicMock()

    async def read(record_ids: list[str], reason: str) -> dict:
        return {"ok": True, "records": [{"id": r, "blocks": []} for r in record_ids], "not_available_ids": []}

    tool.coroutine = AsyncMock(side_effect=read)
    context = SimpleNamespace(
        model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=state["graph_provider"],
        full_records_fetched=set(), tool_state=state, is_multimodal_llm=False, context_length=128_000,
        query="", retrieval_service=None,
    )
    with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool), patch(
        "app.utils.chat_helpers.record_to_message_content",
        side_effect=lambda record, *a, **k: ([{"type": "text", "text": f"content of {record['id']}"}], MagicMock()),
    ), patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=ids,
        )
    return output, tool.coroutine


# ---------------------------------------------------------------------------
# The turn's dates
# ---------------------------------------------------------------------------


class TestDatesGate:
    async def test_records_inside_the_dates_folders_and_attachments_pass(self) -> None:
        state = _state(dates=TURN, attached=[ATTACHED])
        held = await ids_by_turn_dates(state, state["graph_provider"], "org-1", [IN, OUT, FOLDER, ATTACHED, "group-1"])
        assert held == {IN, FOLDER, ATTACHED, "group-1"}

    async def test_a_turn_without_dates_asks_nothing(self) -> None:
        state = _state()
        assert await ids_by_turn_dates(state, state["graph_provider"], "org-1", [IN, OUT]) is None
        state["graph_provider"].get_nodes_by_field_in.assert_not_awaited()

    async def test_dates_that_cannot_be_read_fail_closed(self) -> None:
        state = _state(dates=TURN)
        state["graph_provider"].get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph down"))
        with pytest.raises(PermissionVerificationUnavailableError):
            await ids_by_turn_dates(state, state["graph_provider"], "org-1", [IN])

    async def test_lookup_record_is_held_to_the_dates(self) -> None:
        state = _state(dates=TURN)
        graph = state["graph_provider"]
        assert await ids_within_scope(state, graph, "ukey", "org-1", [IN, OUT], with_dates=True) == {IN}
        # A listing's rows are dated by its own query: the default leaves them as they are.
        assert await ids_within_scope(state, graph, "ukey", "org-1", [IN, OUT]) == {IN, OUT}


class TestFetchUnderDates:
    async def test_a_record_outside_the_dates_is_not_read(self) -> None:
        output, read = await _fetch(_state(dates=TURN), [IN, OUT])
        assert output.success
        assert read.await_args.kwargs["record_ids"] == [IN]
        assert f"content of {IN}" in output.data and f"content of {OUT}" not in output.data
        assert OUT in output.data

    async def test_only_records_outside_the_dates_read_as_not_found(self) -> None:
        output, read = await _fetch(_state(dates=TURN), [OUT])
        read.assert_not_awaited()
        assert not output.success and output.error_code == "not_found"

    async def test_an_attachment_outside_the_dates_is_read(self) -> None:
        output, read = await _fetch(_state(dates=TURN, attached=[ATTACHED]), [ATTACHED])
        assert read.await_args.kwargs["record_ids"] == [ATTACHED]
        assert f"content of {ATTACHED}" in output.data

    async def test_a_turn_without_dates_is_unchanged(self) -> None:
        state = _state()
        output, read = await _fetch(state, [IN, OUT])
        assert read.await_args.kwargs["record_ids"] == [IN, OUT]
        state["graph_provider"].get_nodes_by_field_in.assert_not_awaited()


def _opened(record_id: str) -> NavigationView:
    return NavigationView(
        current=NodeRef(id=record_id, name="Runbook", node_type="record", sub_type="TICKET", is_record=True),
        breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None, connector=None,
    )


class TestNavigateUnderDates:
    async def _open(self, state: dict[str, Any], record_id: str) -> tuple[bool, str]:
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
            new=AsyncMock(return_value=_opened(record_id)),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id=record_id)

    async def test_opening_a_record_outside_the_dates_reads_as_not_found(self) -> None:
        assert await self._open(_state(dates=TURN), OUT) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_a_record_inside_the_dates_opens(self) -> None:
        ok, text = await self._open(_state(dates=TURN), IN)
        assert ok and text != NODE_NOT_FOUND_MESSAGE
