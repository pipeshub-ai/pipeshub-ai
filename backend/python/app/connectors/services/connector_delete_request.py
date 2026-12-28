"""Starting a connector's deletion: the part shared by the delete route and the purge of a deleted user."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.services.connector_intents import IntentWriteUnanswered
from app.connectors.services.delete_notices import intent_fields
from app.connectors.services.storage_release import (
    ASKED,
    PUT_BACK,
    record_pending_storage_release,
)
from app.core.org_context import spawn_in_request
from app.services.graph_db.common.cascade_retry import ended_by_lock_or_limit
from app.services.graph_db.conditions import EQ, IS_NULL, Cond
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.utils.error_class import chain_has, log_failure
from app.utils.store_deadline import store_deadline
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

# Reads of a status a running sync keeps moving (IDLE, SYNCING, ...) before the request gives up.
_MARK_ATTEMPTS = 5
# Seconds before each new try to clear the mark: a store that failed the request may be back a moment later.
_CLEAR_RETRY_SECONDS = (0.5, 1.0, 2.0)
# How long the graph may take to mark the connector, and again to clear the mark: somebody waits on a page for the answer.
REQUEST_WAIT_SECONDS = 15.0
# The store ends a statement itself; this ends the wait when the store does not even answer. Later than the store's own limit, so
# a statement it was still running has ended before the mark is cleared.
_NO_ANSWER_SECONDS = REQUEST_WAIT_SECONDS + 5.0


class ConnectorBusyError(RuntimeError):
    """The connector could not be marked for as long as the request may wait. Nothing was changed; asking again may work."""


async def request_connector_delete(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    producer: Any,  # noqa: ANN401 - the messaging producer
    org_id: str,
    connector_id: str,
    instance: dict[str, Any],
    *,
    config_service: Any,  # noqa: ANN401 - the service-wide ConfigurationService, not the org's
    actor: str,
    logger: logging.Logger,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> bool | None:
    """Marks the connector DELETING, records that its delete is owed, stops its sync and publishes ``<type>.delete``; the
    sync consumer deletes it.

    The caller has checked who may delete it and whether something still uses it. Returns False, having changed
    nothing, when the connector is already being deleted (or is gone): of concurrent requests only one marks it.
    Raises when the connector could not be marked or its delete not recorded, once the DELETING mark is gone:
    ``ConnectorBusyError`` when another write held the connector, or the graph did not answer, for as long as a request
    may wait. Once it is recorded it is under way, whatever becomes of the events: the storage-release loop starts one whose event never
    arrives. It is accepted too when nobody can say whether it is recorded or marked, as either is enough for that loop;
    if it turns out to be neither, the connector's status shows that it was not deleted. Returns None while not even the
    mark is certain: nobody may be told yet that the connector is being removed. The run that finds the mark tells them.

    ``recheck`` runs once the connector is marked, from when nobody can be given access to it, and before its delete is
    recorded: what it raises ends the request, with the mark cleared and no delete recorded or sent; a mark that cannot be
    cleared now is recorded as one to put back. A request cancelled
    before that has passed clears its mark too; one cancelled later is confirmed, and the loop ends it. Clearing leaves the
    connector without a status, whatever it was: a sync that was queued has to be started again.
    """
    connector_type = instance.get("type", "")

    # Marked before any event goes out. This service's own consumer runs the deletion and can finish before the
    # caller does, so a later write would hit a node that no longer exists; and a failed write here leaves the
    # connector and its sync untouched.
    deleting_at, step, marked = get_epoch_timestamp_in_ms(), "mark", True

    async def roll_back(*, may_be_unmarked: bool) -> bool | None:
        """``_unmark``, with what a refused delete needs when the mark cannot be cleared now. One coroutine, so that a cancel
        cannot come between what it reads and what it does. ``may_be_unmarked``: the store ended the mark and rolled it back, so
        there is none to clear, which would wait for the same lock again. Unless it was a second try, after one that was written
        and whose answer was lost: the read tells."""
        if may_be_unmarked and await _is_unmarked(graph_provider, connector_id):
            return True
        unmarked = await _unmark(graph_provider, connector_id, deleting_at, logger)
        if unmarked is None and step == "recheck":
            # The storage-release loop deletes what is marked, unless this says that it is to be put back: then it does that.
            try:
                await record_pending_storage_release(
                    config_service, org_id=org_id, connector_id=connector_id, state=PUT_BACK,
                    previousIsActive=bool(instance.get("isActive", False)), **intent_fields(instance, actor),
                )
            except Exception as e:
                # Neither store answers. The loop asks again whether an agent uses the connector before it takes the mark for a delete.
                log_failure(logger, "connector_delete.put_back_not_recorded", e, include_error_text=False, org_id=org_id, connector_id=connector_id)
        return unmarked

    try:
        async with asyncio.timeout(_NO_ANSWER_SECONDS):
            with store_deadline(time.monotonic() + REQUEST_WAIT_SECONDS):
                is_marked = await mark_deleting(graph_provider, connector_id, instance.get("status"), deleting_at)
        if not is_marked:
            logger.info(f"Connector {connector_id} is already being deleted; no second delete is sent")
            return False
        if recheck is not None:
            step = "recheck"
            await recheck()
        step = "record"
        # After the mark, so a record always means a confirmed delete: a sync that is starting can write its status over
        # the mark, and then only the record tells that from a request that died before it marked anything.
        await record_pending_storage_release(
            config_service, org_id=org_id, connector_id=connector_id,
            state=ASKED, previousIsActive=bool(instance.get("isActive", False)), **intent_fields(instance, actor),
        )
        step = "recorded"
    except asyncio.CancelledError:
        if step in ("mark", "recheck"):
            await _to_its_end(roll_back(may_be_unmarked=False))
        raise
    except Exception as e:
        held = step == "mark" and ended_by_lock_or_limit(e)
        # Only the record's write was not answered: the mark is there, and stays.
        marked = isinstance(e.__cause__, IntentWriteUnanswered)
        if not marked:
            # A ``TimeoutError`` is this side giving up: the store may write the mark yet.
            unmarked = await _to_its_end(roll_back(may_be_unmarked=held and not chain_has(e, TimeoutError)))
            if unmarked and held:
                raise ConnectorBusyError(f"connector {connector_id} could not be marked in time; its delete was not started") from e
            # A caller told of a failure must keep the connector; one refused by the recheck may lose it to a newer request.
            if unmarked or step == "recheck":
                raise
        log_failure(
            logger, "connector_delete.request_unanswered", e, level=logging.WARNING, include_error_text=False,
            org_id=org_id, connector_id=connector_id,
        )

    if step == "mark" and recheck is not None:
        return None  # never rechecked: the storage-release loop looks who uses the connector before it takes a mark for a delete
    if step == "recorded":  # else, if it is not deleted, nobody would turn it on again
        await _turn_off(graph_provider, producer, org_id, connector_id, instance, logger)

    event_type = f"{connector_type.replace(' ', '').lower()}.delete"
    delete_message = {
        "eventType": event_type,
        "payload": {
            "orgId": org_id,
            "connectorId": connector_id,
            "connectorType": connector_type,
            "appGroup": instance.get("appGroup"),
            "appGroupId": instance.get("appGroupId"),
            "scope": instance.get("scope"),
            "previousIsActive": instance.get("isActive", False),
            "initiatedBy": actor,
        },
        "timestamp": get_epoch_timestamp_in_ms(),
    }
    try:
        if await producer.send_message(topic="sync-events", message=delete_message, key=connector_id) is False:
            raise RuntimeError("the message broker did not accept the event")
    except Exception as e:
        log_failure(
            logger, "connector_delete.event_not_sent", e, level=logging.WARNING, include_error_text=False,
            org_id=org_id, connector_id=connector_id,
        )
    else:
        logger.info(f"Published {event_type} deletion event for connector {connector_id}")
    return True if marked else None


async def _turn_off(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    producer: Any,  # noqa: ANN401 - the messaging producer
    org_id: str,
    connector_id: str,
    instance: dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Sends ``appDisabled``, which stops the connector's sync early. Never raises: the delete stops it too."""
    # A put-back takes the next toggle number, so this event, handled after it, turns nothing off. Unnumbered it always does.
    toggle: dict[str, int] = {}
    with contextlib.suppress(Exception):
        stored = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
        toggle[ConnectorStateKeys.TOGGLE_SEQ] = int(stored.get(ConnectorStateKeys.TOGGLE_SEQ) or 0)
    try:
        disable_message = {
            "eventType": "appDisabled",
            "payload": {
                "orgId": org_id,
                "appGroup": instance.get("appGroup"),
                "appGroupId": instance.get("appGroupId"),
                "connectorId": connector_id,
                "apps": [instance.get("type", "").replace(" ", "").lower()],
                "scope": instance.get("scope"),
                **toggle,
            },
            "timestamp": get_epoch_timestamp_in_ms(),
        }
        await producer.send_message(topic="entity-events", message=disable_message)
        logger.info(f"Sent appDisabled event for connector {connector_id}")
    except Exception as e:
        logger.error(
            f"Failed to send appDisabled event for connector {connector_id}: {e}. "
            f"Sync services may continue running. Proceeding with deletion event."
        )


async def _to_its_end(cleanup: Coroutine[Any, Any, bool | None]) -> bool | None:
    """Waits for ``cleanup`` whatever cancels this request meanwhile, then lets the cancel go on. The task group a request
    runs in cancels it again each time it waits, so an unprotected clean-up would never reach the store."""
    task = spawn_in_request(cleanup)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        raise cancelled
    return task.result()


async def _is_unmarked(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    connector_id: str,
) -> bool:
    """Whether the connector is certainly not DELETING. A read, so it waits for no write that holds the connector."""
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_NO_ANSWER_SECONDS):
            with store_deadline(time.monotonic() + REQUEST_WAIT_SECONDS):
                app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        return app is None or app.get("status") != APP_STATUS_DELETING
    return False


async def _unmark(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    connector_id: str,
    deleting_at: int,
    logger: logging.Logger,
) -> bool | None:
    """Clears the DELETING mark set at ``deleting_at``, not a newer one. Whether the connector is certainly not DELETING;
    None when the store never answered."""
    apps = CollectionNames.APPS.value
    try:
        async with asyncio.timeout(_NO_ANSWER_SECONDS):
            with store_deadline(time.monotonic() + REQUEST_WAIT_SECONDS):
                for delay in (*_CLEAR_RETRY_SECONDS, None):
                    try:
                        await graph_provider.update_node_fields_if_match(
                            connector_id, apps,
                            {"status": None, "updatedAtTimestamp": get_epoch_timestamp_in_ms()},
                            {"status": APP_STATUS_DELETING, "updatedAtTimestamp": deleting_at},
                        )
                        app = await graph_provider.get_document(connector_id, apps, raise_on_error=True)
                    except Exception:
                        if delay is None:
                            raise
                        await asyncio.sleep(delay)
                    else:
                        return app is None or app.get("status") != APP_STATUS_DELETING
    except Exception:
        logger.exception(f"Could not clear DELETING for connector {connector_id}")
    return None


async def mark_deleting(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    connector_id: str,
    status: object,
    deleting_at: int,
) -> bool:
    """Sets DELETING only while the status is still the one last read (compare and set), so of concurrent requests
    exactly one moves it. A status a sync changed meanwhile is read again; False once it is DELETING or the node
    is gone."""
    apps = CollectionNames.APPS.value
    for _ in range(_MARK_ATTEMPTS):
        if status == APP_STATUS_DELETING:
            return False
        condition = Cond("status", IS_NULL) if status is None else Cond("status", EQ, status)
        updated = await graph_provider.update_nodes_if(
            apps, {connector_id: {"status": APP_STATUS_DELETING, "updatedAtTimestamp": deleting_at}}, [condition],
        )
        if connector_id in updated:
            return True
        current = await graph_provider.get_document(connector_id, apps, raise_on_error=True)
        if current is None:
            return False
        status = current.get("status")
    raise RuntimeError(f"the status of connector {connector_id} kept changing; its delete was not started")
