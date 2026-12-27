"""Two saves of one agent at the same moment, on a real Neo4j and ArangoDB. Cases in ``agent_save_overlap_support``;
PostgreSQL in ``postgres/test_agent_save_overlap.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import agent_save_overlap_support as cases
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("agent-save-overlap-it")


# "neo4j-auto": each statement commits alone unless a caller asks for a real transaction, as a save does.
@pytest.fixture(params=["neo4j", "neo4j-auto", "arango"])
async def agent(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.Agent]:
    if request.param in ("neo4j-auto", "neo4j-off"):
        monkeypatch.setenv("NEO4J_EXPLICIT_TRANSACTIONS", "false")
    else:
        monkeypatch.delenv("NEO4J_EXPLICIT_TRANSACTIONS", raising=False)
    monkeypatch.setenv("NEO4J_CREATE_TRANSACTIONS", "false" if request.param == "neo4j-off" else "true")
    store = request.param.split("-")[0]
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, "agent_save_overlap_it"))
        except Exception as exc:
            backend_unavailable(store, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        run = uuid.uuid4().hex[:10]
        opened = cases.Agent(graph, f"org-overlap-{run}", run)
        cleanup.push_async_callback(opened.remove)
        yield opened


async def test_a_save_does_not_undo_a_limit_set_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_undo_a_limit_set_meanwhile(agent)


async def test_a_save_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(agent)


async def test_a_save_does_not_widen_an_agent_that_lost_its_account_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_widen_an_agent_that_lost_its_account_meanwhile(agent)


async def test_the_account_is_not_changed_when_a_source_was_added_meanwhile(agent: cases.Agent) -> None:
    await cases.check_the_account_is_not_changed_when_a_source_was_added_meanwhile(agent)


async def test_the_account_of_an_unchanged_agent_is_changed(agent: cases.Agent) -> None:
    await cases.check_the_account_of_an_unchanged_agent_is_changed(agent)


async def test_a_conversion_shares_the_agent_only_when_it_is_saved(agent: cases.Agent) -> None:
    await cases.check_a_conversion_shares_the_agent_only_when_it_is_saved(agent)


async def test_a_refused_save_changes_nothing(agent: cases.Agent) -> None:
    await cases.check_a_refused_save_changes_nothing(agent)


async def test_the_later_save_waits_and_reads_what_the_earlier_one_left(agent: cases.Agent) -> None:
    await cases.check_the_later_save_waits_and_reads_what_the_earlier_one_left(agent)


# "neo4j-off": with NEO4J_CREATE_TRANSACTIONS=false too, no save holds the agent. Saves one after the other are as with a hold.
@pytest.mark.parametrize("agent", ["neo4j-off"], indirect=True)
@pytest.mark.parametrize("check", [
    cases.check_a_save_does_not_undo_a_limit_set_meanwhile,
    cases.check_the_account_of_an_unchanged_agent_is_changed,
    cases.check_a_conversion_shares_the_agent_only_when_it_is_saved,
    cases.check_a_refused_save_changes_nothing,
])
async def test_saves_one_after_the_other_need_no_transaction(agent: cases.Agent, check: Callable[[cases.Agent], Awaitable[None]]) -> None:
    await check(agent)
