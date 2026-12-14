"""CC-T04-F1: an engine attempt goes through the run's ``RunUsagePort`` as a loop attempt does. It may refuse the run
before it spends, binds what the attempt's own calls in this process are recorded as, and is ended once
when the attempt closes."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.engines import durable as durable_module
from app.harness.run_usage import RunUsagePort, RunUsageScope
from harness_core.driver import RunRefused

if TYPE_CHECKING:
    from app.harness.assembly.context import RunContext


class _Scope(RunUsageScope):
    def __init__(self) -> None:
        self.ended = 0

    async def end(self) -> None:
        self.ended += 1


class _Usage(RunUsagePort):
    def __init__(self, refuse: bool = False) -> None:
        self.refuse = refuse
        self.begun: list[RunContext] = []
        self.scope = _Scope()

    async def begin(self, run: RunContext, model: Any, log: Any) -> RunUsageScope:  # noqa: ANN401
        self.begun.append(run)
        if self.refuse:
            raise RunRefused("ai_budget_exceeded", "out of budget")
        return self.scope


async def _attempt() -> Any:  # noqa: ANN401
    from harness_core.effects.log import RequestEffectLog
    from harness_core.testing.engines.durable import engine_profile
    from tests.unit.harness.assembly import world as w
    from tests.unit.harness.pinning.support import EngineRig, PendingHold

    rig = EngineRig()
    rig.world.journal.admit("run-u", org_id=w.ORG, session_id="ses-u", spec=w.pinned_spec(tool_ids=[]), input_text="q")
    claimed = await rig.world.journal.claim("run-u", worker_id="w-u")
    assert claimed is not None
    attempt = dataclasses.replace(
        rig.world.kernel().attempt_of(w.node_claim(claimed), engine_profile()),
        hold=PendingHold(), effect_log=RequestEffectLog(),
    )
    return rig, attempt


async def test_an_engine_attempt_begins_the_runs_usage_and_ends_it_once_when_it_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _Usage()
    monkeypatch.setattr(durable_module, "run_usage", lambda: usage)
    rig, attempt = await _attempt()
    built = await rig.assembler.build(attempt)
    assert [r.run_id for r in usage.begun] == ["run-u"]
    assert usage.scope.ended == 0
    assert built.close is not None
    await built.close()
    assert usage.scope.ended == 1


async def test_an_engine_attempt_the_usage_port_refuses_is_refused_before_its_tools_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _Usage(refuse=True)
    monkeypatch.setattr(durable_module, "run_usage", lambda: usage)
    loaded: list[object] = []
    real_load = durable_module.load_run_tools

    async def load(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        loaded.append(args)
        return await real_load(*args, **kwargs)

    monkeypatch.setattr(durable_module, "load_run_tools", load)
    rig, attempt = await _attempt()
    with pytest.raises(RunRefused) as refused:
        _ = await rig.assembler.build(attempt)
    assert refused.value.error_type == "ai_budget_exceeded"
    assert loaded == []


async def test_an_engine_attempt_that_fails_after_its_tools_load_still_ends_its_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure between the tools loading and ``close`` being returned ends the usage scope (and so frees its run
    slot): no ``close`` reaches the driver to do it."""
    usage = _Usage()
    monkeypatch.setattr(durable_module, "run_usage", lambda: usage)

    async def unreadable(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("site policy read failed")

    monkeypatch.setattr(durable_module, "told_repository_hosts", unreadable)
    rig, attempt = await _attempt()
    with pytest.raises(RuntimeError):
        _ = await rig.assembler.build(attempt)
    assert usage.scope.ended == 1
