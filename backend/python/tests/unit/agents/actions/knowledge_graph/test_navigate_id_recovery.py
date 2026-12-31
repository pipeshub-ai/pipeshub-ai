"""A node_id that opens nothing gets navigate's reply pointed back at the ids the model was shown.

A model asked navigate three times for a bucket whose id it had copied with two characters swapped. The bucket had
only been printed on the `Path:` line of earlier listings, and the reply said no more than that nothing has that id.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.tools.base import ToolOutput
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import NavigationView, NodeRef, NodeRow
from app.agents.actions.knowledge_graph.ops import id_recovery
from app.agents.actions.knowledge_graph.ops.entity_filters import remember_record_groups
from app.agents.actions.knowledge_graph.ops.scope import (
    NODE_NOT_FOUND_MESSAGE,
    SELECTION_OUTSIDE_MESSAGE,
)
from app.modules.agents.qna.chat_state import remember_record_ids, remember_shown_nodes
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.services.graph_db.interface.graph_db_provider import AccessCheck

APP = "ad8eb47f-b36b-4341-b775-a74dc4c1a833"
BUCKET = "6cd428e5-abf9-4b4f-86dc-f4bf029d53b7"
MISTYPED = "6cd428e5-ab9f-4b4f-86dc-f4bf029d53b7"
FOLDER = "13761eb7-4103-46e6-af62-f4c5f30232ca"
FILE = "860dd3da-1f3c-4de6-a511-0200f77f43ca"
CLOSEST = f"The closest to the id you used is {BUCKET} (test-bucket)."


def _state(*, unreadable: frozenset[str] = frozenset(), outside: frozenset[str] = frozenset(), **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    async def check_access(_user_key: str, _org_id: str, *, node_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
        readable = frozenset(node_ids) - unreadable
        return AccessCheck(node_ids=readable, node_ids_in_scope=readable - outside)

    graph = AsyncMock()
    graph.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    graph.check_access = AsyncMock(side_effect=check_access)
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": graph, "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": APP, "type": "S3"}], **extra,
    }


def _nothing() -> NavigationView:
    return NavigationView(
        current=None, breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None,
        connector=None,
    )


def _folder_view(*rows: NodeRow, placeholder_bucket: bool = False) -> NavigationView:
    return _nothing().model_copy(update={
        "breadcrumbs": [
            NodeRef(id=APP, name="S3", node_type="app", sub_type=None, is_record=False),
            NodeRef(
                id=BUCKET, name="test-bucket", node_type="recordGroup", sub_type=None, is_record=False,
                is_placeholder=placeholder_bucket,
            ),
        ],
        "current": NodeRef(id=FOLDER, name="KB", node_type="folder", sub_type=None, is_record=True),
        "rows": list(rows),
    })


def _file(node_id: str = FILE, name: str = "Terms.docx") -> NodeRow:
    return NodeRow(id=node_id, name=name, node_type="record", sub_type="FILE", is_record=True, has_children=False, detail=None)


async def _navigate(state: dict[str, Any], node_id: str, view: NavigationView) -> tuple[bool, str]:
    with patch("app.agents.actions.knowledge_graph.navigator.GraphNavigator.navigate", new=AsyncMock(return_value=view)):
        answer = await KnowledgeGraph(state=state).navigate(node_id=node_id)
    if isinstance(answer, ToolOutput):
        assert answer.error_code == "not_found"
        return answer.success, str(answer.error)
    success, text = answer
    assert success, "a refusal is a ToolOutput with its code"
    return success, text


class TestTheReplyForAnUnknownId:
    async def test_a_bucket_seen_only_on_a_path_is_named_when_its_id_is_mistyped(self) -> None:
        state = _state()
        opened, listing = await _navigate(state, FOLDER, _folder_view(_file()))
        assert opened and BUCKET in listing

        success, text = await _navigate(state, MISTYPED, _nothing())

        assert not success
        assert text.startswith(NODE_NOT_FOUND_MESSAGE)
        assert CLOSEST in text
        assert text.count("No item this user can open") == 1 and "No record you can read" not in text
        assert f"- {FOLDER} (KB)" in text and f"- {FILE} (Terms.docx)" in text

    async def test_it_is_named_after_a_long_listing_of_files(self) -> None:
        state = _state()
        files = [_file(f"{i:08x}-0000-4000-8000-{i:012x}", f"file {i}") for i in range(60)]
        await _navigate(state, FOLDER, _folder_view(*files))
        _, text = await _navigate(state, MISTYPED, _nothing())
        assert CLOSEST in text and f"- {BUCKET} (test-bucket)" in text
        assert text.count("\n- ") == id_recovery.MAX_LISTED_RECORDS

    async def test_a_mistyped_file_is_named_though_many_groups_were_shown(self) -> None:
        state = _state()
        remember_record_ids(state, [FILE], names={FILE: "Terms.docx"})
        remember_shown_nodes(state, {f"{i:08x}-0000-4000-8000-{i:012x}": f"group {i}" for i in range(60)})
        _, text = await _navigate(state, FILE[:-2] + "ac", _nothing())
        assert f"- {FILE} (Terms.docx)" in text
        assert f"The closest to the id you used is {FILE} (Terms.docx)." in text

    @pytest.mark.parametrize("between", [5, 40])
    async def test_two_equally_close_ids_name_neither_however_long_the_list(self, between: int) -> None:
        state = _state()
        twins = [BUCKET[:-1] + "1", BUCKET[:-1] + "2"]
        others = [f"{i:08x}-0000-4000-8000-{i:012x}" for i in range(between)]
        remember_shown_nodes(state, dict.fromkeys([twins[0], *others, twins[1]], "group"))
        _, text = await _navigate(state, BUCKET[:-1] + "3", _nothing())
        assert f"- {twins[0]} (group)" in text and "closest" not in text

    async def test_a_conversation_that_showed_nothing_gets_the_plain_message(self) -> None:
        assert await _navigate(_state(), MISTYPED, _nothing()) == (False, NODE_NOT_FOUND_MESSAGE)

    async def test_short_ids_are_offered_as_they_were_shown(self) -> None:
        state = _state(enable_record_id_shortening=True)
        await _navigate(state, FOLDER, _folder_view(_file()))
        short = state["record_id_shortener"].shorten_if_known(BUCKET)
        assert short != BUCKET
        _, text = await _navigate(state, MISTYPED, _nothing())
        assert f"The closest to the id you used is {short} (test-bucket)." in text


class TestWhatMayBeListed:
    async def test_an_id_the_person_can_no_longer_open_is_not(self) -> None:
        state = _state(unreadable=frozenset({BUCKET}))
        remember_shown_nodes(state, {APP: "S3", BUCKET: "test-bucket"})
        _, text = await _navigate(state, MISTYPED, _nothing())
        assert f"- {APP} (S3)" in text
        assert BUCKET not in text and "test-bucket" not in text and "closest" not in text

    async def test_a_missing_id_and_one_that_may_not_be_read_get_the_same_reply(self) -> None:
        replies = []
        for unreadable in (frozenset(), frozenset({MISTYPED})):
            state = _state(unreadable=unreadable)
            remember_shown_nodes(state, {BUCKET: "test-bucket"})
            replies.append(await _navigate(state, MISTYPED, _nothing()))
        assert replies[0] == replies[1]

    async def test_an_id_outside_the_selection_is_not_and_the_refusal_still_points_back(self) -> None:
        state = _state(outside=frozenset({MISTYPED, APP}), filters={"recordGroups": [BUCKET]})
        remember_shown_nodes(state, {APP: "S3", BUCKET: "test-bucket"})
        scopes = ({}, [object()])
        with patch("app.modules.retrieval.selection_scope.resolve_request_scopes", new=AsyncMock(return_value=scopes)):
            success, text = await _navigate(state, MISTYPED, _nothing())
        assert not success and text.startswith(SELECTION_OUTSIDE_MESSAGE)
        assert CLOSEST in text and APP not in text

    async def test_a_placeholders_name_is_not(self) -> None:
        state = _state()
        await _navigate(state, FOLDER, _folder_view(_file(), placeholder_bucket=True))
        _, text = await _navigate(state, MISTYPED, _nothing())
        assert "test-bucket" not in text

    @pytest.mark.parametrize("failure", ["error", "slow"])
    async def test_a_check_that_fails_or_hangs_lists_nothing(self, failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
        state = _state()
        remember_shown_nodes(state, {BUCKET: "test-bucket"})

        async def check(*_: object, **__: object) -> set[str]:
            if failure == "slow":
                await asyncio.Event().wait()
            raise RuntimeError("graph down")

        monkeypatch.setattr(id_recovery, "_NODES_SECONDS", 0.01)
        monkeypatch.setattr("app.agents.actions.knowledge_graph.ops.scope.ids_the_user_can_read", check)
        async with asyncio.timeout(20):  # its own limit must end the wait, not this one
            hint = await id_recovery.unknown_node_hint(state, state["graph_provider"], "user-key-1", "org-1", MISTYPED)
        assert hint == ""

    async def test_a_switched_off_demo_app_and_its_records_are_not(self) -> None:
        state = _state(**{EXCLUDED_APP_IDS_STATE_KEY: frozenset({APP})})
        state["graph_provider"].get_nodes_by_field_in = AsyncMock(
            return_value=[{"id": FILE, "connectorId": APP}, {"id": FOLDER, "connectorId": "other"}],
        )
        remember_record_ids(state, [FILE, FOLDER], names={FILE: "Demo file", FOLDER: "KB"})
        remember_shown_nodes(state, {APP: "Demo"})
        _, text = await _navigate(state, FILE[:-2] + "ac", _nothing())
        assert f"- {FOLDER} (KB)" in text
        assert "Demo" not in text and FILE not in text and APP not in text


class TestRememberShownNodes:
    def test_the_first_id_of_the_latest_call_is_the_most_recent(self) -> None:
        state: dict[str, Any] = {}
        remember_shown_nodes(state, {"a": "A", "b": "B"})
        remember_shown_nodes(state, {"c": "C", "": "no id"})
        assert list(state["known_node_names"]) == ["b", "a", "c"]

    def test_a_group_shown_again_without_its_name_keeps_it(self) -> None:
        state: dict[str, Any] = {}
        remember_shown_nodes(state, {BUCKET: "test-bucket"})
        remember_record_groups(state, [BUCKET, APP])
        assert state["known_node_names"] == {BUCKET: "test-bucket", APP: ""}

    def test_fetch_is_not_offered_what_it_cannot_read(self) -> None:
        state: dict[str, Any] = {}
        remember_shown_nodes(state, {BUCKET: "test-bucket"})
        assert "known_record_names" not in state and "known_record_ids" not in state
