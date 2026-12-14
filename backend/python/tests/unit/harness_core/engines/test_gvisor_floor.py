"""GV-1..GV-8: coding engines need gVisor on a production install.

The release profile's floor is gVisor. A production install (the override unset) whose broker offers only hardened
runc refuses the run before any sandbox, with ``gvisor_unavailable`` and an admin's sentence naming the install guide.
The documented dev/test override lowers the release floor to hardened runc. With ``runsc`` offered, gVisor is used,
override or not (the controller never takes a weaker runtime than it is offered at or above the floor).
"""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING

import pytest

from harness_core.engines.isolation import (
    GVISOR_MIN_RELEASE,
    GVISOR_REQUIRED_MESSAGE,
    GVISOR_UNAVAILABLE,
    INSTALL_GUIDE,
    OVERRIDE_ENV,
    isolation_refusal,
    override_on,
    release_floor,
)
from harness_core.sandbox.errors import BrokerUnavailable, IsolationUnavailable
from harness_core.sandbox.failover import FailoverSandboxBroker, SandboxProvider
from harness_core.sandbox.types import BrokerHealth, RuntimeMode
from harness_core.testing.ids import SeededIds
from harness_engines.release import engines_without_gvisor, release_default_wire
from tests.unit.harness_core.engines.test_controller import RecordingBroker, World, task

if TYPE_CHECKING:
    from harness_core.sandbox.ports import SandboxBroker

HARDENED = frozenset({RuntimeMode.DOCKER_HARDENED})
BOTH = frozenset({RuntimeMode.DOCKER_HARDENED, RuntimeMode.GVISOR})


def _release_floor_run(world: World, monkeypatch: pytest.MonkeyPatch, *, override: bool):  # noqa: ANN202
    if override:
        monkeypatch.setenv(OVERRIDE_ENV, "true")
    else:
        monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    floor = RuntimeMode(str(release_default_wire()["isolationMin"]))
    run = world.run()
    return dataclasses.replace(run, profile=dataclasses.replace(run.profile, isolation_min=floor))


async def test_gv1_production_without_runsc_refuses_the_engine_with_the_install_guide(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(modes=HARDENED)
    run = _release_floor_run(world, monkeypatch, override=False)
    with caplog.at_level(logging.WARNING), pytest.raises(IsolationUnavailable) as refused:
        await world.controller.run_turn(run, task(0, "say ok"))
    assert refused.value.reason == GVISOR_UNAVAILABLE
    assert str(refused.value) == GVISOR_REQUIRED_MESSAGE
    assert str(refused.value).startswith(
        f"Coding engines need the gVisor sandbox runtime, release {GVISOR_MIN_RELEASE} or later, on this server — install guide: "
    )
    assert INSTALL_GUIDE.startswith("https://") and INSTALL_GUIDE in str(refused.value)
    assert world.broker.acquired == [] and world.host.mounted == 0
    assert [r.getMessage() for r in caplog.records if "engine.run.refused" in r.getMessage()]


async def test_gv2_the_dev_override_runs_the_engine_on_hardened_runc(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(modes=HARDENED)
    run = _release_floor_run(world, monkeypatch, override=True)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = world.broker.acquired
    assert spec.mode is RuntimeMode.DOCKER_HARDENED


@pytest.mark.parametrize("override", [False, True], ids=["production", "override"])
async def test_gv3_with_runsc_offered_gvisor_is_used(monkeypatch: pytest.MonkeyPatch, *, override: bool) -> None:
    world = World(modes=BOTH)
    run = _release_floor_run(world, monkeypatch, override=override)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = world.broker.acquired
    assert spec.mode is RuntimeMode.GVISOR


@pytest.mark.parametrize(
    ("value", "on"),
    [(None, False), ("", False), ("false", False), ("1", False), ("yes", False), ("true", True), (" TRUE ", True)],
)
def test_gv4_only_true_turns_the_override_on(value: str | None, *, on: bool) -> None:
    assert override_on(value) is on
    env = {} if value is None else {OVERRIDE_ENV: value}
    assert engines_without_gvisor(env) is on
    assert release_default_wire(env=env)["isolationMin"] == ("docker" if on else "gvisor")
    assert release_floor(override=on) is (RuntimeMode.DOCKER_HARDENED if on else RuntimeMode.GVISOR)


def test_gv5_an_org_floor_above_gvisor_keeps_the_plain_reason() -> None:
    refused = isolation_refusal(RuntimeMode.MICROVM)
    assert refused.reason == "mode_unavailable"
    assert isolation_refusal(RuntimeMode.K8S).reason == GVISOR_UNAVAILABLE


class CachingBroker(RecordingBroker):
    """Holds its modes as the remote client does: learned once, replaced only by a ``health`` that answers."""

    def __init__(self, *, cached: frozenset[RuntimeMode], answers: bool = True, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.cached = cached
        self.answers = answers

    def modes(self) -> frozenset[RuntimeMode]:
        return self.cached

    async def health(self) -> BrokerHealth:
        if not self.answers:
            raise BrokerUnavailable("broker unreachable: ClientConnectorError")
        answer = await super().health()
        self.cached = answer.modes
        return answer


def _caching(world: World, *, offers: frozenset[RuntimeMode], cached: frozenset[RuntimeMode], answers: bool = True) -> CachingBroker:
    return CachingBroker(
        cached=cached,
        answers=answers,
        clock=world.clock,
        ids=SeededIds(),
        modes=offers,
        egress_proxy=world.proxy,
        image_files=world.image_files,
    )


def _with_broker(world: World, broker: SandboxBroker) -> None:
    world.broker = broker  # type: ignore[assignment]
    world.controller = world.make_controller()


async def test_gv6_gvisor_installed_after_the_worker_started_is_used_at_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client learned hardened runc at open; the host has gained runsc since."""
    world = World()
    broker = _caching(world, offers=BOTH, cached=HARDENED)
    _with_broker(world, broker)
    run = _release_floor_run(world, monkeypatch, override=False)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = broker.acquired
    assert spec.mode is RuntimeMode.GVISOR


async def test_gv7_gvisor_gone_from_the_host_is_refused_before_any_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reverse: the client learned gVisor at open; the host no longer offers it."""
    world = World()
    broker = _caching(world, offers=HARDENED, cached=BOTH)
    _with_broker(world, broker)
    run = _release_floor_run(world, monkeypatch, override=False)
    with pytest.raises(IsolationUnavailable) as refused:
        await world.controller.run_turn(run, task(0, "say ok"))
    assert refused.value.reason == GVISOR_UNAVAILABLE
    assert broker.acquired == [] and world.host.mounted == 0


async def test_gv8_a_gvisor_provider_that_misses_health_is_still_tried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failover: the primary offers gVisor but misses this turn's health; the fallback answers with hardened runc
    only. The run must not be refused for isolation: acquire still tries the primary, as before the health check."""
    world = World()
    primary = _caching(world, offers=BOTH, cached=BOTH, answers=False)
    fallback = _caching(world, offers=HARDENED, cached=HARDENED)
    _with_broker(world, FailoverSandboxBroker([SandboxProvider("primary", primary), SandboxProvider("fallback", fallback)]))
    run = _release_floor_run(world, monkeypatch, override=False)
    outcome = await world.controller.run_turn(run, task(0, "say ok"))
    assert outcome.reason == "completed"
    [(spec, _)] = primary.acquired
    assert spec.mode is RuntimeMode.GVISOR
    assert fallback.acquired == []
