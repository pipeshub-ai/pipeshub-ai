"""The filters a user sets on a chat turn (its dates, its people) hold for the knowledge tools that reach a record by id.

Dates: search held a dated turn to its dates, but ``fetch_record``, ``lookup_record`` and the record ``navigate``
opens did not, so an answer could cite a record from outside the dates whenever the model took one of those paths.

People: the turn's people scope is read once per turn from what was indexed then, so a record by the turn's people
indexed later (or not yet) was refused all turn, and a refused record read as one that does not exist.

A record the user can read that only those filters leave out is said to be outside them: a normal answer, not a
failure. One the user cannot read still reads as an id that does not exist.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import NavigationView, NodeRef
from app.agents.actions.knowledge_graph.ops.fetch import (
    OUTSIDE_FILTERS,
    execute_fetch_record,
)
from app.agents.actions.knowledge_graph.ops.scope import (
    NODE_NOT_FOUND_MESSAGE,
    OUTSIDE_DATE_FILTER_MESSAGE,
    OUTSIDE_PEOPLE_FILTER_MESSAGE,
    ids_by_turn_dates,
    ids_by_turn_filters,
    ids_within_scope,
    selection_browse_refusal,
)
from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people
from app.core import org_context
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.modules.retrieval.allowed_scope import frozen_scope
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.agents.actions.knowledge_graph.policy_fakes import answered

DAY = 86_400_000
D10, D15, D20, D30 = (1_760_000_000_000 + n * DAY for n in (10, 15, 20, 30))
TURN = {"source_created_after_ms": D10, "source_created_before_ms": D20}
JIRA = "jira-1"
IN, OUT, FOLDER, ATTACHED, HIDDEN = "r-in", "r-out", "folder-1", "r-att", "r-hidden"
# Dominic wrote r-in and r-new; r-new was not indexed when the turn's people scope was read. Robert wrote r-out.
NEW = "r-new"


def _file(key: str, created: int, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": key, "isFile": True, "mimeType": "text/plain", "orgId": "org-1", "origin": "CONNECTOR",
        "connectorId": JIRA, "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": created, **extra,
    }


RECORDS = {
    IN: _file(IN, D15),
    NEW: _file(NEW, D15),
    OUT: _file(OUT, D30),
    HIDDEN: _file(HIDDEN, D30),
    FOLDER: {"id": FOLDER, "isFile": False, "orgId": "org-1"},
    ATTACHED: _file(ATTACHED, D30, origin="UPLOAD", connectorId="attachments_org-1"),
}
AUTHORED = {"u-dom": {IN, NEW}, "u-rob": {OUT, HIDDEN}}


def _rows(_collection: str, _field: str, ids: list[str], **_: object) -> list[dict]:
    return [RECORDS[i] for i in ids if i in RECORDS]


def _grant(_user_key: str, _org_id: str, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
    ids = frozenset(i for i in (node_ids or ()) if i and i != HIDDEN)
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


class PeopleScope:
    """The record-filter engine for the turn's people: their records that were indexed when it ran (not r-new)."""

    def __init__(self) -> None:
        self.calls = 0

    async def allowed_scope(self, *args: Any, **_: Any) -> Any:  # noqa: ANN401
        self.calls += 1
        people = {r for c in args[2]["people"] for p in c.get("ids", []) for r in AUTHORED.get(p, set())} - {NEW}
        if not people:
            return frozen_scope(early={"status": Status.EMPTY_RESPONSE.value, "message": "nothing"})
        checked = {f"v-{r}": r for r in sorted(people)}
        return frozen_scope(checked=checked, accessible=checked, record_level=True, people_filtered=True)


def _graph() -> MagicMock:
    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(side_effect=_rows)
    graph.check_access = AsyncMock(side_effect=_grant)
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
    graph.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    graph.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    graph.get_knowledge_hub_node_access = AsyncMock(return_value=None)

    async def matching(ids: list[str], _org: str, *, people: list[dict]) -> frozenset[str]:
        return frozenset(i for i in ids for ref in people for p in ref["userIds"] if i in AUTHORED.get(p, set()))

    graph.get_record_ids_matching = AsyncMock(side_effect=matching)

    async def org_node_kinds(org: str, ids: list[str]) -> dict[str, str]:
        # The gates ask only for the turn's org; every record here is of it, and "group-1" is its record group.
        assert org == "org-1", org
        return {i: "records" for i in ids if i in RECORDS} | ({"group-1": "recordGroups"} if "group-1" in ids else {})

    graph.org_node_kinds = AsyncMock(side_effect=org_node_kinds)
    return graph


def _state(*, dates: dict | None = None, person: str | None = None, attached: list[str] = ()) -> dict[str, Any]:
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": _graph(), "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": JIRA, "type": "JIRA"}], "has_knowledge": True,
        "filters": {"kb": [], **({"people": [{"roles": ["author"], "ids": [person]}]} if person else {})},
        "retrieval_service": PeopleScope(), "attachments": [{"recordId": r} for r in attached],
        **({TURN_TIME_RANGE_STATE_KEY: dates} if dates else {}),
    }


@pytest.fixture(autouse=True)
def _people_refs(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    refs = AsyncMock(side_effect=lambda _g, *, org_id, user_id, clauses: [
        {"userIds": list(c["ids"]), "personIds": [], "edgeTypes": ["AUTHORED_BY"]} for c in clauses
    ])
    monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", refs)
    return refs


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
    with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool) as make, patch(
        "app.utils.chat_helpers.record_to_message_content",
        side_effect=lambda record, *a, **k: ([{"type": "text", "text": f"content of {record['id']}"}], MagicMock()),
    ), patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=ids,
        )
    tool.coroutine.made_with = make.call_args.kwargs if make.call_args else {}
    return output, tool.coroutine


# ---------------------------------------------------------------------------
# The turn's dates
# ---------------------------------------------------------------------------


class TestDatesGate:
    async def test_records_inside_the_dates_folders_and_attachments_pass(self) -> None:
        state = _state(dates=TURN, attached=[ATTACHED])
        held = await ids_by_turn_dates(state, state["graph_provider"], "org-1", [IN, OUT, FOLDER, ATTACHED, "group-1"])
        assert held == {IN, FOLDER, ATTACHED, "group-1"}

    @pytest.mark.parametrize("node_id", ["r-other-org", "guessed-id", "group-of-org-2", "r-in\x00"])
    async def test_an_id_the_org_has_no_live_node_for_is_refused(self, node_id: str) -> None:
        # The same rule as the people gate (``org_node_kinds``): never kept for not being a record row.
        state = _state(dates=TURN)
        assert await ids_by_turn_dates(state, state["graph_provider"], "org-1", [node_id, IN]) == {IN}

    async def test_the_kinds_are_asked_for_the_turns_org_inside_it(self) -> None:
        state = _state(dates=TURN)
        bound: list[str | None] = []
        kinds = state["graph_provider"].org_node_kinds.side_effect

        async def spy(org: str, ids: list[str]) -> dict[str, str]:
            bound.append(org_context.bound_org_id())
            return await kinds(org, ids)

        state["graph_provider"].org_node_kinds = AsyncMock(side_effect=spy)
        await ids_by_turn_dates(state, state["graph_provider"], "org-1", [IN, "guessed-id"])
        assert bound == ["org-1"]

    async def test_a_trashed_attachment_is_not_exempt(self) -> None:
        state = _state(dates=TURN, attached=[ATTACHED])
        RECORDS[ATTACHED] = {**RECORDS[ATTACHED], "isDeleted": True}
        try:
            assert await ids_by_turn_dates(state, state["graph_provider"], "org-1", [ATTACHED]) == set()
        finally:
            RECORDS[ATTACHED] = {k: v for k, v in RECORDS[ATTACHED].items() if k != "isDeleted"}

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
    async def test_a_record_outside_the_dates_is_not_read_and_said_to_be_outside_the_filters(self) -> None:
        output, read = await _fetch(_state(dates=TURN), [IN, OUT])
        assert output.success
        assert read.await_args.kwargs["record_ids"] == [IN]
        assert f"content of {IN}" in output.data and f"content of {OUT}" not in output.data
        assert OUT in output.data and "outside the date filter" in output.data

    async def test_only_records_outside_the_dates_is_a_normal_answer_not_a_failure(self) -> None:
        output, read = await _fetch(_state(dates=TURN), [OUT])
        read.assert_not_awaited()
        assert output.success
        body = json.loads(output.data)
        assert body["status"] == OUTSIDE_FILTERS and body["recordIds"] == [OUT]

    async def test_a_record_the_user_cannot_read_still_reads_as_not_found(self) -> None:
        output, _ = await _fetch(_state(dates=TURN), [HIDDEN])
        assert not output.success and output.error_code == "not_found"
        assert "outside the date filter" not in output.error

    async def test_an_attachment_outside_the_dates_is_read(self) -> None:
        output, read = await _fetch(_state(dates=TURN, attached=[ATTACHED]), [ATTACHED])
        assert read.await_args.kwargs["record_ids"] == [ATTACHED]
        assert f"content of {ATTACHED}" in output.data

    @pytest.mark.parametrize("error", [PermissionVerificationUnavailableError(), RuntimeError("graph down")])
    async def test_a_refusal_that_cannot_be_explained_reads_as_try_again_not_as_missing(self, error: Exception) -> None:
        # The read that tells "outside the filters" from "not found" failed: the record is still not read, the rest
        # are, and it is said to be unreadable right now (retry), never "not available" as if it did not exist.
        with patch(
            "app.agents.actions.knowledge_graph.ops.fetch.ids_refused_by_turn_filters", AsyncMock(side_effect=error),
        ):
            output, read = await _fetch(_state(dates=TURN), [IN, OUT])
        assert read.await_args.kwargs["record_ids"] == [IN]
        assert output.success and f"content of {IN}" in output.data and f"content of {OUT}" not in output.data
        assert OUT in output.data and "could not be read right now" in output.data
        assert "outside the filters" not in output.data and "not available to you" not in output.data

    async def test_only_refusals_that_cannot_be_explained_fail_without_reading_as_not_found(self) -> None:
        with patch(
            "app.agents.actions.knowledge_graph.ops.fetch.ids_refused_by_turn_filters",
            AsyncMock(side_effect=PermissionVerificationUnavailableError()),
        ):
            output, read = await _fetch(_state(dates=TURN), [OUT])
        read.assert_not_awaited()
        assert not output.success and output.error_code != "not_found"
        assert "could not be read right now" in output.error and "outside the filters" not in output.error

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


class TestNavigateUnderFilters:
    async def _open(self, state: dict[str, Any], record_id: str) -> tuple[bool, str]:
        with patch(
            "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
            new=AsyncMock(return_value=_opened(record_id)),
        ):
            return answered(await KnowledgeGraph(state=state).navigate(node_id=record_id))

    async def test_opening_a_record_outside_the_dates_says_so_and_is_not_a_failure(self) -> None:
        assert await self._open(_state(dates=TURN), OUT) == (True, OUTSIDE_DATE_FILTER_MESSAGE)

    async def test_opening_a_record_outside_the_people_says_so_and_is_not_a_failure(self) -> None:
        assert await self._open(_state(person="u-dom"), OUT) == (True, OUTSIDE_PEOPLE_FILTER_MESSAGE)

    async def test_a_record_the_user_cannot_read_still_reads_as_not_found(self) -> None:
        assert await self._open(_state(person="u-dom"), HIDDEN) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_a_record_inside_the_dates_opens(self) -> None:
        ok, text = await self._open(_state(dates=TURN), IN)
        assert ok and text != OUTSIDE_DATE_FILTER_MESSAGE


# ---------------------------------------------------------------------------
# The turn's people
# ---------------------------------------------------------------------------


class TestPeopleScopeMisses:
    async def test_a_record_by_the_people_indexed_after_the_scope_was_read_is_admitted(self, _people_refs) -> None:
        state = _state(person="u-dom")
        graph = state["graph_provider"]
        assert await ids_by_turn_people(state, graph, "org-1", [IN, NEW, OUT, FOLDER]) == {IN, NEW, FOLDER}
        # Asked about only the records the scope missed, and the people are resolved once per turn.
        assert await ids_by_turn_people(state, graph, "org-1", [NEW]) == {NEW}
        assert [c.args[0] for c in graph.get_record_ids_matching.await_args_list] == [[NEW, OUT], [NEW]]
        assert _people_refs.await_count == 1
        assert state["retrieval_service"].calls == 1

    async def test_people_that_cannot_be_read_fail_closed(self) -> None:
        state = _state(person="u-dom")
        state["graph_provider"].get_record_ids_matching = AsyncMock(side_effect=RuntimeError("graph down"))
        with pytest.raises(PermissionVerificationUnavailableError):
            await ids_by_turn_people(state, state["graph_provider"], "org-1", [NEW])

    async def test_a_turn_without_people_asks_nothing(self) -> None:
        state = _state()
        assert await ids_by_turn_people(state, state["graph_provider"], "org-1", [IN, NEW]) is None
        state["graph_provider"].get_record_ids_matching.assert_not_awaited()

    async def test_people_naming_no_one_in_the_org_admit_nothing_more(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", AsyncMock(return_value=None))
        state = _state(person="u-dom")
        assert await ids_by_turn_people(state, state["graph_provider"], "org-1", [NEW]) == set()


class TestFetchUnderPeople:
    async def test_a_record_by_the_people_not_indexed_when_the_turn_began_is_read(self) -> None:
        output, read = await _fetch(_state(person="u-dom"), [NEW])
        assert read.await_args.kwargs["record_ids"] == [NEW]
        assert output.success and f"content of {NEW}" in output.data

    async def test_a_record_outside_the_people_is_said_to_be_outside_the_filters_not_missing(self) -> None:
        output, read = await _fetch(_state(person="u-dom"), [OUT])
        read.assert_not_awaited()
        assert output.success and json.loads(output.data)["status"] == OUTSIDE_FILTERS


# ---------------------------------------------------------------------------
# Who may be told a record is outside the filters
# ---------------------------------------------------------------------------

CALLER = "caller-1"


def _on_behalf(state: dict[str, Any]) -> dict[str, Any]:
    """A service-account run for a person who cannot open r-out or r-new (the reader can)."""
    graph = state["graph_provider"]

    async def user(*args: object, **kwargs: object) -> dict:
        return {"_key": "ckey" if CALLER in (*args, kwargs.get("user_id")) else "ukey"}

    def grant(user_key: str, _org_id: str, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
        ids = frozenset(i for i in (node_ids or ()) if i and i != HIDDEN and not (user_key == "ckey" and i in (OUT, NEW)))
        return AccessCheck(node_ids=ids, node_ids_in_scope=ids)

    graph.get_user_by_user_id = AsyncMock(side_effect=user)
    graph.check_access = AsyncMock(side_effect=grant)
    state["user_info"] = {"callerUserId": CALLER}
    return state


async def _open(state: dict[str, Any], record_id: str) -> tuple[bool, str]:
    with patch(
        "app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate",
        new=AsyncMock(return_value=_opened(record_id)),
    ):
        return answered(await KnowledgeGraph(state=state).navigate(node_id=record_id))


class TestWhoIsTold:
    async def test_a_record_the_caller_cannot_open_reads_as_not_found_on_navigate(self) -> None:
        assert await _open(_on_behalf(_state(dates=TURN)), OUT) == (False, NODE_NOT_FOUND_MESSAGE)
        assert await _open(_on_behalf(_state(person="u-dom")), OUT) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_a_record_the_caller_can_open_is_still_said_to_be_outside(self) -> None:
        state = _on_behalf(_state(dates=TURN))
        state["user_info"] = {"callerUserId": "someone-else"}
        assert await _open(state, OUT) == (True, OUTSIDE_DATE_FILTER_MESSAGE)

    async def test_the_people_lookup_admits_nothing_the_caller_cannot_open(self) -> None:
        state = _on_behalf(_state(person="u-dom"))
        assert await ids_by_turn_people(state, state["graph_provider"], "org-1", [NEW]) == set()

    async def test_a_switched_off_demo_record_reads_as_not_found(self) -> None:
        state = _state(dates=TURN)
        state[EXCLUDED_APP_IDS_STATE_KEY] = frozenset({JIRA})
        assert await _open(state, OUT) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_a_caller_lookup_that_fails_is_unavailable_not_not_found(self) -> None:
        state = _on_behalf(_state(dates=TURN))
        ukey = AsyncMock(return_value={"_key": "ukey"})

        async def user(user_id: str, **_: object) -> dict:
            if user_id == CALLER:
                raise RuntimeError("graph down")
            return await ukey()

        state["graph_provider"].get_user_by_user_id = AsyncMock(side_effect=user)
        # Raised as for any scope outage (the tool layer answers it as unavailable), never read as "not found".
        with pytest.raises(PermissionVerificationUnavailableError):
            await _open(state, OUT)


class TestSelectedRecordUnderFilters:
    async def test_a_selected_record_outside_the_dates_is_refused_before_listing(self) -> None:
        state = _state(dates=TURN)
        state["filters"] = {"recordGroups": ["group-1"]}
        with patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [])),
        ):
            assert await selection_browse_refusal(
                state, state["graph_provider"], "ukey", "org-1", OUT,
            ) == OUTSIDE_DATE_FILTER_MESSAGE
            assert await selection_browse_refusal(state, state["graph_provider"], "ukey", "org-1", IN) is None


class TestNavigateByLink:
    async def test_a_link_to_a_readable_record_outside_the_dates_says_so(self) -> None:
        resolver = MagicMock()
        resolver.resolve_many = AsyncMock(return_value=SimpleNamespace(matches=[SimpleNamespace(id=OUT)]))
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver", return_value=resolver):
            assert await KnowledgeGraph(state=_state(dates=TURN)).navigate(node_id="ABC-12") == (
                True, OUTSIDE_DATE_FILTER_MESSAGE,
            )

    async def test_a_link_to_a_record_the_user_cannot_open_finds_nothing(self) -> None:
        resolver = MagicMock()
        resolver.resolve_many = AsyncMock(return_value=SimpleNamespace(matches=[SimpleNamespace(id=HIDDEN)]))
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver", return_value=resolver):
            ok, text = answered(await KnowledgeGraph(state=_state(dates=TURN)).navigate(node_id="ABC-12"))
        assert not ok and text != OUTSIDE_DATE_FILTER_MESSAGE


class TestWholeReadOfAnAnswerThatReadNothing:
    @pytest.mark.parametrize("body", [
        {"status": OUTSIDE_FILTERS, "recordIds": [OUT], "message": "outside"},
        {"status": "index_not_ready", "records": [{"recordId": OUT, "name": "Runbook", "indexingStatus": "QUEUED"}]},
    ])
    async def test_the_prefetch_keeps_the_hint_and_never_pastes_the_answer(self, body: dict) -> None:
        import logging

        from app.agents.agent_loop.private_turn import WHOLE_READ_TARGET_STATE_KEY
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, read_whole_target

        context = SimpleNamespace(tool_state={WHOLE_READ_TARGET_STATE_KEY: OUT}, attachment_image_blocks=[])
        goal = SimpleNamespace(attachment_text="", constraints=[])
        output = SimpleNamespace(success=True, data=json.dumps(body))
        with patch("app.agents.actions.knowledge_graph.ops.fetch.execute_fetch_record",
                   AsyncMock(return_value=(output, None))), \
             patch("app.agents.agent_loop.private_turn.shrink_history_for_read", AsyncMock(return_value=False)):
            await read_whole_target(context, goal, log=logging.getLogger("test"))
        assert goal.attachment_text == WHOLE_DOCUMENT_HINT


class TestSlackThreadUnderDates:
    async def test_thread_records_outside_the_dates_are_not_returned(self) -> None:
        from app.utils.fetch_slack_thread import _within_scope

        state = _state(dates=TURN)
        with patch("app.harness.knowledge.scope_overlay.published_within_scope", AsyncMock(return_value=set())):
            assert await _within_scope(state["graph_provider"], {IN, OUT}, "user-1", "org-1", state) == {IN}

    async def test_a_publication_lifts_the_place_scope_but_not_the_dates(self) -> None:
        from app.utils.fetch_slack_thread import _within_scope

        state = _state(dates=TURN)
        state["filters"] = {"recordGroups": ["group-1"]}
        with patch(
            "app.harness.knowledge.scope_overlay.published_within_scope", AsyncMock(return_value={IN, OUT}),
        ), patch(
            "app.agents.actions.knowledge_graph.ops.scope.ids_within_scope", AsyncMock(return_value=set()),
        ):
            assert await _within_scope(state["graph_provider"], {IN, OUT}, "user-1", "org-1", state) == {IN}


class TestNamesBesideARecordUnderDates:
    """A record read under a dated turn names its linked records (a Jira issue, a pull request) only inside the dates."""

    async def test_the_check_holds_to_the_people_and_the_dates(self) -> None:
        state = _state(dates=TURN, person="u-dom")
        graph = state["graph_provider"]
        assert await ids_by_turn_filters(state, graph, "org-1", [IN, NEW, OUT, FOLDER]) == {IN, NEW, FOLDER}
        dated = _state(dates=TURN)
        assert await ids_by_turn_filters(dated, dated["graph_provider"], "org-1", [IN, OUT, FOLDER]) == {IN, FOLDER}
        plain = _state()
        assert await ids_by_turn_filters(plain, plain["graph_provider"], "org-1", [IN, OUT]) is None

    async def test_fetch_record_names_no_linked_record_outside_the_dates(self) -> None:
        _, read = await _fetch(_state(dates=TURN), [IN])
        assert await read.made_with["admit_ids"]([IN, OUT, FOLDER]) == {IN, FOLDER}

    async def test_a_slack_thread_names_no_linked_record_outside_the_dates(self) -> None:
        from app.utils.fetch_slack_thread import _turn_admission

        state = _state(dates=TURN)
        assert await _turn_admission(state, state["graph_provider"], "org-1")([IN, OUT]) == {IN}

    async def test_navigate_names_no_linked_record_outside_the_dates(self) -> None:
        keep = AsyncMock()
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.keep_context_blocks_inside_connection", keep):
            assert (await _open(_state(dates=TURN), IN))[0]
        assert await keep.await_args.kwargs["admit_ids"]([IN, OUT]) == {IN}


async def _lookup(state: dict[str, Any], left_out: dict[str, list[str]]) -> tuple[bool, str]:
    from app.agents.actions.knowledge_graph.models import LookupResult

    resolver = MagicMock()
    resolver.left_out = left_out
    resolver.resolve_many = AsyncMock(return_value=LookupResult(
        matches=[], ambiguous=False, not_found_identifiers=list(left_out),
    ))
    catalog = MagicMock()
    catalog.is_empty.return_value = False
    with patch("app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver", return_value=resolver), patch(
        "app.agents.actions.knowledge_graph.knowledge_graph.ConnectorCatalog.build", AsyncMock(return_value=catalog),
    ):
        return await KnowledgeGraph(state=state).lookup_record(["ABC-12"])


class TestLookupUnderFilters:
    async def test_a_readable_match_outside_the_dates_is_said_to_be_outside_the_filters(self) -> None:
        ok, text = await _lookup(_state(dates=TURN), {"ABC-12": [OUT]})
        assert ok and OUTSIDE_DATE_FILTER_MESSAGE in text and "Not found" not in text

    async def test_a_match_the_user_cannot_open_still_reads_as_not_found(self) -> None:
        ok, text = await _lookup(_state(dates=TURN), {"ABC-12": [HIDDEN]})
        assert ok and OUTSIDE_DATE_FILTER_MESSAGE not in text and "Not found" in text

    async def test_a_match_the_caller_cannot_open_still_reads_as_not_found(self) -> None:
        ok, text = await _lookup(_on_behalf(_state(dates=TURN)), {"ABC-12": [OUT]})
        assert ok and OUTSIDE_DATE_FILTER_MESSAGE not in text


class TestOneUncheckableExplanation:
    async def test_the_other_records_are_still_read(self) -> None:
        with patch(
            "app.agents.actions.knowledge_graph.ops.fetch.ids_refused_by_turn_filters",
            AsyncMock(side_effect=PermissionVerificationUnavailableError()),
        ):
            output, read = await _fetch(_state(dates=TURN), [IN, OUT])
        assert output.success and read.await_args.kwargs["record_ids"] == [IN]
        assert f"content of {IN}" in output.data and "outside the date filter" not in output.data
