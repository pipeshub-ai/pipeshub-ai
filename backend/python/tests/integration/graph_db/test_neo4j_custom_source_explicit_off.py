"""With NEO4J_EXPLICIT_TRANSACTIONS=false the rows of a custom source are still locked for a whole block.

Environment: NEO4J_IT_URI, as for the writer's tests.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.custom_source import rules
from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.model import DeleteTarget
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    doc,
    s,  # noqa: F401 - one source over one store
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def auto_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set before the provider connects, which is when it is read."""
    monkeypatch.setenv("NEO4J_EXPLICIT_TRANSACTIONS", "false")


async def _until_blocked_or_done(source: Source, write: asyncio.Task) -> None:
    """Until the store shows a statement of this test's org waiting for another transaction's lock."""
    async with asyncio.timeout(30):
        while not write.done():
            waiting = await source.provider.client.execute_query(
                "SHOW TRANSACTIONS YIELD status, parameters WHERE status STARTS WITH 'Blocked' RETURN parameters")
            if any(source.org in str(row["parameters"]) for row in waiting):
                return
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("s", ["neo4j"], indirect=True)
async def test_a_row_that_the_clean_up_run_has_locked_stays_locked_until_it_is_done(
    auto_commit: None, s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    assert not s.provider.opens_explicit_transaction(None), "the setting is in force"
    outside = contextvars.copy_context()  # the client's request is no part of the run's transaction
    pushed = await s.writer.apply(s.ctx, [doc("doc", "ann", container=None)])
    await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    assert pushed[0].error is None and await s.record("doc") is None
    again = replace(doc("doc", "ann", container=None, version=3), restore_of=2)

    client: list[asyncio.Task[Any]] = []
    finished_while_locked: list[bool] = []
    still_named = CustomSourceCleanupTask._still_named

    async def and_a_client_sends_it_again(tx: Any, row: Any) -> bool:  # noqa: ANN401
        # Between the lock of the expired row and its removal.
        client.append(asyncio.create_task(s.writer.apply(s.ctx, [again]), context=outside))
        await _until_blocked_or_done(s, client[0])
        finished_while_locked.append(client[0].done())
        return await still_named(tx, row)

    monkeypatch.setattr(CustomSourceCleanupTask, "_still_named", staticmethod(and_a_client_sends_it_again))

    async def only_this_org(_: object) -> list[str]:
        return [s.org]

    monkeypatch.setattr("app.connectors.sources.custom_source.cleanup.org_ids", only_this_org)
    store = GraphDataStore(logging.getLogger("test"), s.provider)

    async def data_store() -> GraphDataStore:
        return store

    now = get_epoch_timestamp_in_ms() + 2 * rules.TOMBSTONE_MS  # the deleted row has expired
    cursor: dict = {}
    while True:
        result = await CustomSourceCleanupTask().run_batch(JanitorContext(
            app_container=SimpleNamespace(config_service=lambda: SimpleNamespace(), data_store=data_store), graph_provider=s.provider,
            config_service=SimpleNamespace(), raw_config_service=None, settings=None,
            task=SimpleNamespace(dry_run=False), cursor=cursor, attempts=AttemptLedger(TaskState(), now_ms=now),
            now_ms=now, logger=logging.getLogger("test"),
        ))
        if not result.more:
            break
        cursor = result.cursor

    outcomes = await client[0]
    assert finished_while_locked == [False], "the client's write waited for the block that held the row"
    assert [o.error for o in outcomes] == [None], outcomes
    assert (await s.row("item", "doc")).state == "live"
    assert await s.record("doc") is not None, "what the client sent after the delete is kept"
    assert await s.who("doc") == {"ann"}
