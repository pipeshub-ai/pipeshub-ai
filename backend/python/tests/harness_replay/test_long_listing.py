"""A list longer than one answer holds is read to its end by a model that can only copy what is short.

The model is scripted, but not told which calls to make: it reads each answer and makes exactly the call it prints. It
copies a short value right and loses one character of a long one, which is how a signed cursor of about a thousand
characters came back from a model: refused, the rest of the list never read, and the count of the first page given as the
count of the list.

Everything between the model and the graph store is the product's: both loops with their size cap for one tool result,
the tool, the navigator, and the knowledge hub's signed keyset cursors. The store holds the rows in memory.
"""

from __future__ import annotations

import ast
import re
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.navigator import GraphNavigator
from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import RecordType, TicketRecord
from harness_core.testing import ModelScript
from harness_core.testing.model_script import ErrorSpec, Reply, ToolCallSpec, Turn
from tests.harness_replay import durable_driver, legacy_driver
from tests.harness_replay.knowledge_base import (
    KNOWLEDGE_SOURCE_ID,
    FixtureKnowledgeBase,
    record_id,
)
from tests.harness_replay.legacy_driver import DriveSpec
from tests.harness_replay.world import Doc, WorldFixtures
from tests.support.cursor_config import cursor_config

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness_core.testing.model_types import ModelRequest
    from harness_core.testing.replay import Recording, ToolStep

_NAVIGATE = "knowledgegraph__navigate"
_ROWS, _IN_PROGRESS = 127, 62
# The cap for one result under this window holds about 38 of the rows below, and four such results fit beside the tools.
_WINDOW = 36_000
_LONGEST_COPIED_RIGHT = 64
_THIS_YEAR, _LONG_AGO = 1_780_000_000_000, 1_600_000_000_000
_ROW = re.compile(r"^- \[.*?\| record_id=(\S+).*$", re.MULTILINE)
_MORE = re.compile(r"\bnavigate(\([^()]*\)) for more")
_START_AGAIN = re.compile(rf"Start the list again now\b.*: {_NAVIGATE}(\([^()]*\))")


def _copied(value: str) -> str:
    return value if len(value) <= _LONGEST_COPIED_RIGHT else value[:200] + value[201:]


def _navigate(**arguments: object) -> Reply:
    return Reply(tool_calls=[ToolCallSpec(name=_NAVIGATE, args=arguments)])


def _as_printed(arguments: str) -> Reply:
    given = {word.arg: ast.literal_eval(word.value) for word in ast.parse(f"f{arguments}", mode="eval").body.keywords}
    return _navigate(**{name: _copied(value) if isinstance(value, str) else value for name, value in given.items()})


def _read_on(request: ModelRequest, **asked: object) -> Reply:
    """The next step of a model asked how many tickets are in progress. ``asked``: the filters of its first call."""
    answers = [m.text for m in request.messages if m.role == "tool"]
    if not answers:
        return _navigate(node_id=KNOWLEDGE_SOURCE_ID, limit=200, **asked)
    if again := _START_AGAIN.search(answers[-1]):
        return _as_printed(again.group(1))
    if "Listing failed" in answers[-1]:
        return _navigate(node_id=KNOWLEDGE_SOURCE_ID, limit=200, page=2)
    if more := _MORE.findall(answers[-1]):
        return _as_printed(more[-1])
    return _count(answers)


def _by_number(request: ModelRequest) -> Reply:
    """A model that opens the list with ``depth=2`` and asks for its next pages by number, without the depth. One was seen
    to do this."""
    answers = [m.text for m in request.messages if m.role == "tool"]
    if not answers:
        return _navigate(node_id=KNOWLEDGE_SOURCE_ID, depth=2, limit=200)
    if "NOT THE WHOLE LIST" in answers[-1]:
        return _navigate(node_id=KNOWLEDGE_SOURCE_ID, limit=200, page=len(answers) + 1)
    return _count(answers)


def _count(answers: list[str]) -> Reply:
    # Only what was read since the list was last started counts.
    started = max((i + 1 for i, text in enumerate(answers) if _START_AGAIN.search(text)), default=0)
    rows = {row.group(1): row.group(0) for text in answers[started:] for row in _ROW.finditer(text)}
    return Reply(text=f"{sum('Status: IN_PROGRESS' in row for row in rows.values())} of {len(rows)} tickets are in progress")


def _ticket(index: int, row_id: str) -> TicketRecord:
    return TicketRecord(
        id=row_id, org_id="org-1", record_name=f"Ticket {index}", record_type=RecordType.TICKET, version=1,
        external_record_id=str(index), origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="c1",
        status="IN_PROGRESS" if index % 2 and index < 2 * _IN_PROGRESS else "OPEN", priority="MEDIUM",
        assignee=f"Someone With A Name {index}", reporter_name=f"Someone Else With A Name {index}",
    )


class _Store:
    """The tickets of one project, last changed first, paged by keyset as a graph store pages them."""

    def __init__(self, docs: list[Doc]) -> None:
        self.rows: list[dict[str, Any]] = []
        self.tickets: dict[str, TicketRecord] = {}
        self.add(docs, changed=_THIS_YEAR)
        self.graph = AsyncMock()
        self.graph.get_user_by_user_id.return_value = {"_key": "uk1"}
        self.graph.get_knowledge_hub_access_context_v2.return_value = {
            "grantee_ids": ["uk1"], "gated_app_ids": [KNOWLEDGE_SOURCE_ID],
        }
        self.graph.get_hidden_app_ids.return_value = []
        self.graph.get_records_people_summary.return_value = {}
        self.graph.get_typed_records_batch.side_effect = lambda ids: {i: self.tickets[i] for i in ids}
        self.graph.get_knowledge_hub_node_access.return_value = {"nodeType": "recordGroup", "name": "Tickets"}
        self.graph.get_knowledge_hub_connector_page_v3.side_effect = self._page

    def add(self, docs: list[Doc], *, changed: int) -> None:
        for doc in docs:
            self.tickets[record_id(doc)] = _ticket(len(self.rows), record_id(doc))
            self.rows.append({
                "id": record_id(doc), "name": doc.title, "nodeType": "record", "sortKey": doc.id, "nullRank": 0,
                "parentId": None, "parentType": None, "parentName": None, "origin": "CONNECTOR", "createdAt": 1,
                "updatedAt": changed, "hasChildren": False,
            })

    def _page(self, *, limit: int, filters: dict[str, Any], after: dict[str, Any] | None = None, **_: object) -> dict[str, Any]:
        since = (filters["updated_at"] or {}).get("gte") or 0
        rows = [row for row in self.rows if row["updatedAt"] >= since]
        start = next(i for i, row in enumerate(rows) if row["id"] == after["id"]) + 1 if after else 0
        return {
            "rows": rows[start:start + limit], "hasMore": start + limit < len(rows), "total": len(rows),
            "counts": None,
            "scope": {
                "admitted": True, "nodeId": KNOWLEDGE_SOURCE_ID, "parentNode": None, "breadcrumbs": [],
                "currentNode": {"id": KNOWLEDGE_SOURCE_ID, "name": "Tickets", "nodeType": "recordGroup"},
            },
        }

    def navigator(self, **given: Any) -> GraphNavigator:  # noqa: ANN401 - the tool's own arguments
        return GraphNavigator(**{**given, "graph_provider": self.graph, "config_service": cursor_config()})

    @property
    def reads(self) -> int:
        return self.graph.get_knowledge_hub_connector_page_v3.await_count


def _docs(numbers: range) -> list[Doc]:
    return [
        Doc(id=f"{i:05d}", title=f"[TCK-{i}] Write from the embedding service to both stores until the switch", text="t")
        for i in numbers
    ]


_DOCS = _docs(range(_ROWS))
_READ_ON = Turn(from_request=_read_on)
# More than the list needs: a script that runs out would end the run by itself.
_TURNS = 14


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    store = _Store(_DOCS)
    monkeypatch.setattr(FixtureKnowledgeBase, "_navigator_class", lambda _self: store.navigator)
    return store


def _asked_for_a_count(*turns: Turn) -> DriveSpec:
    return DriveSpec(
        scenario="long-listing", query="How many tickets are in progress?", fake_toolsets=(), knowledge_search=True,
        fixtures=WorldFixtures(knowledge=_DOCS), context_length=_WINDOW,
        script=ModelScript(id="long-listing", turns=list(turns)),
    )


def _listings(recording: Recording) -> list[ToolStep]:
    return [step for step in recording.tool_steps() if step.name == _NAVIGATE]


def _rows_of(step: ToolStep) -> list[str]:
    return _ROW.findall(str(step.result).replace("\\n", "\n"))


def _assert_read_once_and_counted_right(recording: Recording) -> int:
    """The number of calls it took."""
    listings = _listings(recording)
    pages = [_rows_of(step) for step in listings]
    assert [row for page in pages for row in page] == [record_id(doc) for doc in _DOCS]
    assert all(step.status == "succeeded" for step in listings)
    # The scenario happened: one answer holds a part of the list, and that part's count is not the count.
    assert len(pages[0]) < _ROWS / 3
    # Not one call more than pages of that size need.
    assert len(pages) == -(-_ROWS // len(pages[0]))
    assert recording.final.answer == f"{_IN_PROGRESS} of {_ROWS} tickets are in progress"
    return len(pages)


@pytest.mark.parametrize("drive", [legacy_driver.drive, durable_driver.drive], ids=["in process", "durable"])
async def test_a_list_cut_by_size_is_read_to_its_end_and_counted_right(drive: Callable[..., Any], store: _Store) -> None:
    result = await drive(_asked_for_a_count(*[_READ_ON] * _TURNS))

    assert _assert_read_once_and_counted_right(result.recording) == store.reads


@pytest.mark.parametrize("drive", [legacy_driver.drive, durable_driver.drive], ids=["in process", "durable"])
async def test_page_numbers_without_the_depth_it_was_opened_with_read_the_same_list(drive: Callable[..., Any], store: _Store) -> None:
    result = await drive(_asked_for_a_count(*[Turn(from_request=_by_number)] * _TURNS))

    assert _assert_read_once_and_counted_right(result.recording) == store.reads


async def test_a_run_taken_over_in_the_middle_goes_on_where_the_list_stopped(store: _Store) -> None:
    """The first attempt ends after two pages. The next has the conversation, but not what the first kept in memory."""
    busy = Turn(reply=Reply(error=ErrorSpec(kind="rate_limited", retry_after_s=1)))

    result = await durable_driver.drive(_asked_for_a_count(_READ_ON, _READ_ON, busy, *[_READ_ON] * _TURNS))

    assert [event.type for event in result.events].count("run.claimed") == 2
    # One read more than pages: the second attempt found its place in the list again.
    assert _assert_read_once_and_counted_right(result.recording) == store.reads - 1


async def test_a_filtered_list_stays_filtered_when_the_run_is_taken_over(store: _Store) -> None:
    """The tickets it lists are the first of all, so the row where the next attempt goes on is there in both lists."""
    store.add(_docs(range(_ROWS, 3 * _ROWS)), changed=_LONG_AGO)
    changed_this_year = Turn(from_request=partial(_read_on, modified_after="2026-01-01"))
    busy = Turn(reply=Reply(error=ErrorSpec(kind="rate_limited", retry_after_s=1)))

    result = await durable_driver.drive(
        _asked_for_a_count(changed_this_year, changed_this_year, busy, *[changed_this_year] * _TURNS)
    )

    assert [event.type for event in result.events].count("run.claimed") == 2
    assert _assert_read_once_and_counted_right(result.recording) == store.reads - 1


async def test_a_list_that_changed_before_the_next_attempt_is_read_again_from_its_start(store: _Store) -> None:
    """The refusal prints the call that starts the list again, and a model that makes it counts the list as it is now."""
    def one_ticket_goes(_: ModelRequest) -> Reply:
        assert "IN_PROGRESS" in str(store.tickets[store.rows.pop(1)["id"]].status)
        return Reply(error=ErrorSpec(kind="rate_limited", retry_after_s=1))

    turns = [_READ_ON, _READ_ON, Turn(from_request=one_ticket_goes), *[_READ_ON] * _TURNS]
    result = await durable_driver.drive(_asked_for_a_count(*turns))

    listings = _listings(result.recording)
    refused = [index for index, step in enumerate(listings) if step.status == "failed"]
    assert refused == [2] and "do not answer from them" in str(listings[2].error)
    assert [row for step in listings[3:] for row in _rows_of(step)] == [row["id"] for row in store.rows]
    assert result.recording.final.answer == f"{_IN_PROGRESS - 1} of {_ROWS - 1} tickets are in progress"
