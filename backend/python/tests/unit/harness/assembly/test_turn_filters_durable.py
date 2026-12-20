"""A durable run holds its knowledge searches to the chat turn's people and the run input's dates.

Node carries ``filters.people`` in the run input's ``filters`` and the date bounds beside them,
and requires ``turn_filters`` of the worker that claims such a run. The worker hands them to the loop state the
knowledge tools read (``turn_filters``), inside the run's pinned knowledge.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range
from app.harness.assembly.context import TURN_DATES_INVALID, RunContext
from app.harness.contracts.state import RunInputSnapshot
from app.harness.worker.capabilities import PIPESHUB_FEATURES
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from harness_core.driver.refusal import RunRefused

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

_PEOPLE = [{"roles": ["author"], "self": True}]
_DATES = {"createdAfter": "2025-01-01", "createdBefore": "2025-03-31", "strictDates": True}
_TURN, _ = parse_time_range(created_after="2025-01-01", created_before="2025-03-31")


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def test_the_wire_input_takes_the_dates() -> None:
    snapshot = RunInputSnapshot.model_validate({"query": "q", "model": {"chatMode": "quick"}, **_DATES})
    assert (snapshot.created_after, snapshot.created_before, snapshot.strict_dates) == ("2025-01-01", "2025-03-31", True)
    with pytest.raises(ValueError):
        _ = RunInputSnapshot.model_validate({"query": "q", "model": {"chatMode": "quick"}, "createdAfter": "x" * 65})


def test_the_run_context_carries_people_and_dates() -> None:
    spec = w.pinned_spec(tool_ids=[], kb=[])
    run = RunContext.from_claim(w.claim(spec, filters={"people": _PEOPLE, "types": ["pdf"]}, dates=_DATES))
    # only people are a turn filter: a types list Node still sends is not one (as on main)
    assert run.turn_filters == {"people": _PEOPLE}
    assert run.turn_time_range == _TURN
    plain = RunContext.from_claim(w.claim(spec))
    assert (plain.turn_filters, plain.turn_time_range) == ({}, None)


def test_dates_no_search_can_hold_refuse_the_run() -> None:
    spec = w.pinned_spec(tool_ids=[], kb=[])
    with pytest.raises(RunRefused) as refused:
        RunContext.from_claim(w.claim(spec, dates={"createdAfter": "not a date"}))
    assert refused.value.error_type == TURN_DATES_INVALID


async def test_the_agent_loop_state_holds_them() -> None:
    from app.harness.assembly.tool_environment import build_tool_environment
    from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
    from harness_core.testing.durable import ScriptedModelPort

    spec = w.pinned_spec(tool_ids=[], kb=[])
    services = w.Services(agent=w.agent_doc())
    run = RunContext.from_claim(w.claim(spec, filters={"people": _PEOPLE, "types": []}, dates=_DATES))
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    env = await build_tool_environment(run, services, await w.model_factory(port)(run, services))
    state: dict[str, Any] = env.context.tool_state
    assert state["filters"]["people"] == _PEOPLE
    assert "types" not in state["filters"]
    assert state[TURN_TIME_RANGE_STATE_KEY] == _TURN


def test_this_worker_advertises_the_feature() -> None:
    assert "turn_filters" in PIPESHUB_FEATURES
    assert "turn_dates" in PIPESHUB_FEATURES


async def test_the_assistant_chat_prefetch_holds_them() -> None:
    """The built-in assistant's durable chat run: its upfront search carries the turn's people and dates."""
    from app.harness.assembly.assembler import PipesHubRuntimeAssembler
    from harness_core.kernel.durable.slots import PRE_RUN_SLOT_PREFIX
    from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
    from harness_core.testing.durable import ScriptedModelPort

    calls: list[dict[str, Any]] = []

    async def search(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        calls.append(kwargs)
        return {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}

    spec = w.pinned_spec(
        tool_ids=[], kb=[], agent=False, chat={"mode": "internal_search", "internalSearch": True}, strict_scope=False,
    )
    services = w.Services(agent={})
    services.retrieval.search_with_filters = search
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    runtime = await PipesHubRuntimeAssembler(services, model_factory=w.model_factory(port)).build(
        w.claim(spec, query="what did I send?", chat_mode="internal_search",
                filters={"people": _PEOPLE, "types": ["email"]}, dates=_DATES),
    )
    for step in runtime.pre_run:
        _ = {PRE_RUN_SLOT_PREFIX + step.key: await step.run("what did I send?")}

    assert calls
    for call in calls:
        assert call["filter_groups"]["people"] == _PEOPLE
        assert "types" not in call["filter_groups"]
        assert call["time_range"] == _TURN
