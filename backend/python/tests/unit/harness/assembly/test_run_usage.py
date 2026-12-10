"""RunUsagePort: the assembler asks the port at each attempt's start and ends it with the attempt."""

from __future__ import annotations

from typing import TYPE_CHECKING, override

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.run_usage import (
    NO_RUN_USAGE,
    NO_RUN_USAGE_SCOPE,
    RunUsagePort,
    RunUsageScope,
    run_usage,
)
from harness_core.driver import CapabilityLost, RunRefused
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.harness.assembly.context import RunContext
    from app.harness.assembly.model import ResolvedModel
    from harness_core.driver import AssembledRuntime
    from harness_core.logs import HarnessLog

JIRA_SEARCH = f"jira@{w.JIRA}/search_issues"


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


class _Scope(RunUsageScope):
    def __init__(self) -> None:
        self.ended = 0

    @override
    async def end(self) -> None:
        self.ended += 1


class _Recorder(RunUsagePort):
    def __init__(self, refuse: bool = False) -> None:
        self.refuse = refuse
        self.begun: list[tuple[RunContext, ResolvedModel]] = []
        self.scope = _Scope()

    @override
    async def begin(self, run: RunContext, model: ResolvedModel, log: HarnessLog) -> RunUsageScope:
        self.begun.append((run, model))
        if self.refuse:
            raise RunRefused("spend_refused", "This run may not spend.")
        return self.scope


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    port = _Recorder()
    monkeypatch.setattr("app.harness.assembly.assembler.run_usage", lambda: port)
    return port


async def _build(services: w.Services, **spec: object) -> AssembledRuntime:
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    assembler = PipesHubRuntimeAssembler(services, model_factory=w.model_factory(port))
    return await assembler.build(w.claim(w.pinned_spec(**spec)))  # type: ignore[arg-type]


def test_the_harness_reads_a_run_usage() -> None:
    assert isinstance(run_usage(), RunUsagePort)


async def test_the_default_does_nothing() -> None:
    await NO_RUN_USAGE.start(object())
    await NO_RUN_USAGE.stop()
    run, model = object(), object()
    assert await NO_RUN_USAGE.begin(run, model, object()) is NO_RUN_USAGE_SCOPE  # type: ignore[arg-type]
    await NO_RUN_USAGE_SCOPE.end()


async def test_an_attempt_begins_its_usage_with_the_run_and_its_model_and_ends_it_when_it_closes(
    recorder: _Recorder,
) -> None:
    runtime = await _build(w.Services(), tool_ids=[JIRA_SEARCH])
    assert len(recorder.begun) == 1
    run, model = recorder.begun[0]
    assert (run.org_id, run.actor_id, run.session_id) == (w.ORG, w.ACTOR, "ses-1")
    assert model.provider == "openai"
    assert recorder.scope.ended == 0, "the attempt is still running"
    assert runtime.close is not None
    await runtime.close()
    assert recorder.scope.ended == 1


async def test_a_run_its_run_usage_refuses_is_refused(recorder: _Recorder) -> None:
    recorder.refuse = True
    with pytest.raises(RunRefused) as refused:
        _ = await _build(w.Services(), tool_ids=[JIRA_SEARCH])
    assert refused.value.error_type == "spend_refused"
    assert recorder.scope.ended == 0, "nothing was begun"


async def test_an_attempt_that_fails_to_build_ends_its_usage(recorder: _Recorder) -> None:
    with pytest.raises(CapabilityLost):
        _ = await _build(w.Services(agent=w.agent_doc(toolsets=[])), tool_ids=[JIRA_SEARCH])
    assert len(recorder.begun) == 1
    assert recorder.scope.ended == 1


class _FailingGate:
    async def prepare(self, *_: object) -> object:
        raise ConnectionError("the outside policy service cannot be reached")


async def test_an_attempt_that_fails_after_its_tools_load_ends_its_usage_once(
    recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime ``build`` does not return is one the driver never closes: the build itself ends the scope."""
    monkeypatch.setattr("app.harness.assembly.assembler.external_policy_gate", lambda: _FailingGate())
    with pytest.raises(ConnectionError):
        _ = await _build(w.Services(), tool_ids=[JIRA_SEARCH])
    assert len(recorder.begun) == 1
    assert recorder.scope.ended == 1


def test_the_old_name_is_the_same_port() -> None:
    """A build that supplies the port under its old name keys the same port the harness reads."""
    from app.harness.run_usage import RunUsage

    assert RunUsage is RunUsagePort
