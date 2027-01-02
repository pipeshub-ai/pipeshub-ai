"""What a run counts: the records its person can open among those the run itself may read, never more, compared with the
reference. The page that opens the saved dashboard later counts with the person's whole access."""

from __future__ import annotations

import os
from typing import Any

import pytest

from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.actions.dashboards import tools
from app.modules.dashboards.evaluator import Asked
from tests.unit.modules.dashboards import in_run, run_limits, served
from tests.unit.modules.dashboards.in_run import chat, dashboard, preview, propose
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

COLLECTION, OTHER = run_limits.COLLECTION, run_limits.CONNECTOR
RECORDS = [*tickets("in-it", 4), *tickets("beside", 3, app=OTHER, container="c-app")]
WORLDS = min(int(os.environ.get("DASHBOARD_WORLDS", "100")), 1000)
SEED = int(os.environ.get("DASHBOARD_SEED", "9300"))


@pytest.mark.timeout(1200)
@pytest.mark.parametrize("kind", run_limits.KINDS)
async def test_a_run_counts_what_the_reference_says_inside_its_own_limit(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """Queries with keys are among them: a key outside the limit is one the run is not shown."""
    wrong, counted, changed = [], 0, 0
    with in_run.offering(monkeypatch):
        for n, (case, definition) in enumerate(said_by_a_dashboard(SEED, WORLDS)):
            # A draft has no ids; everything else is the reference's own tile.
            said = {**definition.data, "tiles": [{k: v for k, v in tile.items() if k != "id"} for tile in definition.data["tiles"]]}
            limit = run_limits.limit(kind, case.records, n)
            # Of each world its own: a question that showed nothing is not asked again for a while, in whatever world.
            leases = served.Leases()
            monkeypatch.setattr(tools.MessagingFactory, "create_lease_manager", lambda *_, leases=leases: leases)
            for asker in w.ASKERS:
                want = limit.expected(case, asker)
                tool = propose if n % 3 == 0 else preview
                got = (await tool(chat(in_run.Store(case.records), asker, filters=limit.filters), said)).data["tiles"][0]
                counted += bool(want.value)
                changed += t.expected(case.records, case.tile, t.Request(asker)).value != want.value
                if run_limits.differs(got, want, case.tile):
                    wrong.append((case.seed, asker, got, want))
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    if WORLDS >= 60:
        nothing = kind in ("an app that is gone", "a strict scope with nothing in it")
        assert nothing or counted > 5, "worlds in which nothing is ever counted prove nothing"
        assert (changed > 5) == (kind not in ("nothing chosen", "both")), "nor do those the limit changes nothing in"


@pytest.mark.parametrize(("limit", "value"), [
    ({"recordGroups": ["c-app"]}, 3), ({"recordGroups": ["c-team"]}, 4), ({"records": ["in-it-000"]}, 1), ({"recordsExact": ["in-it-000"]}, 1),
    ({"recordGroups": ["c-gone"]}, 0),
], ids=str)
async def test_the_number_is_of_the_chosen_folder_or_file(monkeypatch: pytest.MonkeyPatch, limit: dict[str, list[str]], value: int) -> None:
    with in_run.offering(monkeypatch):
        got = (await preview(chat(in_run.Store(RECORDS), filters=limit), dashboard())).data["tiles"][0]
    assert (got["status"], got.get("value")) == ("ok", value)


async def test_a_key_outside_the_limit_reads_as_one_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    with in_run.offering(monkeypatch):
        def told(got: Any) -> Any:  # noqa: ANN401
            return got.data["tiles"][0]

        for kind, outside in (("container", "c-app"), ("parent", "beside-000")):
            asked = [await preview(chat(in_run.Store(RECORDS), filters={"recordGroups": ["c-team"]}), dashboard(where=[{kind: {"ids": [key]}}]))
                     for key in (outside, "gone")]
            assert told(asked[0]) == told(asked[1])
            assert told(asked[0])["reason"] == "nothing_visible"


async def test_an_agent_limited_to_a_collection_counts_that_collection_and_reads_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    with in_run.offering(monkeypatch):
        for tool in (preview, propose):
            context = chat(served.Store(RECORDS), filters={"kb": [COLLECTION]})
            got = await tool(context, dashboard())
            assert got.data["tiles"][0]["value"] == 4
        whole = await served.ask(served.Store(RECORDS), Asked(served.as_definition(t.Tile(t.NUMBER, (in_run.TICKETS,))), ("t1",)), t.Request(w.ADMIN))
    assert whole["tiles"][0]["value"] == 7


@pytest.mark.parametrize("filters", [{"apps": [], "kb": ["NO_KB_SELECTED"]}, {}, {"apps": [], "kb": []}],
                         ids=["internal search off", "no filter", "an empty filter"])
async def test_a_run_without_a_source_has_no_tool_and_a_call_counts_nothing(monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any]) -> None:
    """Its filters hold nothing, which would read as no limit at all: every record the person can open."""
    with in_run.offering(monkeypatch):
        context = chat(in_run.Store(RECORDS), filters=filters, has_knowledge=False)
        assert not await tools.offered_in(context)
        assert await tools.register_dashboard_tools(ToolRegistry(), context) == []
        for tool in tools.dashboard_tools(context):
            got = await tool.execute(definition=dashboard())
            assert (got.success, got.error_code) == (False, "failed")
            assert "no source of company knowledge" in got.error and "Nothing was" in got.error
            assert got.data is None
        assert context.tool_state["event_sink"].proposed == []


@pytest.mark.parametrize("reads_as", [
    {"is_service_account": True}, {"service_agent": True}, {"knowledge_user_id": "u-agent"},
], ids=str)
async def test_a_run_that_reads_with_an_account_of_its_own_has_no_tool(monkeypatch: pytest.MonkeyPatch, reads_as: dict[str, Any]) -> None:
    with in_run.offering(monkeypatch):
        assert await tools.offered_in(chat(served.Store(RECORDS)))
        context = chat(served.Store(RECORDS), **reads_as)
        assert not await tools.offered_in(context)
        assert await tools.register_dashboard_tools(ToolRegistry(), context) == []


async def test_what_a_limited_run_did_not_find_is_still_looked_for_on_the_persons_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A question that shows nothing is not asked again for a while. What a run may not read says nothing about the page."""
    leases = served.Leases()
    where = [{"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}]
    records = tickets("theirs", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    with in_run.offering(monkeypatch, leases):
        got = await preview(chat(served.Store(records), filters={"apps": [OTHER]}), dashboard(where=where))
        assert got.data["tiles"][0]["reason"] == "nothing_visible"
        definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}],
                                       {"q": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}},)})
        page = await served.ask(served.Store(records), Asked(definition, ("t1",)), t.Request(w.ADMIN), leases)
    assert page["tiles"][0]["value"] == 3
