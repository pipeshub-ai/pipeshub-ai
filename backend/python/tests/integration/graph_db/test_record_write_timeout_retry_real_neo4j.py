"""A record write that waits on another writer's lock past the Neo4j transaction timeout is written again (#6823).

Indexing updates the records a sync has just written, so a later slice of ``on_new_records`` can
queue on their locks until the server ends its transaction with
``Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration``, or, for a statement
queued on the lock, ``LockClientStopped``. Both are a ``ClientError``, not transient, so they were
not retried and the sync failed. Here a second session holds a record's
write lock, as indexing does, and the transaction timeout is 4 s (``NEO4J_TRANSACTION_TIMEOUT``, when set,
wins: on a heavily loaded host one record write takes longer). It must be shorter than the server's own wait for a lock
(``db.lock_acquisition_timeout``, 10 s in the integration Compose file, for other suites): a writer queued on the held lock
meets whichever limit comes first, and the server's ends it with ``LockAcquisitionTimeout``, a transient error a different
retry handles, not the transaction timeout this file is about (at an equal 10 s the test took either by chance). The retried write's own limit, unit-tested
in ``test_transaction_timeout_classification.py``, is set to the same here so it measures the retry, not the
host. The wait before the retry is where the holder lets go, so each test is deterministic.

    docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml up -d --wait neo4j-graph-it
    cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 \\
      pytest tests/integration/graph_db/test_record_write_timeout_retry_real_neo4j.py -m integration
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j.exceptions import DriverError, Neo4jError

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as dsep,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync.run_context import (
    RecordOutcome,
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
)
from app.models.entities import RecordGroupType, RecordType, TicketRecord
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(900)]

logger = logging.getLogger("record-write-timeout-it")


class _Env:
    def __init__(self, provider: Neo4jProvider, run_id: str) -> None:
        self.provider = provider
        self.org_id = f"org-{run_id}"
        self.connector_id = f"jira-{run_id}"
        self.processor = dsep.DataSourceEntitiesProcessor(logger, GraphDataStore(logger, provider), MagicMock())
        self.processor.org_id = self.org_id
        producer = MagicMock()
        producer.send_messages = AsyncMock(side_effect=lambda _topic, messages: [True] * len(messages))
        producer.send_event = AsyncMock(return_value=True)
        producer.send_message = AsyncMock(return_value=True)
        self.processor.messaging_producer = producer
        self._holder = None

    def issue(self, ext: str, revision: str = "1", *, record_id: str | None = None) -> TicketRecord:
        record = TicketRecord(
            org_id=self.org_id, record_name=f"issue {ext}", record_type=RecordType.TICKET, external_record_id=ext,
            external_revision_id=revision, version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA,
            connector_id=self.connector_id, mime_type="application/blocks", external_record_group_id="proj-1",
            record_group_type=RecordGroupType.PROJECT,
        )
        if record_id is not None:
            record.id = record_id
        return record

    async def hold(self, record_id: str) -> None:
        """Take the record's write lock in a transaction of its own, as an indexing update does."""
        session = self.provider.client.driver.session(database="neo4j")
        tx = await session.begin_transaction()
        await tx.run("MATCH (r:Record {id: $id}) SET r.heldBy = 'indexing'", id=record_id)
        self._holder = (session, tx)

    async def release(self) -> None:
        if self._holder is not None:
            session, tx = self._holder
            self._holder = None
            await tx.rollback()
            await session.close()

    async def stored(self, record_id: str) -> dict | None:
        return await self.provider.get_document(record_id, CollectionNames.RECORDS.value)


_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)")
_DURATION_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _seconds(value: object) -> float:
    """A Neo4j duration setting in seconds: ``10s``, ``2m``, and the compound form ``SHOW SETTINGS`` prints (``1s500ms``). ``0s`` is no limit (0.0).
    A value that is not a duration fails the test, not "no limit": that would skip the check this exists for."""
    text = str(value).strip().lower()
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text.replace(" ", ""):
        pytest.fail(f"cannot read the server's lock acquisition timeout {value!r} as a duration")
    return sum(float(n) * _DURATION_UNITS[u] for n, u in parts)


@pytest.mark.parametrize(("text", "seconds"), [("10s", 10.0), ("1s500ms", 1.5), ("2m", 120.0), ("1h2m3s", 3723.0), ("0s", 0.0), ("250ms", 0.25)])
def test_a_neo4j_duration_is_read_whole_including_the_compound_form(text: str, seconds: float) -> None:
    assert _seconds(text) == pytest.approx(seconds)


def test_a_value_that_is_not_a_duration_fails_rather_than_meaning_no_limit() -> None:
    with pytest.raises(pytest.fail.Exception):
        _seconds("soon")


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    timeout = os.environ.get("NEO4J_TRANSACTION_TIMEOUT", "4")
    monkeypatch.setenv("NEO4J_TRANSACTION_TIMEOUT", timeout)
    monkeypatch.setattr(graph_data_store, "_RETRY_TRANSACTION_TIMEOUT", float(timeout), raising=False)
    try:
        provider = await connect_neo4j(logger, monkeypatch)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    lock_wait = await provider.client.execute_query(
        "SHOW SETTINGS YIELD name, value WHERE name = 'db.lock_acquisition_timeout' RETURN value", plain=True)
    waits = _seconds(lock_wait[0]["value"]) if lock_wait else 0.0
    if waits and float(timeout) >= waits:
        await provider.disconnect()
        pytest.fail(f"the transaction timeout ({timeout} s) must be below the server's lock acquisition timeout ({waits:g} s), or a writer on a "
                    "held lock gets LockAcquisitionTimeout, not the transaction timeout this file tests")
    e = _Env(provider, uuid.uuid4().hex[:8])
    try:
        yield e
    finally:
        await e.release()
        await provider.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.orgId = $o DETACH DELETE n",
            parameters={"c": e.connector_id, "o": e.org_id},
        )
        await provider.disconnect()


def _released_by(env: _Env) -> AsyncMock:
    """The wait before a retry: the competing writer commits meanwhile."""
    return AsyncMock(side_effect=env.release)


async def test_a_slice_that_timed_out_on_a_held_lock_is_written_again_and_the_sync_goes_on(env: _Env) -> None:
    busy = env.issue("busy")
    await env.processor.on_new_records([(busy, [])])
    await env.hold(busy.id)
    batch = [(env.issue("n1"), []), (env.issue("n2"), []), (env.issue("busy", "2", record_id=busy.id), []), (env.issue("n3"), [])]
    wait = _released_by(env)
    stats = SyncRunStats()
    token = bind_run_stats(stats)
    try:
        with patch.object(dsep, "_RECORDS_PER_TRANSACTION", 2), patch.object(dsep, "wait_out_timeout", wait, create=True), patch.object(
            env.processor, "_write_records_slice", wraps=env.processor._write_records_slice
        ) as slices:
            saved = await env.processor.on_new_records(batch)
    finally:
        reset_run_stats(token)

    assert wait.await_count == 1
    assert [len(c.args[0]) for c in slices.await_args_list] == [2, 2, 1, 1], "the committed slice is not written again"
    assert len(saved) == 4
    for record, _ in batch:
        assert await env.stored(record.id) is not None, record.external_record_id
    assert (await env.stored(busy.id))["externalRevisionId"] == "2"
    assert stats.records[RecordOutcome.FAILED] == 0


async def test_a_decorated_write_that_timed_out_runs_once_more(env: _Env) -> None:
    busy = env.issue("busy")
    await env.processor.on_new_records([(busy, [])])
    await env.hold(busy.id)
    wait = _released_by(env)

    with patch.object(graph_data_store, "wait_out_timeout", wait, create=True):
        await env.processor.on_record_content_update(env.issue("busy", "2", record_id=busy.id), [])

    assert wait.await_count == 1
    assert (await env.stored(busy.id))["externalRevisionId"] == "2"


async def test_a_lock_held_past_every_retry_fails_the_call_with_the_timeout_and_keeps_what_committed(env: _Env) -> None:
    busy = env.issue("busy")
    await env.processor.on_new_records([(busy, [])])
    await env.hold(busy.id)
    batch = [(env.issue("n1"), []), (env.issue("busy", "2", record_id=busy.id), [])]
    wait = AsyncMock()

    # The timeout itself, or the driver's "Transaction failed" raised from it on the statement after it.
    with patch.object(dsep, "_RECORDS_PER_TRANSACTION", 1), patch.object(dsep, "wait_out_timeout", wait, create=True), pytest.raises(
        (Neo4jError, DriverError)
    ) as raised:
        await env.processor.on_new_records(batch)

    assert env.provider.is_transaction_timeout(raised.value), type(raised.value).__name__
    assert wait.await_count == 2, "the timeout budget (two retries)"
    await env.release()
    assert await env.stored(batch[0][0].id) is not None
    assert (await env.stored(busy.id))["externalRevisionId"] == "1", "the timed-out write rolled back whole"
