"""The plan gate on the PipesHub turn shaper: a run held to "Approve plan first" offers the model ``submit_plan``.

The plan gate serves ``submit_plan`` beside the run's catalog (``PlanGatedTools``), so the kernel offers it in the
turn's tools. The shaper rebuilds the turn's tools from the run's disclosure, which no registry tool of the gate's is
in: without it the model never sees the one tool that lets the run act, and a plan-gated run ends with nothing done.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from harness_core.gates.plan import PLAN_SCHEMA, SUBMIT_PLAN
from harness_core.kernel.durable.ports import ModelCall
from harness_core.kernel.fold import RunState

from . import world as w
from .test_parity import _durable_turn_one, _full_grant

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


async def _shaped_tools(offered: list) -> list[str]:  # type: ignore[type-arg]
    agent = w.agent_doc()
    spec = w.pinned_spec(**_full_grant(agent))
    runtime, slots, _ = await _durable_turn_one(w.Services(agent=agent), spec, "quick", "file the bug")
    state = RunState(run_id="run-1", slots=slots)
    shaped = await runtime.shaper.shape(ModelCall([], offered, None, slots), 1, state)  # type: ignore[union-attr]
    return [t.name for t in shaped.tools or []]


async def test_pg1_a_plan_gated_run_offers_submit_plan_to_the_model() -> None:
    names = await _shaped_tools([PLAN_SCHEMA])
    assert SUBMIT_PLAN in names
    assert names.count(SUBMIT_PLAN) == 1


async def test_pg2_a_run_with_no_plan_gate_offers_no_submit_plan() -> None:
    names = await _shaped_tools([])
    assert names, "the run's own tools are offered"
    assert SUBMIT_PLAN not in names


async def _capped_tools(monkeypatch: pytest.MonkeyPatch, cap: int, offered: list) -> list[str]:  # type: ignore[type-arg]
    """The shaped tools with one request's limit at ``cap``, both where the run's own tools are cut and where the
    shaper adds the kernel's beside them."""
    from harness_core.kernel.agent import tool_loop

    from app.harness.assembly import loop

    monkeypatch.setattr(tool_loop, "MAX_TOOLS_PER_REQUEST", cap)
    monkeypatch.setattr(loop, "MAX_TOOLS_PER_REQUEST", cap, raising=False)
    return await _shaped_tools(offered)


async def test_pg3_submit_plan_fits_when_the_run_s_tools_already_fill_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = await _shaped_tools([])
    names = await _capped_tools(monkeypatch, len(own), [PLAN_SCHEMA])
    assert SUBMIT_PLAN in names
    assert len(names) <= len(own), "one request never carries more tools than the provider takes"


async def test_pg4_submit_plan_and_code_task_both_fit_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.assembly.code_task import CODE_TASK

    own = await _shaped_tools([])
    code_task = PLAN_SCHEMA.model_copy(update={"name": CODE_TASK})
    names = await _capped_tools(monkeypatch, len(own), [PLAN_SCHEMA, code_task])
    assert SUBMIT_PLAN in names
    assert CODE_TASK in names
    assert len(names) <= len(own)
