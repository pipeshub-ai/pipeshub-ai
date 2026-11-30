"""MODES-1..MODES-4: a runtime added to a running host is seen without restarting the process that holds the client.

A remote broker client learns the broker's modes when it opens. On a staging install, gVisor installed after the
worker started was offered by Node's picker (it asks the broker every 30 s) and refused by the worker, which still
held the modes from start-up, until the app was restarted. ``modes_for_floor`` asks the broker again when the modes
it holds cannot meet the floor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from aiohttp.test_utils import TestServer

from harness_core.deadline import DependencyTimeout
from harness_core.engines.controller import modes_for_floor
from harness_core.sandbox.auth import StaticBearerAuth
from harness_core.sandbox.errors import BrokerUnavailable
from harness_core.sandbox.failover import FailoverSandboxBroker, SandboxProvider
from harness_core.sandbox.remote.client import RemoteSandboxBroker
from harness_core.sandbox.remote.server import create_broker_app
from harness_core.sandbox.types import BrokerHealth, RuntimeMode
from harness_core.testing.clock import ManualClock
from harness_core.testing.sandbox import FakeSandboxBroker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

TOKEN = "test-broker-token"
HARDENED = frozenset({RuntimeMode.DOCKER_HARDENED})
BOTH = frozenset({RuntimeMode.DOCKER_HARDENED, RuntimeMode.GVISOR})


class CountingBroker(FakeSandboxBroker):
    def __init__(self, *, clock: ManualClock, modes: frozenset[RuntimeMode], fails: Exception | None = None) -> None:
        super().__init__(clock=clock, modes=modes)
        self.health_calls = 0
        self._fails = fails

    async def health(self) -> BrokerHealth:
        self.health_calls += 1
        if self._fails is not None:
            raise self._fails
        return await super().health()


@pytest.fixture
def fake() -> FakeSandboxBroker:
    return FakeSandboxBroker(clock=ManualClock(), modes=HARDENED)


@pytest.fixture
async def remote(fake: FakeSandboxBroker) -> AsyncIterator[RemoteSandboxBroker]:
    server = TestServer(create_broker_app(fake, StaticBearerAuth(TOKEN)))
    await server.start_server()
    client = await RemoteSandboxBroker.open(str(server.make_url("")), StaticBearerAuth(TOKEN))
    yield client
    await client.aclose()
    await server.close()


async def test_modes1_gvisor_added_after_open_is_seen_through_the_remote_client_and_failover(
    fake: FakeSandboxBroker, remote: RemoteSandboxBroker
) -> None:
    failover = FailoverSandboxBroker([SandboxProvider("primary", remote)])
    assert failover.modes() == HARDENED
    fake._modes = BOTH  # the host gained runsc after the client opened

    assert failover.modes() == HARDENED
    assert await modes_for_floor(failover, RuntimeMode.GVISOR) == BOTH
    assert failover.modes() == BOTH, "the client keeps the new modes, so failover's acquire tries this provider"


async def test_modes2_modes_that_meet_the_floor_do_not_ask_the_broker() -> None:
    broker = CountingBroker(clock=ManualClock(), modes=BOTH)
    assert await modes_for_floor(broker, RuntimeMode.GVISOR) == BOTH
    assert await modes_for_floor(broker, RuntimeMode.DOCKER_HARDENED) == BOTH
    assert broker.health_calls == 0


async def test_modes3_modes_short_of_the_floor_ask_once_and_return_the_answer() -> None:
    broker = CountingBroker(clock=ManualClock(), modes=HARDENED)
    assert await modes_for_floor(broker, RuntimeMode.GVISOR) == HARDENED
    assert broker.health_calls == 1


@pytest.mark.parametrize(
    "failure",
    [BrokerUnavailable("broker unreachable: ClientConnectorError"), DependencyTimeout("sandbox_broker", 5)],
    ids=["unavailable", "timeout"],
)
async def test_modes4_a_refresh_that_fails_is_raised_not_read_as_a_missing_runtime(failure: Exception) -> None:
    """The old modes lack the floor, so answering with them would report a missing runtime for a broker that did not
    answer (or a tool call's deadline that ran out)."""
    broker = CountingBroker(clock=ManualClock(), modes=HARDENED, fails=failure)
    with pytest.raises(type(failure)):
        _ = await modes_for_floor(broker, RuntimeMode.GVISOR)
    assert broker.health_calls == 1
