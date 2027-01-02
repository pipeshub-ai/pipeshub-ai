"""A listing tool held until an admin confirms the agent is not a lost tool: the durable run goes on without it.

A run is pinned with every tool its agent names. One held by ``PeopleListGate`` used to count as lost
(``CapabilityLost``), so the whole run waited and then failed. It is left out instead, the model is told which tool
waits for a confirmation, and it stays out on every attempt until the confirmation covers it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.tool_environment import toolset_tool_id
from harness_core.driver import RunDriver
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable import ToolContext
from harness_core.kernel.durable.capability import (
    CAPABILITY_RECHECK_S,
    capability_changes,
)
from harness_core.testing import ManualClock, ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.unit.agents.agent_loop.test_people_list_gate import (
    CREATOR,
    LIST_USERS,
    SEARCH_ISSUES,
    SEARCH_USERS,
    _agent,
    _config,
    factory,  # noqa: F401 - the fixture
)

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.support.config_service import FakeConfigurationService

_CTX = ToolContext("run-1", w.ORG, "t1.0", "att-1", "k")
_CONFIRMATION = f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}"
_NOTE = "Waiting for an administrator's confirmation: list_users."


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _services(config: FakeConfigurationService) -> w.Services:
    agent = _agent(service=True)
    services = w.Services(agent=agent)
    services.config = config
    services.graph.config_service = config
    world_document = services.graph.get_document.side_effect

    def document(key: str, collection: str, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
        # A service account agent's knowledge is read as its creator: a live account of the org.
        if collection == "users" and key == CREATOR:
            return {"_key": CREATOR, "userId": "u-creator", "orgId": w.ORG, "isActive": True}
        return world_document(key, collection, *args, **kwargs)

    services.graph.get_document.side_effect = document
    return services


def _spec() -> Any:  # noqa: ANN401
    """What the run pins: every tool the agent names."""
    agent = _agent(service=True)
    ids = [toolset_tool_id(ts, t["name"]) for ts in agent["toolsets"] for t in ts["tools"]]
    return w.pinned_spec(tool_ids=ids, kb=[])


def _port() -> ScriptedModelPort:
    return ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="done"))])))


async def _build(config: FakeConfigurationService) -> Any:  # noqa: ANN401 - an AssembledRuntime
    assembler = PipesHubRuntimeAssembler(_services(config), model_factory=w.model_factory(_port()))
    return await assembler.build(w.claim(_spec(), chat_mode="quick"))  # type: ignore[arg-type]


async def _drive(config: FakeConfigurationService) -> tuple[Any, list[Any], ScriptedModelPort]:
    clock = ManualClock()
    journal = w.pipeshub_journal(clock=clock, lease_ms=30_000)
    journal.admit("run-1", org_id=w.ORG, session_id="ses-1", spec=_spec(), input_text="who is on the team?")
    port = _port()
    driver = RunDriver(
        journal=journal,
        assembler=w.ClaimAssembler(PipesHubRuntimeAssembler(_services(config), model_factory=w.model_factory(port))),
        clock=clock,
    )
    disposition = await driver.run_claimed(await w.claim_next(journal))
    return disposition, list(await journal.read("ses-1")), port


def _asked(port: ScriptedModelPort) -> tuple[set[str], str]:
    """The tools and the system text of the model's first request."""
    call = port.calls[0]
    system = (call.system or "") + "".join(call.system_blocks or []) + " ".join(str(m.content) for m in call.messages)
    return {t.name for t in call.tools or []}, system


async def _call(runtime: Any, name: str) -> Any:  # noqa: ANN401
    return await runtime.tools.execute(ToolCall(id=f"c-{name}", name=name, arguments={}), _CTX)


@pytest.mark.usefixtures("factory")
class TestAnUnconfirmedListingTool:
    async def test_the_run_answers_without_it_and_the_model_is_told_it_waits(self) -> None:
        disposition, events, port = await _drive(_config())

        assert disposition.status == "completed", (disposition.status, disposition.reason)
        assert not [e for e in events if e.type in ("run.yielded", "run.failed")], "nothing waits"
        offered, system = _asked(port)
        assert LIST_USERS not in offered and {SEARCH_USERS, SEARCH_ISSUES} <= offered, offered
        assert _NOTE in system

    async def test_a_run_already_waiting_for_it_goes_on_at_the_next_check(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.harness.assembly import tool_sources

        clock = ManualClock()
        journal = w.pipeshub_journal(clock=clock, lease_ms=30_000)
        journal.admit("run-1", org_id=w.ORG, session_id="ses-1", spec=_spec(), input_text="who is on the team?")

        async def check() -> Any:  # noqa: ANN401
            driver = RunDriver(
                journal=journal, clock=clock,
                assembler=w.ClaimAssembler(
                    PipesHubRuntimeAssembler(_services(_config()), model_factory=w.model_factory(_port()))
                ),
            )
            return await driver.run_claimed(await w.claim_next(journal))

        # The build before this one, which knew of no held tool and counted it as lost.
        with monkeypatch.context() as before:
            before.setattr(tool_sources, "_held_tool_ids", lambda *_: frozenset())
            waiting = await check()
        assert (waiting.status, waiting.reason) == ("yielded", "capability_wait")

        clock.advance(CAPABILITY_RECHECK_S[0] + 1)
        after = await check()

        assert after.status == "completed", (after.status, after.reason)

    async def test_it_cannot_be_called(self) -> None:
        result = await _call(await _build(_config()), LIST_USERS)

        assert result.status == "error", result
        assert (await _call(await _build(_config(confirmed=True)), LIST_USERS)).status == "ok", "the control"

    async def test_a_refused_call_is_logged_as_a_denial_not_as_a_fault(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _config(confirmed=True)
        runtime = await _build(config)
        await config.delete_config(_CONFIRMATION)

        with caplog.at_level(logging.INFO):
            refused = await _call(runtime, LIST_USERS)

        assert refused.status == "error"
        (line,) = [r for r in caplog.records if r.getMessage().startswith("tool_call.end")]
        assert line.levelno == logging.WARNING, line.levelname
        assert not line.exc_info

    async def test_confirmed_it_is_offered_and_nothing_is_said(self) -> None:
        disposition, _, port = await _drive(_config(confirmed=True))

        assert disposition.status == "completed"
        offered, system = _asked(port)
        assert LIST_USERS in offered
        assert "administrator's confirmation" not in system

    async def test_a_confirmation_taken_back_during_a_run_counts_from_the_next_call(self) -> None:
        config = _config(confirmed=True)
        runtime = await _build(config)
        assert (await _call(runtime, LIST_USERS)).status == "ok"

        await config.delete_config(_CONFIRMATION)
        # The same read again: not answered from the run's read cache either.
        after = await _call(runtime, LIST_USERS)

        assert after.status == "error" and "administrator to confirm" in str(after.content), after
        assert (await _call(runtime, SEARCH_USERS)).status == "ok"

    @pytest.mark.parametrize("first_confirmed", [True, False], ids=["taken-back", "given"])
    async def test_an_attempt_that_follows_is_no_capability_change(
        self, monkeypatch: pytest.MonkeyPatch, first_confirmed: bool,
    ) -> None:
        from app.harness.assembly import assembler

        catalogs: list[Any] = []
        original = assembler.load_run_tools

        async def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            tools = await original(*args, **kwargs)
            catalogs.append(tools.catalog)
            return tools

        monkeypatch.setattr(assembler, "load_run_tools", spy)
        await _build(_config(confirmed=first_confirmed))
        resumed = await _build(_config(confirmed=not first_confirmed))

        before, after = (c.granted_digests() for c in catalogs)
        assert before.keys() == after.keys(), "neither attempt lost or gained a grant"
        assert capability_changes(before, after) == []
        assert (await _call(resumed, LIST_USERS)).status == ("error" if first_confirmed else "ok")
