"""Adding grants to a stored record keeps every grant it has. The edges written on each graph store are checked in
``tests/integration/graph_db/test_record_permission_adds_real_backends.py``; these pin the processor's own rules."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.models.permission import EntityType, Permission, PermissionType
from tests.support.log_capture import assert_not_logged
from tests.unit.connectors.core.test_permission_change_cache_invalidation import (
    CONNECTOR,
    ORG,
    _dropped_after_commit,
    _processor,
    _record,
)

_NOTIFY = (
    "app.connectors.core.base.data_processor.data_source_entities_processor."
    "notify_connector_permissions_changed"
)
GRANT = Permission(email="bob@example.com", type=PermissionType.READ, entity_type=EntityType.USER)


def _tx(stored: dict | None) -> AsyncMock:
    tx = AsyncMock()
    tx.get_record_by_key = AsyncMock(return_value=stored)
    return tx


@pytest.fixture
def events() -> list:
    return []


@pytest.fixture
def notify(events) -> AsyncMock:
    async def record(connector_id, org_id=None) -> None:
        events.append(("drop", connector_id, org_id))

    with patch(_NOTIFY, new=AsyncMock(side_effect=record)) as mock:
        yield mock


def _licensed(proc, *, licensed: bool = True) -> None:
    proc.skips_permission_writes = AsyncMock(return_value=not licensed)


async def test_grants_are_added_without_replacing_the_stored_ones(events, notify) -> None:
    tx = _tx({"orgId": ORG, "connectorId": CONNECTOR})
    proc = _processor(tx, events)
    _licensed(proc)
    record = _record()

    with patch.object(proc, "_handle_record_permissions", new=AsyncMock()) as write:
        await proc.add_record_permissions(record, [GRANT])

    write.assert_awaited_once_with(record, [GRANT], tx, replace=False)
    _dropped_after_commit(events)


async def test_a_record_of_another_connector_gets_no_grant(events, notify) -> None:
    proc = _processor(_tx({"orgId": ORG, "connectorId": "another-connector"}), events)
    _licensed(proc)

    with patch.object(proc, "_handle_record_permissions", new=AsyncMock()) as write:
        await proc.add_record_permissions(_record(), [GRANT])

    write.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.parametrize("licensed", [True, False])
async def test_nothing_to_add_or_an_unlicensed_connector_writes_nothing(events, notify, licensed: bool) -> None:
    tx = _tx({"orgId": ORG, "connectorId": CONNECTOR})
    proc = _processor(tx, events)
    _licensed(proc, licensed=licensed)

    with patch.object(proc, "_handle_record_permissions", new=AsyncMock()) as write:
        await proc.add_record_permissions(_record(), [GRANT] if not licensed else [])

    write.assert_not_awaited()
    tx.get_record_by_key.assert_not_awaited()
    notify.assert_not_awaited()


async def test_a_failed_write_is_raised_and_logged_without_its_text(events, notify, caplog) -> None:
    proc = _processor(_tx({"orgId": ORG, "connectorId": CONNECTOR}), events)
    _licensed(proc)
    proc.logger = logging.getLogger("tests.add_record_permissions")

    failing = AsyncMock(side_effect=ConnectionError("graph at db.internal:7687 refused bob@example.com"))
    with patch.object(proc, "_handle_record_permissions", new=failing), caplog.at_level(logging.WARNING):
        with pytest.raises(ConnectionError):
            await proc.add_record_permissions(_record(), [GRANT])

    assert "ConnectionError" in caplog.text
    assert_not_logged(caplog.records, "db.internal", "bob@example.com")
    # A grant may have committed before the failure: the cache must not keep denying it.
    notify.assert_awaited_once_with(CONNECTOR, ORG)


async def test_a_failure_before_any_grant_drops_nothing(events, notify) -> None:
    tx = _tx({"orgId": ORG, "connectorId": CONNECTOR})
    tx.get_record_by_key = AsyncMock(side_effect=ConnectionError("graph down"))
    proc = _processor(tx, events)
    _licensed(proc)

    with patch.object(proc, "_handle_record_permissions", new=AsyncMock()) as write:
        with pytest.raises(ConnectionError):
            await proc.add_record_permissions(_record(), [GRANT])

    write.assert_not_awaited()
    notify.assert_not_awaited()


# ---------------------------------------------------------------- removing grants


def _tx_with_delete(stored: dict | None) -> AsyncMock:
    tx = _tx(stored)
    tx.batch_delete_edges = AsyncMock(return_value=1)
    return tx


async def test_only_the_named_principals_edges_into_the_record_are_deleted(events, notify) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    proc = _processor(tx, events)
    _licensed(proc)

    await proc.remove_record_permissions(
        _record(), ["users/u-bob", "groups/g-5", "sourceAccounts/a-7", "organizations/org-1", "users/"])

    tx.batch_delete_edges.assert_awaited_once()
    edges = tx.batch_delete_edges.await_args.args[0]
    assert edges == [
        {"from_id": "u-bob", "from_collection": "users", "to_id": "rec-1", "to_collection": "records"},
        {"from_id": "g-5", "from_collection": "groups", "to_id": "rec-1", "to_collection": "records"},
        {"from_id": "a-7", "from_collection": "sourceAccounts", "to_id": "rec-1", "to_collection": "records"},
    ], "the organization's edge, and a name with no key, are never deleted"
    assert tx.batch_delete_edges.await_args.kwargs == {"collection": "permission"}
    _dropped_after_commit(events)


async def test_a_record_of_another_connector_loses_no_grant(events, notify) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": "another-connector"})
    proc = _processor(tx, events)
    _licensed(proc)

    await proc.remove_record_permissions(_record(), ["users/u-bob"])

    tx.batch_delete_edges.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.parametrize("licensed, principals", [(True, []), (True, ["organizations/o"]), (False, ["users/u-bob"])])
async def test_nothing_to_remove_or_an_unlicensed_connector_deletes_nothing(
        events, notify, licensed: bool, principals: list[str]) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    proc = _processor(tx, events)
    _licensed(proc, licensed=licensed)

    await proc.remove_record_permissions(_record(), principals)

    tx.batch_delete_edges.assert_not_awaited()
    notify.assert_not_awaited()


async def test_a_failed_delete_is_raised_and_logged_without_its_text(events, notify, caplog) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    tx.batch_delete_edges = AsyncMock(side_effect=ConnectionError("graph at db.internal:7687 refused u-bob"))
    proc = _processor(tx, events)
    _licensed(proc)
    proc.logger = logging.getLogger("tests.remove_record_permissions")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ConnectionError):
            await proc.remove_record_permissions(_record(), ["users/u-bob"])

    assert "ConnectionError" in caplog.text
    assert_not_logged(caplog.records, "db.internal", "u-bob")
    # A delete may have committed before the failure: the cache must not keep the wider access.
    notify.assert_awaited_once_with(CONNECTOR, ORG)


async def test_a_failure_before_any_delete_drops_nothing(events, notify) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    tx.get_record_by_key = AsyncMock(side_effect=ConnectionError("graph down"))
    proc = _processor(tx, events)
    _licensed(proc)

    with pytest.raises(ConnectionError):
        await proc.remove_record_permissions(_record(), ["users/u-bob"])

    tx.batch_delete_edges.assert_not_awaited()
    notify.assert_not_awaited()


async def test_a_deadlock_runs_the_removal_again_and_the_cache_is_dropped(events, notify, monkeypatch) -> None:
    monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

    class TransientError(Exception):
        pass

    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    tx.batch_delete_edges = AsyncMock(
        side_effect=[TransientError("{neo4j_code: Neo.TransientError.Transaction.DeadlockDetected}"), 1]
    )
    proc = _processor(tx, events)
    _licensed(proc)

    await proc.remove_record_permissions(_record(), ["users/u-bob"])

    assert tx.batch_delete_edges.await_count == 2
    assert notify.await_count == 2, "dropped after the failed attempt, which may have committed, and after the retry"
    assert events[-1] == ("drop", CONNECTOR, ORG)


@pytest.mark.parametrize("method", ["add_record_permissions", "remove_record_permissions"])
async def test_a_record_without_a_connector_id_is_refused(events, notify, method: str) -> None:
    tx = _tx_with_delete({"orgId": ORG, "connectorId": CONNECTOR})
    proc = _processor(tx, events)
    _licensed(proc)
    record = _record()
    record.connector_id = ""
    arg = [GRANT] if method == "add_record_permissions" else ["users/u-bob"]

    with patch.object(proc, "_handle_record_permissions", new=AsyncMock()) as write, pytest.raises(ValueError):
        await getattr(proc, method)(record, arg)

    write.assert_not_awaited()
    tx.batch_delete_edges.assert_not_awaited()
    tx.get_record_by_key.assert_not_awaited()
    notify.assert_not_awaited()
