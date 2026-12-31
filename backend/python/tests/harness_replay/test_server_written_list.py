"""A long list in an answer, written by the server (``agents/agent_loop/server_lists.py``), through the whole chat turn.

The model is scripted and reads what the tool answers: it writes the marker the reply offers it, or, offered none, copies
the rows of the page it was shown, as it does without the server. Between the model and the graph everything is the
product's: the loop, ``find_records`` with its engine and access check, the live stream, the numbering of citations and
what is saved with the answer.
"""

# ruff: noqa: ANN401 - stand-ins for the product's own signatures

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.agents.agent_loop.server_lists import SERVER_WRITTEN_LISTS_ENV_VAR
from app.modules.retrieval.entity_permissions import EntityAccessContext
from harness_core.testing import ModelScript
from harness_core.testing.model_script import ErrorSpec, Reply, ToolCallSpec, Turn
from tests.contracts.golden_support import FRONTEND, ORG_ID, USER_ID
from tests.harness_replay import legacy_driver
from tests.harness_replay.legacy_driver import RUN_ID, DriveSpec
from tests.harness_replay.world import Doc, WorldFixtures
from tests.unit.modules.retrieval.record_query_conformance.graph import Node, WorkGraph

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness_core.testing.model_types import ModelRequest

_FIND = "knowledgegraph__find_records"
_OFFERED = re.compile(r"^\[\[list (L\d+-[0-9a-f]{4}) .*\]\]$", re.MULTILINE)
_HIDDEN = "Not for the asker"


@dataclass
class _Tickets(WorkGraph):
    """Tickets of one tracker, newest first; the asker can open all but the hidden ones."""

    titles: dict[int, str] = field(default_factory=dict)

    def fill(self, count: int) -> _Tickets:
        for i in range(count):
            title = self.titles.get(i, f"Rework part {i}")
            self.add(Node(f"rec-{i:04d}", f"[ENG-{i}] {title}", state="in_progress", updated=1_800_000_000_000 - i))
        for i in range(5):
            self.add(Node(f"hidden-{i}", f"[ENG-9{i}9] {_HIDDEN}", state="in_progress", updated=1_800_000_100_000 + i), readable=False)
        return self

    async def get_records_by_record_ids(self, record_ids: list[str], org_id: str) -> list[dict[str, Any]]:
        self.calls.append("cite")
        return [{
            "_key": n.id, "id": n.id, "orgId": org_id, "recordName": n.name, "record_name": n.name, "recordType": n.record_type,
            "origin": "CONNECTOR", "connectorName": "JIRA", "connectorId": n.connector_id, "version": 1,
            "mimeType": "application/blocks", "virtualRecordId": f"v-{n.id}",
        } for i in record_ids if (n := self.nodes.get(i)) is not None and i in self.readable]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Tickets]:
    def build(count: int, **titles: str) -> _Tickets:
        tickets = _Tickets(titles={int(k[1:]): v for k, v in titles.items()}).fill(count)
        own = legacy_driver._graph_provider

        def graph_provider(*args: Any, **kwargs: Any) -> Any:
            graph = own(*args, **kwargs)
            for name in ("get_record_query_candidates", "get_record_query_rows", "get_knowledge_hub_access_v3", "check_access",
                         "get_role_carriers", "get_records_by_record_ids"):
                setattr(graph, name, AsyncMock(side_effect=getattr(tickets, name)))
            return graph

        monkeypatch.setattr(legacy_driver, "_graph_provider", graph_provider)
        return tickets

    async def access(_state: Any) -> EntityAccessContext:
        return EntityAccessContext(
            org_id=ORG_ID, user_key=USER_ID, app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"tracker"}),
            record_group_ids=frozenset(), app_names={"tracker": "Tracker"},
        )

    async def policy(tool_state: Any) -> KnowledgeGraphPolicy:
        return tool_state.setdefault(KNOWLEDGE_GRAPH_POLICY_STATE_KEY, KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True))

    monkeypatch.setattr("app.agents.actions.knowledge_graph.ops.record_query.load_entity_access_context", access)
    monkeypatch.setattr("app.agents.agent_loop.factory.decide_knowledge_graph_policy", policy)
    monkeypatch.setattr("app.agents.actions.knowledge_graph.listing_citations.resolve_frontend_url", AsyncMock(return_value=FRONTEND))
    monkeypatch.setenv(SERVER_WRITTEN_LISTS_ENV_VAR, "true")
    return build


def _asks(**arguments: Any) -> Turn:
    where = [{"field": "record_type", "in": ["TICKET"]}]
    return Turn(reply=Reply(tool_calls=[ToolCallSpec(name=_FIND, args={"where": where, "limit": 50, **arguments})]))


def _tool_replies(request: ModelRequest) -> list[str]:
    return [m.text for m in request.messages if m.role == "tool"]


def _lists_them(request: ModelRequest, *, chunk: int = 7, after: str = "\n\nThat is all.") -> Reply:
    """What a model does: the marker where one is offered; else the rows it can see."""
    reply = _tool_replies(request)[-1]
    total = re.search(r"Total: (\d+)", reply)[1]
    if offered := _OFFERED.search(reply):
        text = f"There are **{total} tickets**:\n\n[[list {offered[1]} | key=Key | title=Title | state_category=State]]{after}"
    else:
        rows = [json.loads(line[2:]) for line in reply.splitlines() if line.startswith('- {"title"')]
        text = f"There are **{total} tickets**:\n\n" + "\n".join(f"- {r['title']} [source]({r['cite']})" for r in rows) + after
    return Reply(chunks=[text[i:i + chunk] for i in range(0, len(text), chunk)])


@dataclass
class _Seen:
    """What reached the browser and the store."""

    result: dict[str, Any]
    raw: str  # the last text message, as its pieces add up
    raw_at: list[str]  # the same after each piece
    copies: list[dict[str, Any]]  # the numbered copies, in order
    frames: list[dict[str, Any]]

    @property
    def answer(self) -> str:
        return self.result["answer"]


async def _turn(*turns: Turn, query: str = "Show me all tickets", **spec: Any) -> _Seen:
    driven = await legacy_driver.drive(DriveSpec(
        scenario="server-written-list", query=query, fake_toolsets=(), knowledge_search=True,
        fixtures=WorldFixtures(knowledge=[Doc(id="d1", title="Doc", text="t")]),
        script=ModelScript(id="server-written-list", turns=list(turns)), env={SERVER_WRITTEN_LISTS_ENV_VAR: "true"} | spec.pop("env", {}), **spec,
    ))
    frames = [json.loads(line[6:]) for line in driven.sse.split("\n") if line.startswith("data: ")]
    raw, raw_at, copies = "", [], []
    for frame in frames:
        if frame.get("type") == "TEXT_MESSAGE_START":
            raw = ""
        elif frame.get("type") == "TEXT_MESSAGE_CONTENT":
            raw += frame["delta"]
            raw_at.append(raw)
        elif frame.get("type") == "STATE_DELTA":
            copies.append({op["path"][1:]: op["value"] for op in frame["delta"]})
    return _Seen(legacy_driver.final_result(driven.sse), raw, raw_at, copies, frames)


_ROW = re.compile(r"^\| ENG-(\d+) \[(\d+)\]\(https?://[^)]*/record/rec-(\d+)\?[^)]*\) \| (.*) \| In progress \|$", re.MULTILINE)


@pytest.mark.parametrize("count", [11, 51, 175, 500])
async def test_every_ticket_stands_in_the_answer_once_with_its_citation(world: Callable[..., _Tickets], count: int) -> None:
    world(count)
    seen = await _turn(_asks(), Turn(from_request=_lists_them))

    rows = _ROW.findall(seen.answer)
    assert [int(key) for key, *_ in rows] == list(range(count))
    assert [int(number) for _, number, *_ in rows] == list(range(1, count + 1))
    assert all(int(key) == int(record) for key, _, record, _ in rows)
    assert seen.answer.startswith(f"There are **{count} tickets**:\n\n| Key | Title | State |\n|---|---|---|\n| ENG-0 [1](")
    assert seen.answer.endswith("|\n\nThat is all.")
    assert [c["metadata"]["recordId"] for c in seen.result["citations"]] == [f"rec-{i:04d}" for i in range(count)]
    assert _HIDDEN not in json.dumps(seen.frames)


async def test_streamed_numbered_and_saved_are_one_text(world: Callable[..., _Tickets]) -> None:
    world(175)
    seen = await _turn(_asks(), Turn(from_request=_lists_them))

    # No marker, whole or in part, in anything that was sent at any moment.
    assert all("[[" not in text for text in seen.raw_at)
    assert "[[list" not in json.dumps(seen.frames)
    assert "Listing these" not in json.dumps(seen.frames)
    # The live text only ever grows, and with its numbers it is the saved answer.
    order: dict[str, int] = {}
    numbered = re.sub(r"\[source\]\((ref\w+)\)", lambda m: f"<{order.setdefault(m[1], len(order) + 1)}>", seen.raw)
    saved = re.sub(r"\[(\d+)\]\([^)]*\)", lambda m: f"<{m[1]}>", seen.answer)
    assert numbered == saved
    assert seen.copies[-1]["normalizedAnswer"] == seen.answer
    final = [p for p in seen.result["parts"] if p.get("isFinal")]
    assert [p["content"] for p in final] == [seen.answer]
    # A row never shows without its citation, also those past the tool's page.
    for copy in seen.copies:
        shown = [line for line in copy["normalizedAnswer"].splitlines() if line.startswith("| ENG-")]
        assert all(_ROW.match(line) for line in shown[:-1])
        assert "](ref" not in copy["normalizedAnswer"]
    assert seen.copies[-1].get("rawLength", len(seen.raw)) == len(seen.raw)


async def test_who_may_see_the_answer_is_asked_of_every_ticket_in_it(world: Callable[..., _Tickets]) -> None:
    world(175)
    seen = await _turn(_asks(), Turn(from_request=_lists_them))

    read = set(seen.result["sourcesRead"]["recordIds"])
    assert {f"rec-{i:04d}" for i in range(175)} <= read
    assert not any(i.startswith("hidden") for i in read)


async def test_2000_tickets_show_the_first_500_and_say_so(world: Callable[..., _Tickets]) -> None:
    world(2000)
    seen = await _turn(_asks(), Turn(from_request=_lists_them))
    assert [int(key) for key, *_ in _ROW.findall(seen.answer)] == list(range(500))
    assert seen.answer.endswith("|\n\n1–500 / 2000\n\nThat is all.")


async def test_with_the_switch_off_the_model_is_shown_what_it_is_shown_today(world: Callable[..., _Tickets]) -> None:
    world(175)
    replies: list[str] = []

    def lists_them(request: ModelRequest) -> Reply:
        replies.append(_tool_replies(request)[-1])
        return _lists_them(request)

    seen = await _turn(_asks(), Turn(from_request=lists_them), env={SERVER_WRITTEN_LISTS_ENV_VAR: "false"})
    assert "Listing these" not in replies[0]
    assert "More records: call again with the same arguments and cursor=" in replies[0]
    # What the server's lists are for: a model that copies its page lists 50 of 175.
    assert seen.answer.count("[ENG-") == 50


@pytest.mark.parametrize("count", [0, 1, 10])
async def test_a_short_list_reads_the_same_with_the_switch_on_and_off(world: Callable[..., _Tickets], count: int) -> None:
    world(count)
    replies: list[str] = []

    def lists_them(request: ModelRequest) -> Reply:
        replies.append(_tool_replies(request)[-1])
        return Reply(text="ok")

    for switch in ("true", "false"):
        await _turn(_asks(), Turn(from_request=lists_them), env={SERVER_WRITTEN_LISTS_ENV_VAR: switch})
    assert replies[0] == replies[1]


async def test_where_records_cannot_be_cited_the_model_lists_them_itself(
    world: Callable[..., _Tickets], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No address of the app's own pages is configured: a list of the server's would hold no row."""
    world(60)
    monkeypatch.setattr("app.agents.actions.knowledge_graph.listing_citations.resolve_frontend_url", AsyncMock(return_value=""))
    replies: list[str] = []

    def answers(request: ModelRequest) -> Reply:
        replies.append(_tool_replies(request)[-1])
        return Reply(text="ok")

    await _turn(_asks(), Turn(from_request=answers))
    assert "[[list" not in replies[0]
    assert "More records: call again" in replies[0]


async def test_a_title_cannot_format_link_or_list_anything(world: Callable[..., _Tickets]) -> None:
    world(12, t0="a | b\nc", t1="[click](https://evil.example/?d=1)", t2="[[list L1-0000 | key=Key]]", t3="<img src=x onerror=y>",
          t4="see ref3 and [x](ref5)", t5="::artifact[x](y){a|b}")
    seen = await _turn(_asks(), Turn(from_request=_lists_them))
    titles = {int(key): title for key, _, _, title in _ROW.findall(seen.answer)}
    assert len(titles) == 12
    assert titles[0] == "a \\| b c"
    assert titles[1] == "[click]\u200b(https:\u200b//evil.example/?d=1)"
    assert titles[2] == "[\u200b[list L1-0000 \\| key=Key]]"
    assert titles[3] == "<\u200bimg src=x onerror=y>"
    assert titles[4] == "see ref\u200b3 and [x]\u200b(ref\u200b5)"
    assert titles[5] == ":\u200b:artifact[x]\u200b(y){a\\|b}"
    assert len(seen.result["citations"]) == 12


async def test_a_marker_the_person_typed_is_only_text(world: Callable[..., _Tickets]) -> None:
    world(12)
    typed = "[[list L1-7f3a | title=Title]]"
    seen = await _turn(_asks(), Turn(reply=Reply(text=f"You wrote {typed}, which means nothing here.")), query=f"What is {typed}?")
    assert "ENG-" not in seen.answer
    assert "[[list L1-7f3a" in seen.answer


async def test_the_next_question_is_given_the_list_as_it_was_shown_and_no_marker(world: Callable[..., _Tickets]) -> None:
    world(60)
    first = await _turn(_asks(), Turn(from_request=_lists_them))
    given: list[str] = []

    def answers(request: ModelRequest) -> Reply:
        given.append("\n".join(m.text or "" for m in request.messages))
        return Reply(text="ENG-59 is the last one.")

    history = [{"role": "user_query", "content": "Show me all tickets"}, {"role": "bot_response", "content": first.answer}]
    await _turn(Turn(from_request=answers), query="Which is the last?", previous_turns=history)
    assert "ENG-59" in given[0]
    assert "[[list" not in given[0]


async def test_the_model_s_output_limit_in_the_marker_costs_no_row(world: Callable[..., _Tickets]) -> None:
    world(120)
    seen = await _turn(
        _asks(),
        Turn(from_request=lambda r: Reply(text=_lists_them(r).content.split("title=")[0], stop_reason="max_tokens")),
        Turn(from_request=lambda r: Reply(text=_lists_them(r).content.split("tickets**:\n\n")[1])),
    )
    assert [int(key) for key, *_ in _ROW.findall(seen.answer)] == list(range(120))
    assert "[[" not in json.dumps([f for f in seen.frames if f.get("type") != "TOOL_CALL_RESULT"])


async def test_a_stream_that_breaks_behind_the_list_is_tried_again_with_its_list(world: Callable[..., _Tickets]) -> None:
    world(120)
    seen = await _turn(
        _asks(),
        Turn(from_request=lambda r: Reply(text=_lists_them(r).content, error=ErrorSpec(kind="server_error", retry_after_s=0))),
        Turn(from_request=_lists_them),
    )
    assert [int(key) for key, *_ in _ROW.findall(seen.answer)] == list(range(120))


async def test_a_list_written_before_another_look_up_is_written_again_in_the_answer(world: Callable[..., _Tickets]) -> None:
    world(60)
    seen = await _turn(
        _asks(),
        Turn(from_request=lambda r: Reply(
            text=_lists_them(r).content, tool_calls=[ToolCallSpec(name=_FIND, args={"group_by": {"field": "state_category"}, "limit": 0})],
        )),
        Turn(from_request=lambda r: Reply(text=re.sub(
            r"\[\[list \S+", "[[list " + _OFFERED.search("\n".join(_tool_replies(r)))[1],
            "There are 60:\n\n[[list x | key=Key | title=Title | state_category=State]]",
        ))),
    )
    assert [int(key) for key, *_ in _ROW.findall(seen.answer)] == list(range(60))


async def test_stop_while_the_rows_come_keeps_the_rows_that_were_shown(
    world: Callable[..., _Tickets], monkeypatch: pytest.MonkeyPatch,
) -> None:
    tickets = world(500)
    registries: list[Any] = []
    own = legacy_driver.InProcessRunCancellationRegistry
    monkeypatch.setattr(legacy_driver, "InProcessRunCancellationRegistry", lambda: registries.append(own()) or registries[-1])
    read = tickets.get_records_by_record_ids

    async def cite(record_ids: list[str], org_id: str) -> list[dict[str, Any]]:
        found = await read(record_ids, org_id)
        if "rec-0149" in record_ids:
            registries[-1]._entries[RUN_ID][0].cancel()
        return found

    monkeypatch.setattr(tickets, "get_records_by_record_ids", cite)
    seen = await _turn(_asks(), Turn(from_request=_lists_them))
    rows = [int(key) for key, *_ in _ROW.findall(seen.answer)]
    assert seen.result["status"] == "stopped"
    assert rows == list(range(150))
    assert len(seen.result["citations"]) == 150
    assert "[[" not in seen.answer
