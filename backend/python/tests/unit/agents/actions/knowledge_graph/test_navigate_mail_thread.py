"""Opening a mail with ``navigate`` lists the mails before and after it in its thread, and names the call that reads them."""
from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.navigator import GraphNavigator
from app.config.constants.arangodb import RecordRelations
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from harness_core.context.results import RESULT_CAP_STATE, result_batch
from tests.support.mail_threads import ORG, ROOT, USER, MailGraph
from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
    _make_knowledge_hub_response,
    _make_state,
)

DAY = 86_400_000
JAN_1 = 1_767_225_600_000  # 2026-01-01T00:00:00Z
SIBLING = RecordRelations.SIBLING.value


def _thread_of(mails: int) -> MailGraph:
    graph = MailGraph()
    for i in range(mails):
        graph.add(f"m{i:02d}", JAN_1 + i * DAY, index=ROOT + "B" * i, indexingStatus="COMPLETED")
    return graph


async def _open(graph: MailGraph, node_id: str, *, sub_type: str = "MAIL", linked: list[dict[str, Any]] = (),
                **state_extra: object) -> tuple[bool, str, AsyncMock]:
    state = _make_state(enable_record_id_shortening=False, **state_extra)
    gp = state["graph_provider"]
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-1"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value={
        "id": node_id, "name": f"Mail {node_id}", "nodeType": "record", "subType": sub_type, "connector": "OUTLOOK_PERSONAL",
        "indexingStatus": "COMPLETED",
    })
    gp.get_record_by_id = AsyncMock(return_value=None)
    gp.get_linked_records = AsyncMock(return_value=list(linked))
    for name in ("get_document", "get_documents_paginated", "get_records_by_record_ids", "check_access",
                 "org_node_kinds", "get_nodes_by_field_in"):
        setattr(gp, name, getattr(graph, name))
    graph.get_user_by_user_id = gp.get_user_by_user_id
    page = _make_knowledge_hub_response(items=[], total=0)
    page.breadcrumbs = []
    with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=AsyncMock(return_value=page)):
        ok, text = await KnowledgeGraph(state=state).navigate(node_id=node_id)
    return ok, text, gp.get_linked_records


def _related(text: str) -> list[str]:
    lines = text.split("Related:", 1)[1].split("Next:", 1)[0].splitlines() if "Related:" in text else []
    return [line for line in lines if "record_id=" in line]


async def test_the_mails_around_it_are_listed_in_order_with_sender_and_date() -> None:
    ok, text, linked = await _open(_thread_of(3), "m01")
    before, after = _related(text)
    assert ok
    assert "record_id=m00" in before and "earlier in this mail thread" in before and "url=/record/m00" in before
    assert "record_id=m02" in after and "later in this mail thread" in after
    assert "From: m00@x.io" in text and "2026-01-01" in text and "2026-01-03" in text
    assert SIBLING not in linked.await_args.kwargs["relation_types"], "its links would name the same mails twice"


async def test_the_next_step_reads_the_thread_in_order() -> None:
    _, text, _ = await _open(_thread_of(3), "m01")
    assert 'knowledgegraph__fetch_record(record_ids=["m00", "m01", "m02"]) to read this mail thread in order' in text


async def test_a_long_thread_lists_the_nearest_mails_and_says_how_to_go_on() -> None:
    _, text, _ = await _open(_thread_of(20), "m10")
    rows = _related(text)
    assert [r.split("record_id=")[1][:3] for r in rows] == [f"m{i:02d}" for i in (*range(5, 10), *range(11, 16))]
    assert "open it for the mails before it" in rows[0] and "open it for the mails after it" in rows[-1]
    assert not any("open it for" in r for r in rows[1:-1])
    # One read takes at most 8 records: the nearest ones.
    ids = ", ".join(f'"m{i:02d}"' for i in range(6, 14))
    assert f"fetch_record(record_ids=[{ids}]) to read this mail thread" in text


@pytest.mark.parametrize("opened", ["m00", "m02"])
async def test_the_first_and_the_last_mail_list_one_side(opened: str) -> None:
    _, text, _ = await _open(_thread_of(3), opened)
    side = "later" if opened == "m00" else "earlier"
    assert len(_related(text)) == 2 and all(f"{side} in this mail thread" in r for r in _related(text))


async def test_a_mail_alone_in_its_thread_keeps_its_links_and_names_no_thread() -> None:
    link = {"id": "doc-1", "name": "Plan", "recordType": "FILE", "relationshipType": "LINKED_TO"}
    _, text, linked = await _open(_thread_of(1), "m00", linked=[link])
    assert SIBLING in linked.await_args.kwargs["relation_types"]
    assert "record_id=doc-1" in text and "mail thread" not in text


async def test_the_next_step_names_only_the_mails_there_was_room_for() -> None:
    with result_batch(1, 200_000):
        _, text, _ = await _open(_thread_of(12), "m05", **{RESULT_CAP_STATE: 1_200})
    assert "not shown here for lack of room" in text
    listed = set(re.findall(r"record_id=(m\d\d)", text))
    named = set(re.findall(r"m\d\d", text.rsplit("Next:", 1)[1]))
    assert listed and named <= listed | {"m05"}


async def test_other_links_of_the_mail_come_after_its_thread() -> None:
    link = {"id": "doc-1", "name": "Plan", "recordType": "FILE", "relationshipType": "LINKED_TO"}
    _, text, _ = await _open(_thread_of(2), "m00", linked=[link])
    assert ["record_id=m01" in _related(text)[0], "record_id=doc-1" in _related(text)[1]] == [True, True]


async def test_a_mail_the_reader_cannot_open_is_not_named() -> None:
    graph = _thread_of(2)
    graph.add("secret", JAN_1 + DAY // 2, readable=False)
    _, text, _ = await _open(graph, "m00")
    assert "secret" not in text and "record_id=m01" in text


async def test_the_copy_of_a_mail_the_turn_may_name_is_the_one_listed() -> None:
    graph = _thread_of(1)
    graph.add("sent", JAN_1 + DAY, header="<note-to-self>")
    graph.add("received", JAN_1 + DAY + 1, header="<note-to-self>")

    async def nameable(*_: object, related_ids: list[str], **__: object) -> tuple[None, set[str], set[str]]:
        return None, set(), set(related_ids) - {"sent"}

    with patch("app.agents.actions.knowledge_graph.knowledge_graph.navigation_nameable_ids", new=nameable):
        _, text, _ = await _open(graph, "m00")
    assert ["record_id=received" in r for r in _related(text)] == [True]


async def test_a_turns_dates_hold_the_thread_too() -> None:
    turn = {"source_created_after_ms": JAN_1 + DAY, "source_created_before_ms": JAN_1 + 2 * DAY}
    _, text, _ = await _open(_thread_of(5), "m01", **{TURN_TIME_RANGE_STATE_KEY: turn})
    assert ["record_id=m02" in r for r in _related(text)] == [True]


async def test_a_record_that_is_not_a_mail_reads_no_thread() -> None:
    graph = _thread_of(2)
    graph.get_documents_paginated = AsyncMock(return_value=[])  # type: ignore[method-assign]
    ok, text, _ = await _open(graph, "m00", sub_type="TICKET")
    assert ok and "mail thread" not in text
    graph.get_documents_paginated.assert_not_awaited()


async def test_a_thread_that_cannot_be_read_leaves_the_mails_links() -> None:
    graph = _thread_of(2)
    graph.get_documents_paginated = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    link = {"id": "m01", "name": "Mail m01", "recordType": "MAIL", "relationshipType": SIBLING}
    ok, text, linked = await _open(graph, "m00", linked=[link])
    assert ok and "record_id=m01" in text and SIBLING in linked.await_args.kwargs["relation_types"]


async def test_an_access_check_that_cannot_answer_fails_the_call() -> None:
    graph = _thread_of(2)
    graph.check_access = AsyncMock(side_effect=PermissionVerificationUnavailableError("graph down"))  # type: ignore[attr-defined]
    ok, text, _ = await _open(graph, "m00")
    assert not ok and "m01" not in text


async def test_a_connections_limit_that_cannot_be_checked_fails_the_call() -> None:
    within = AsyncMock(side_effect=HTTPException(503, "try again"))
    with pytest.raises(HTTPException):
        await GraphNavigator(_thread_of(2), USER, "user-key", ORG)._thread_rows("m00", None, within)  # type: ignore[arg-type]
