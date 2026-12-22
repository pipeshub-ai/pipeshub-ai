"""RunUsagePort for an engine attempt: begun as the loop assembler begins it, ended once on every way out of it."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
from typing import TYPE_CHECKING, override

import pytest

from app.harness.engines.durable import attempt_binding
from app.harness.run_usage import RunUsagePort, RunUsageScope
from harness_core.contracts import dump_contract
from harness_core.driver import RunRefused
from harness_core.effects.log import RequestEffectLog
from harness_core.kernel.durable.lease import JournalGone
from harness_core.testing.contracts.tool_endpoint import claims_for
from harness_core.testing.engines.durable import engine_profile, engine_run_spec
from tests.unit.harness.assembly import world as w
from tests.unit.harness.pinning.support import (
    JIRA_SEARCH,
    SEARCH,
    EngineRig,
    PendingHold,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from contextlib import AbstractContextManager

    from app.harness.assembly.context import RunContext
    from app.harness.assembly.model import ResolvedModel
    from app.harness.journal_node.client import NodeClaim
    from harness_core.engines.durable.ports import AssembledEngineRun, EngineAttempt
    from harness_core.logs import HarnessLog


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


class _Scope(RunUsageScope):
    def __init__(self) -> None:
        super().__init__()
        self.ended = 0
        # The task each tool call bound the scope in.
        self.bound_in: list[asyncio.Task[object] | None] = []

    @override
    async def end(self) -> None:
        self.ended += 1

    @override
    def bound(self) -> AbstractContextManager[object]:
        return self._entered()

    @contextlib.contextmanager
    def _entered(self) -> Generator[None]:
        self.bound_in.append(asyncio.current_task())
        yield


class _Recorder(RunUsagePort):
    def __init__(self) -> None:
        super().__init__()
        self.refuse = False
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
    monkeypatch.setattr("app.harness.engines.durable.run_usage", lambda: port)
    return port


@pytest.fixture
def environments_closed(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    from app.harness.engines import durable

    closed: list[object] = []
    close = durable.close_environment

    async def counted(context: object, log: HarnessLog) -> None:
        closed.append(context)
        await close(context, log)  # type: ignore[arg-type]

    monkeypatch.setattr(durable, "close_environment", counted)
    return closed


async def _attempt() -> tuple[AssembledEngineRun, NodeClaim]:
    rig = EngineRig(pins=False)
    rig._admit()  # pyright: ignore[reportPrivateUsage]
    claimed = await rig.world.journal.claim("run-1", worker_id="w-usage")
    assert claimed is not None
    node = w.node_claim(claimed)
    attempt = dataclasses.replace(
        rig.world.kernel().attempt_of(node, engine_profile()), hold=PendingHold(), effect_log=RequestEffectLog()
    )
    return await rig.assembler.build(attempt), node


async def _build() -> AssembledEngineRun:
    return (await _attempt())[0]


async def test_an_engine_attempt_begins_its_usage_with_the_run_and_its_model_and_ends_it_when_it_closes(
    recorder: _Recorder,
) -> None:
    runtime = await _build()
    assert len(recorder.begun) == 1
    run, model = recorder.begun[0]
    assert (run.org_id, run.session_id) == (w.ORG, "ses-1")
    assert model.provider == "openai"
    assert recorder.scope.ended == 0, "the attempt is still running"
    assert runtime.close is not None
    await runtime.close()
    assert recorder.scope.ended == 1


async def test_an_engine_attempt_its_run_usage_refuses_is_refused_before_its_tools_load(
    recorder: _Recorder, monkeypatch: pytest.MonkeyPatch, environments_closed: list[object]
) -> None:
    loaded: list[object] = []

    async def load(*_: object, **__: object) -> object:
        loaded.append(_)
        raise AssertionError("a refused attempt loads no tools")

    monkeypatch.setattr("app.harness.engines.durable.load_run_tools", load)
    recorder.refuse = True
    with pytest.raises(RunRefused) as refused:
        _ = await _build()
    assert refused.value.error_type == "spend_refused"
    assert loaded == [], "a refused attempt loads no tools"
    assert len(environments_closed) == 1
    assert recorder.scope.ended == 0, "nothing was begun"


class _FailingGate:
    async def prepare(self, *_: object) -> object:
        raise ConnectionError("the outside policy service cannot be reached")


async def test_an_engine_attempt_that_fails_to_build_ends_its_usage_once(
    recorder: _Recorder, monkeypatch: pytest.MonkeyPatch, environments_closed: list[object]
) -> None:
    monkeypatch.setattr("app.harness.engines.durable.external_policy_gate", lambda: _FailingGate())
    with pytest.raises(ConnectionError):
        _ = await _build()
    assert len(environments_closed) == 1
    assert recorder.scope.ended == 1


async def test_an_engine_attempt_that_fails_after_its_tools_load_closes_what_it_opened_and_ends_its_usage_once(
    recorder: _Recorder, monkeypatch: pytest.MonkeyPatch, environments_closed: list[object]
) -> None:
    """A runtime ``build`` does not return is one the kernel never closes: the build closes it itself."""

    def unreadable(*_: object) -> object:
        raise ValueError("the task's text cannot be read")

    monkeypatch.setattr("app.harness.engines.durable.named_repositories", unreadable)
    with pytest.raises(ValueError, match="cannot be read"):
        _ = await _build()
    assert len(environments_closed) == 1
    assert recorder.scope.ended == 1


async def test_the_kernel_fails_an_engine_run_its_run_usage_refuses_with_the_refusal(recorder: _Recorder) -> None:
    recorder.refuse = True
    executor = engine_run_spec().executor
    assert executor is not None
    # The run as Node admits an engine run: its executor pins the engine profile the kernel checks.
    rig = EngineRig(w.Services(), w.pinned_spec(tool_ids=[JIRA_SEARCH], executor=dump_contract(executor)), pins=False)
    rig._admit()  # pyright: ignore[reportPrivateUsage]
    claimed = await rig.world.journal.claim("run-1", worker_id="w-usage")
    assert claimed is not None
    kernel = rig.world.kernel(assembler=rig.assembler)
    disposition = await kernel.run_claimed(w.node_claim(claimed), claim_sent_at=rig.clock.suspend_aware())
    assert (disposition.status, disposition.reason) == ("failed", "spend_refused")
    assert recorder.scope.ended == 0


async def test_an_engine_tool_call_on_the_tool_gateways_own_task_is_bound_to_the_attempts_usage(
    recorder: _Recorder,
) -> None:
    """The tool gateway serves an engine's calls on tasks started with an empty context (``spawn_detached``), never
    the attempt's: each call binds the attempt's usage itself, so a helper model a tool builds is recorded and checked."""
    runtime, node = await _attempt()
    claims = claims_for(attempt_binding(node))
    # As ``spawn_detached`` starts the gateway: a task with an empty context.
    _ = await asyncio.get_running_loop().create_task(
        runtime.tools.call_tool(claims, SEARCH, {"jql": "project = PH"}), context=contextvars.Context()
    )
    assert len(recorder.scope.bound_in) == 1
    assert recorder.scope.bound_in[0] is not asyncio.current_task(), "bound in the tool call's own task"
    assert runtime.close is not None
    await runtime.close()


async def test_an_engine_attempt_the_kernel_fails_after_it_is_built_still_ends_its_usage_once(
    recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel reads the session's journal after ``build`` returns, before the block that closes the runtime: a
    failure there closes it too."""
    executor = engine_run_spec().executor
    assert executor is not None
    rig = EngineRig(w.Services(), w.pinned_spec(tool_ids=[JIRA_SEARCH], executor=dump_contract(executor)), pins=False)
    rig._admit()  # pyright: ignore[reportPrivateUsage]
    claimed = await rig.world.journal.claim("run-1", worker_id="w-usage")
    assert claimed is not None
    read, build = rig.world.journal.read, rig.assembler.build
    built: list[AssembledEngineRun] = []

    async def kept(attempt: EngineAttempt) -> AssembledEngineRun:
        built.append(await build(attempt))
        return built[-1]

    async def gone_once_built(*args: object, **kwargs: object) -> object:
        if built:
            raise JournalGone("the journal went away")
        return await read(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rig.assembler, "build", kept)
    monkeypatch.setattr(rig.world.journal, "read", gone_once_built)
    kernel = rig.world.kernel(assembler=rig.assembler)
    disposition = await kernel.run_claimed(w.node_claim(claimed), claim_sent_at=rig.clock.suspend_aware())
    assert (disposition.status, disposition.reason) == ("released", "journal_unavailable")
    assert len(built) == 1, "the failure came after build returned"
    assert recorder.scope.ended == 1
