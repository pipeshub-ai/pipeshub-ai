"""A granted toolset its saved settings can never build fails the run at once; any other load failure still waits.

Before, a Jira action with no site URL saved failed every attempt's build, its pinned tools were ``CapabilityLost``,
and the run sat in ``capability_wait`` for the whole bounded re-check (about ten minutes) before failing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.misconfigured import DEFAULT_FIX
from app.sources.client.config_error import ADMIN_FIX_SITE_URL, ClientConfigError
from app.sources.client.jira.jira import JiraClient
from harness_core.driver import CapabilityLost, RunDriver, RunRefused
from harness_core.kernel.durable.capability import (
    CAPABILITY_RECHECK_S,
    TOOLSET_MISCONFIGURED,
)
from harness_core.testing import ManualClock, ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.config.configuration_service import ConfigurationService
    from harness_core.driver import AssembledRuntime

JIRA_CREATE = f"jira@{w.JIRA}/create_issue"
SECRET = "tok-SECRET-123"


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _port() -> ScriptedModelPort:
    return ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="never"))])))


def _jira_without_a_site_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The world's Jira instance has no ``auth.baseUrl``: the real client build refuses it, as it did in the run."""

    async def create_client(
        self: object, config_service: ConfigurationService, logger: object, config: dict, state: dict
    ) -> object:
        toolset = {
            "isAuthenticated": True,
            "authType": "API_TOKEN",
            "instanceId": w.JIRA,
            "orgId": w.ORG,
            "auth": {"email": "someone@example.com", "apiToken": SECRET},
        }
        return await JiraClient.build_from_toolset(toolset, logging.getLogger("test"), config_service)

    monkeypatch.setattr(w._JiraFactory, "create_client", create_client)  # pyright: ignore[reportPrivateUsage]


def _jira_failing(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    async def create_client(self: object, *_: object) -> object:
        raise exc

    monkeypatch.setattr(w._JiraFactory, "create_client", create_client)  # pyright: ignore[reportPrivateUsage]


async def _build() -> AssembledRuntime:
    assembler = PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(_port()))
    return await assembler.build(w.claim(w.pinned_spec(tool_ids=[JIRA_CREATE])))  # type: ignore[arg-type]


async def _drive() -> tuple[Any, list[Any], ScriptedModelPort, ManualClock]:
    clock = ManualClock()
    journal = w.pipeshub_journal(clock=clock, lease_ms=30_000)
    journal.admit("run-1", org_id=w.ORG, session_id="ses-1", spec=w.pinned_spec(tool_ids=[JIRA_CREATE]), input_text="file it")
    port = _port()
    driver = RunDriver(
        journal=journal,
        assembler=w.ClaimAssembler(PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port))),
        clock=clock,
    )
    disposition = await driver.run_claimed(await w.claim_next(journal))
    return disposition, list(await journal.read("ses-1")), port, clock


async def test_a_toolset_without_its_site_url_fails_the_run_on_its_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _jira_without_a_site_url(monkeypatch)

    disposition, events, port, _ = await _drive()

    assert (disposition.status, disposition.reason) == ("failed", TOOLSET_MISCONFIGURED)
    assert not [e for e in events if e.type == "run.yielded"], "no capability_wait"
    (failed,) = [e for e in events if e.type == "run.failed"]
    assert failed.data["errorType"] == TOOLSET_MISCONFIGURED
    assert failed.data["message"] == f"Jira isn't set up: {ADMIN_FIX_SITE_URL}. This task did not start."
    assert port.calls == []


async def test_the_refusal_names_the_toolset_and_carries_no_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _jira_failing(monkeypatch, ClientConfigError(f"apiToken={SECRET} is not usable at https://internal.example"))

    with pytest.raises(RunRefused) as refused:
        _ = await _build()

    assert refused.value.error_type == TOOLSET_MISCONFIGURED
    assert str(refused.value) == f"Jira isn't set up: {DEFAULT_FIX}. This task did not start."
    assert SECRET not in str(refused.value)
    assert "internal.example" not in str(refused.value)


async def test_a_transient_toolset_failure_still_waits_with_the_bounded_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    _jira_failing(monkeypatch, RuntimeError("vendor answered 503"))

    with pytest.raises(CapabilityLost) as lost:
        _ = await _build()
    assert lost.value.missing == (f"tool:{JIRA_CREATE}",)

    disposition, events, port, clock = await _drive()

    assert (disposition.status, disposition.reason) == ("yielded", "capability_wait")
    (yielded,) = [e for e in events if e.type == "run.yielded"]
    assert yielded.data["reason"] == "capability_wait"
    not_before = datetime.fromisoformat(yielded.data["notBefore"].replace("Z", "+00:00"))
    expected = clock.now() + timedelta(seconds=CAPABILITY_RECHECK_S[0])
    assert abs((not_before - expected).total_seconds()) < 1
    assert not [e for e in events if e.type == "run.failed"]
    assert port.calls == []
