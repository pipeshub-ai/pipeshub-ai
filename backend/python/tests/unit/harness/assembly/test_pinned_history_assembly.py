"""A run whose host pinned its earlier turns (``x.pipeshub.history`` ``pinned``), as the worker assembles it.

The pin reaches the kernel (``pinned_history``) as the run input's ``previousConversations``, exactly as Node shaped
them: no projection by sender and no answers-only cut is made again, and ``answers_only_history`` is not set beside it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.context import RunContext
from app.harness.worker.capabilities import WORKER_CAPABILITIES
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

    from harness_core.driver.run_driver import AssembledRuntime

PINNED: list[dict[str, Any]] = [
    {"role": "user_query", "content": "what is the launch date?", "sender": "p_someone"},
    {
        "role": "bot_response",
        "content": "The launch is on 3 May.",
        "tool_results": [{"tool_id": "c1", "tool_name": "search", "result": "kept as the host gave it", "status": "success"}],
    },
]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


def _pinned(spec: RunSpec, earlier: str = "pinned") -> RunSpec:
    doc = dump_contract(spec)
    doc["extensions"]["x.pipeshub"]["history"] = {"earlierTurns": earlier}  # type: ignore[index]
    return validate_contract(RunSpec, doc)


async def _assembled(**extension: Any) -> AssembledRuntime:  # noqa: ANN401
    spec = w.pinned_spec(tool_ids=[f"jira@{w.JIRA}/search_issues"], kb=["kb-1"])
    if extension:
        spec = spec.model_copy(update={"extensions": {"x.pipeshub": {**(spec.extensions or {})["x.pipeshub"], **extension}}})
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    claim = w.claim(spec, query="and the budget?", chat_mode="quick", current_time="2026-10-01T12:00:00Z", previous=PINNED)
    return await PipesHubRuntimeAssembler(w.Services(agent=w.agent_doc()), model_factory=w.model_factory(port)).build(claim)


def test_the_pin_reaches_the_run_with_its_history_as_the_host_gave_it() -> None:
    run = RunContext.from_claim(w.claim(_pinned(w.pinned_spec(tool_ids=[])), previous=PINNED))
    assert run.history_pinned is True
    assert run.history_answers_only is False
    assert [dict(t) for t in run.previous_conversations] == PINNED


def test_answers_only_is_not_a_pin() -> None:
    run = RunContext.from_claim(w.claim(_pinned(w.pinned_spec(tool_ids=[]), "answers"), previous=PINNED))
    assert run.history_pinned is False
    assert run.history_answers_only is True


def test_the_worker_advertises_pinned_history() -> None:
    assert "pinned_history" in [f.root for f in WORKER_CAPABILITIES.features]


async def test_the_kernel_gets_the_pinned_turns_and_not_answers_only() -> None:
    runtime = await _assembled(history={"earlierTurns": "pinned"})
    assert runtime.answers_only_history is False
    assert runtime.pinned_history is not None
    assert [dict(t) for t in runtime.pinned_history] == PINNED


async def test_a_run_without_the_pin_gets_none() -> None:
    runtime = await _assembled()
    assert runtime.pinned_history is None


@pytest.mark.parametrize(("previous", "earlier", "own_only"), [([], "pinned", True), (PINNED, "pinned", False), ([], None, False)])
async def test_a_run_pinned_to_no_earlier_turn_is_told_of_none_of_their_files(
    monkeypatch: pytest.MonkeyPatch, previous: list[dict[str, Any]], earlier: str | None, own_only: bool,
) -> None:
    from app.modules.agents.context import told_files

    told: list[told_files.ToldFiles] = []
    decide = told_files.told_files_for

    def noted(context: Any) -> told_files.ToldFiles:  # noqa: ANN401
        told.append(decide(context))
        return told[-1]

    monkeypatch.setattr(told_files, "told_files_for", noted)
    spec = w.pinned_spec(tool_ids=[f"jira@{w.JIRA}/search_issues"], kb=["kb-1"])
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    claim = w.claim(
        _pinned(spec, earlier) if earlier else spec, query="q", chat_mode="quick", current_time="2026-10-01T12:00:00Z",
        previous=previous,
    )
    _ = await PipesHubRuntimeAssembler(w.Services(agent=w.agent_doc()), model_factory=w.model_factory(port)).build(claim)
    assert told
    assert {t.this_run_only for t in told} == {own_only}
