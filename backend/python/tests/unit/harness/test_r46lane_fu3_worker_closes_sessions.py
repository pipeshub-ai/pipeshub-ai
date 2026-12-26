"""R46LANE-FU-3: a drained worker stop closes every aiohttp session the worker opened.

On lane ``l46a`` the worker logged ``Unclosed client session`` / ``Unclosed connector`` after ``worker.stopped``:
the engine plan's sandbox broker client, the process's own broker client (MCP runner, run_code), the egress proxy's
control-plane client and the pooled blob-storage session were never closed. These drive ``run_worker`` from start to
a SIGTERM with every outside service stubbed (no Docker, no network) and track each ``ClientSession`` it creates.
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from app import harness_main
from app.harness.engines import durable as durable_module
from app.harness.engines import worker as engine_worker_module
from app.harness.repositories import EgressControl
from app.harness.sandbox import client as sandbox_client
from app.modules.transformers.blob_storage import get_shared_session
from tests.support.harness_worker import Closable, stub_worker

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Claimer(Closable):
    """Stands in for the runs: what they open while the worker serves, then the operator's SIGTERM."""

    opened: list[aiohttp.ClientSession]
    assemblers: list[Any]
    # Set once the engines joined (their assembler is built): they join beside the runs once the broker answers.
    joined: asyncio.Event

    def __init__(self, **_: object) -> None:
        pass

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        loop.create_task(self._serve())

    async def _serve(self) -> None:
        _ = await _Claimer.joined.wait()
        # A run's sandbox code or MCP server takes the process's broker client; a run reads its inputs from storage.
        _ = await sandbox_client.process_broker_client.get()
        _ = get_shared_session()
        # An engine run's site grant or volume charge goes through the egress proxy's control plane.
        for assembler in _Claimer.assemblers:
            control = getattr(assembler, "_egress_control", None) or EgressControl(object())
            _ = control._control()._http()  # pyright: ignore[reportPrivateUsage]
        os.kill(os.getpid(), signal.SIGTERM)


class _Assembler(durable_module.PipesHubEngineAssembler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _Claimer.assemblers.append(self)
        _Claimer.joined.set()


class _Driver:
    def __init__(self, **_: object) -> None:
        pass


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[aiohttp.ClientSession]]:
    created: list[aiohttp.ClientSession] = []
    init = aiohttp.ClientSession.__init__

    def tracking(self: aiohttp.ClientSession, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(aiohttp.ClientSession, "__init__", tracking)
    yield created
    # A failing run's leftovers must not warn into later tests: their loop is gone, so they are detached, not closed.
    for session in created:
        if not session.closed:
            session.detach()


@pytest.fixture
def stubbed_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run_worker``'s outside services stubbed (``tests.support.harness_worker``); the claimer stands in for runs."""
    _Claimer.assemblers = []
    _Claimer.joined = asyncio.Event()
    _ = stub_worker(monkeypatch)
    monkeypatch.setattr(engine_worker_module, "PipesHubEngineAssembler", _Assembler)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)


@pytest.mark.usefixtures("stubbed_worker")
def test_r46lane_fu3_a_drained_stop_leaves_no_client_session_open(sessions: list[aiohttp.ClientSession]) -> None:
    async def serve_until_sigterm() -> None:
        await asyncio.wait_for(harness_main.run_worker(driver_type=_Driver, capabilities=object()), 30)  # pyright: ignore[reportArgumentType]

    asyncio.run(serve_until_sigterm())

    # Two plan brokers, two process brokers, the blob pool and the egress proxy's control client.
    assert len(sessions) == 6, f"the stand-in runs opened {len(sessions)} sessions"
    left_open = [s for s in sessions if not s.closed]
    assert not left_open, f"{len(left_open)} of {len(sessions)} aiohttp sessions left open after worker.stopped"


def test_r46lane_fu3_runs_share_one_egress_control_client_closed_with_the_assembler() -> None:
    """A client per run left a connection pool open for each; the assembler's one client closes with it."""

    class _Services:
        def config_service(self) -> object:
            return object()

    async def scenario() -> None:
        assembler = durable_module.PipesHubEngineAssembler(_Services(), object())  # pyright: ignore[reportArgumentType]
        session = assembler._egress_control._control()._http()  # pyright: ignore[reportPrivateUsage]
        await assembler.aclose()
        assert session.closed

    asyncio.run(scenario())
