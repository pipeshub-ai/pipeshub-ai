"""The registry's instance writes answer None for a failed store call unless the caller asks them to raise.

A route asks (``raise_on_error=True``) so an outage reaches its catch-all and answers 503; every other caller keeps the
None. Not found and no access stay None either way. The real ConnectorRegistry runs on the create harness's graph.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.connectors.core.registry.connector_registry import (
    ConnectorInstanceNotDeletedError,
)
from app.core.db.errors import ConnectionLost
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_text_free
from tests.unit.connectors.api.test_router_create_rollback import (
    APPS,
    NAME,
    ORG,
    USER,
    Graph,
    _registry,
)
from tests.unit.connectors.api.test_router_store_write_outage import (
    WriteDownGraph,
    _instance_reads,
)


def _outage() -> ConnectionError:
    """A new outage per raise: a shared one would carry each earlier test's traceback."""
    return ConnectionError("graph down")


class ReadDownGraph(WriteDownGraph):
    """A graph whose reads fail: the strict read raises, the soft one answers None as the providers do."""

    def __init__(self, **kw: Any) -> None:  # noqa: ANN401
        super().__init__(**kw)
        self.reads_fail = False

    async def get_document(self, key: str, collection: str, **kw: Any) -> Any:  # noqa: ANN401
        if not self.reads_fail:
            return await super().get_document(key, collection, **kw)
        if kw.get("raise_on_error"):
            raise _outage()
        return None


async def _update(graph: Graph, **kw: Any) -> Any:  # noqa: ANN401
    return await _registry(graph).update_connector_instance("c1", {"isActive": True}, USER, ORG, is_admin=True, **kw)


async def _create(graph: Graph, **kw: Any) -> Any:  # noqa: ANN401
    return await _registry(graph).create_connector_instance_on_configuration(
        "Drive", NAME + " new", "team", USER, ORG, is_admin=True, selected_auth_type="OAUTH", **kw
    )


# ---- update_connector_instance

async def test_an_update_whose_write_fails_raises_when_asked() -> None:
    graph = WriteDownGraph()
    graph.update_failure = outage = _outage()
    with pytest.raises(ConnectionError) as raised:
        await _update(graph, raise_on_error=True)
    assert raised.value is outage


async def test_an_update_whose_read_fails_raises_when_asked() -> None:
    graph = ReadDownGraph()
    graph.reads_fail = True
    with pytest.raises(ConnectionError):
        await _update(graph, raise_on_error=True)


@pytest.mark.parametrize("failing", ["read", "write"])
async def test_an_update_that_fails_without_asking_is_none(failing: str) -> None:
    graph = ReadDownGraph()
    graph.reads_fail = failing == "read"
    graph.update_failure = _outage() if failing == "write" else None
    assert await _update(graph) is None


async def test_an_update_of_a_missing_instance_is_none_when_asked() -> None:
    assert await _update(WriteDownGraph(with_connector=False), raise_on_error=True) is None


class RemovedOnWriteGraph(WriteDownGraph):
    """The instance is read, then removed before the write: every store's update_node answers False for a missing node."""

    async def update_node(self, key: str, collection: str, updates: dict[str, Any], **_: Any) -> bool:  # noqa: ANN401
        self.nodes[collection].pop(key, None)
        return False


@pytest.mark.parametrize("raise_on_error", [True, False])
async def test_an_update_whose_write_finds_no_instance_is_none(raise_on_error: bool) -> None:
    """A write that saved nothing is never reported as saved: the route answers its 404, not the merged document."""
    assert await _update(RemovedOnWriteGraph(), raise_on_error=raise_on_error) is None


async def test_an_update_writes_when_the_graph_answers() -> None:
    graph = WriteDownGraph()
    assert (await _update(graph, raise_on_error=True))["isActive"] is True
    assert graph.nodes[APPS]["c1"]["isActive"] is True


# ---- create_connector_instance_on_configuration

async def test_a_create_whose_write_fails_raises_when_asked_and_leaves_the_log_to_the_caller(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = _outage()
    with caplog.at_level(logging.DEBUG), pytest.raises(ConnectionError):
        await _create(graph, raise_on_error=True)
    failures = [r.getMessage() for r in caplog.records if log_record_fields(r).get("outcome") == "failure"]
    assert failures == [] and not [r for r in caplog.records if r.levelno >= logging.WARNING]
    if caplog.records:
        assert_text_free(caplog.records, "graph down")


async def test_a_create_whose_org_read_fails_raises_when_asked() -> None:
    graph = ReadDownGraph(with_connector=False)
    graph.reads_fail = True
    with pytest.raises(ConnectionError):
        await _create(graph, raise_on_error=True)
    assert graph.created == []


@pytest.mark.parametrize("failing", ["org read", "write"])
async def test_a_create_that_fails_without_asking_is_none(failing: str) -> None:
    graph = ReadDownGraph(with_connector=False)
    graph.reads_fail = failing == "org read"
    graph.upsert_failure = _outage() if failing == "write" else None
    assert await _create(graph) is None


async def test_a_create_whose_edge_write_fails_discards_its_node_then_raises_when_asked() -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.edge_writes_raise = _outage()
    with pytest.raises(ConnectionError):
        await _create(graph, raise_on_error=True)
    assert graph.connectors() == [] and graph.deleted == graph.created


async def test_a_create_whose_discard_fails_still_says_the_instance_stayed() -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.edge_writes_raise = _outage()
    graph.delete_answer = ConnectionError("graph down again")
    with pytest.raises(ConnectorInstanceNotDeletedError):
        await _create(graph, raise_on_error=True)


# ---- a node write that raised may have committed

@pytest.mark.parametrize("asked", [True, False], ids=["asked", "not asked"])
async def test_a_create_whose_node_write_landed_before_its_answer_was_lost_discards_it(asked: bool) -> None:
    graph = WriteDownGraph(with_connector=False)
    outage = _outage()
    graph.upsert_failure, graph.upsert_lands = outage, True
    if asked:
        with pytest.raises(ConnectionError) as raised:
            await _create(graph, raise_on_error=True)
        assert raised.value is outage
    else:
        assert await _create(graph) is None
    assert graph.connectors() == [] and graph.deleted == graph.created


async def test_a_create_whose_node_write_did_not_land_deletes_nothing() -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = _outage()
    with pytest.raises(ConnectionError):
        await _create(graph, raise_on_error=True)
    assert graph.deleted == []


@pytest.mark.parametrize("failing", ["read", "delete"])
async def test_a_create_whose_lost_node_write_cannot_be_checked_or_removed_says_the_instance_may_stay(failing: str) -> None:
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure, graph.upsert_lands = _outage(), True
    if failing == "read":
        _instance_reads(graph, ConnectionError("graph down again"))
    else:
        graph.delete_answer = ConnectionError("graph down again")
    with pytest.raises(ConnectorInstanceNotDeletedError):
        await _create(graph, raise_on_error=True)


@pytest.mark.parametrize(
    "refused",
    [ConnectionError("graph down from ConnectionRefusedError"), ConnectionLost("cannot connect", retry_safe=True)],
    ids=["refused", "postgres-not-sent"],
)
async def test_a_create_whose_node_write_never_reached_the_store_raises_it_without_a_check(refused: Exception) -> None:
    """A refused connection cannot have committed: no read or delete (both would fail in the same outage) turns it into
    a 500, so the route keeps its 503."""
    if isinstance(refused, ConnectionError):
        refused.__cause__ = ConnectionRefusedError(111, "Connection refused")
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = refused
    graph.delete_answer = ConnectionError("graph down again")
    _instance_reads(graph, AssertionError("no read of a write that never left"))
    with pytest.raises(type(refused)) as raised:
        await _create(graph, raise_on_error=True)
    assert raised.value is refused and graph.deleted == []


async def test_a_create_whose_last_attempt_was_refused_after_an_earlier_one_was_lost_checks_for_the_node() -> None:
    """A driver that retries (Neo4j auto-commit) raises the last attempt from its refusal and keeps the earlier attempt,
    which may have committed, only in the suppressed context."""
    earlier = ConnectionError("connection reset after the write was sent")
    last = ConnectionError("graph down")
    last.__cause__ = ConnectionRefusedError(111, "Connection refused")
    last.__context__ = earlier
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure, graph.upsert_lands = last, True
    with pytest.raises(ConnectionError) as raised:
        await _create(graph, raise_on_error=True)
    assert raised.value is last
    assert graph.connectors() == [] and graph.deleted == graph.created


def _attempts(*failures: Exception) -> Exception:
    """The error a retrying driver raises: each attempt's failure raised while the one before it is handled, as Neo4j's
    auto-commit retries do (``neo4j_client.py``), so the earlier attempts are only in the implicit context."""
    try:
        raise failures[0]
    except Exception as earlier:
        return earlier if len(failures) == 1 else _attempts(*failures[1:])


def _refused() -> ConnectionError:
    error = ConnectionError("graph down")
    error.__cause__ = ConnectionRefusedError(111, "Connection refused")
    return error


async def test_a_create_whose_attempts_were_all_refused_raises_without_a_check() -> None:
    last = _attempts(_refused(), _refused(), _refused())
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure = last
    _instance_reads(graph, AssertionError("no read of a write that never left"))
    with pytest.raises(ConnectionError) as raised:
        await _create(graph, raise_on_error=True)
    assert raised.value is last and graph.deleted == []


async def test_a_create_whose_retry_reached_the_store_after_a_refusal_checks_for_the_node() -> None:
    """The retry's own failure names no cause, so it inherits the first attempt's refusal only as context: its write
    may have landed."""
    last = _attempts(_refused(), ConnectionError("connection closed after the write was sent"))
    graph = WriteDownGraph(with_connector=False)
    graph.upsert_failure, graph.upsert_lands = last, True
    with pytest.raises(ConnectionError) as raised:
        await _create(graph, raise_on_error=True)
    assert raised.value is last
    assert graph.connectors() == [] and graph.deleted == graph.created
