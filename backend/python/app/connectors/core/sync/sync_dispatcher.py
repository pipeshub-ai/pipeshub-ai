"""Publishing a sync request.

Submit publishes to ``sync-events`` and lets whichever process owns the
consumer pick it up. Here that is always this process.

`submit` takes identifiers, never a live connector. A `BaseConnector` holds
aiohttp sessions and DI-resolved clients; it cannot cross a process boundary, so
the consumer rebuilds it from the ids.

Admission is not decided here. `SyncCoordinator.begin` owns that, and this asks
it only whether publishing would be pointless because the connector is already
syncing.
"""

import logging
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_coordinator import get_coordinator
from app.services.messaging.config import Topic
from app.services.messaging.interface.producer import IMessagingProducer
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


@dataclass(frozen=True)
class SyncSpec:
    connector_id: str
    connector_name: str
    org_id: str
    full_sync: bool = False
    #: Published only because a restart cut this MANUAL connector's full sync
    #: short. Nobody asked for it after the restart, so the start handler checks
    #: it is still owed before it deletes anything (a stop may have landed while
    #: the event waited for the consumers to start).
    boot_resume: bool = False
    #: Shown in the run history (``SyncTrigger``). Unset, a boot resume reads as
    #: "resume" and anything else as "unknown".
    trigger: str | None = None
    #: The boot resume's licence: the claim's token. The consumer redeems it in the claim store before it starts the run, so a
    #: start whose licence was taken over (its holder stalled) is dropped.
    resume_licence: str | None = None
    #: The running row the licence's publisher judged dead: (start, last heartbeat). The start handler begins the licence over that run
    #: and over no other live run.
    resume_over_run: tuple[int, int] | None = None
    #: A follow-up a finished run re-issues: the token the start handler fences the row with before it begins (``begin_licence``, with no
    #: claim to redeem), so it never starts beside a run its process cannot see.
    row_fence: str | None = None


class SubmitResult(Enum):
    """Three outcomes, not a bool.

    `process_event` reads False as "transient failure, redeliver", so collapsing
    "already running" into the same value as "publish failed" would redeliver
    the event forever and stall the partition behind a healthy connector.
    """

    ACCEPTED = "accepted"
    DECLINED_RUNNING = "declined_running"
    FAILED = "failed"


class SyncDispatcher(Protocol):
    async def submit(self, spec: SyncSpec) -> SubmitResult: ...
    async def is_running(self, connector_id: str) -> bool: ...
    async def request_stop(self, connector_id: str) -> bool: ...


class SyncEventDispatcher:
    def __init__(self, logger: logging.Logger, producer: IMessagingProducer) -> None:
        self.logger = logger
        self._producer = producer

    async def submit(self, spec: SyncSpec) -> SubmitResult:
        if await self.is_running(spec.connector_id):
            return SubmitResult.DECLINED_RUNNING

        event_type = f"{spec.connector_name.replace(' ', '').lower()}.resync"
        now = str(get_epoch_timestamp_in_ms())
        try:
            await self._producer.send_message(
                topic=Topic.SYNC_EVENTS.value,
                message={
                    "eventType": event_type,
                    "payload": {
                        "orgId": spec.org_id,
                        "connector": spec.connector_name,
                        "connectorId": spec.connector_id,
                        "fullSync": spec.full_sync,
                        "origin": "CONNECTOR",
                        "trigger": spec.trigger or ("resume" if spec.boot_resume else "unknown"),
                        "createdAtTimestamp": now,
                        "updatedAtTimestamp": now,
                        "sourceCreatedAtTimestamp": now,
                        **({"bootResume": True} if spec.boot_resume else {}),
                        **({"resumeLicence": spec.resume_licence} if spec.resume_licence else {}),
                        **({"resumeOverRun": list(spec.resume_over_run)} if (spec.resume_licence or spec.row_fence) and spec.resume_over_run else {}),
                        **({"rowFence": spec.row_fence} if spec.row_fence else {}),
                    },
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
                key=spec.connector_id,
            )
        except Exception as e:
            self.logger.error(
                f"Failed to publish sync event for {spec.connector_id}: {e}"
            )
            return SubmitResult.FAILED
        return SubmitResult.ACCEPTED

    async def is_running(self, connector_id: str) -> bool:
        coordinator = get_coordinator()
        if coordinator is None:
            return False
        try:
            return await coordinator.is_running(connector_id)
        except Exception as e:
            self.logger.error(f"Could not read sync state for {connector_id}: {e}")
            return False

    async def request_stop(self, connector_id: str) -> bool:
        coordinator = get_coordinator()
        if coordinator is None:
            return False
        try:
            return await coordinator.request_stop(connector_id)
        except Exception as e:
            self.logger.error(f"Could not request stop for {connector_id}: {e}")
            return False


async def submit_or_owe(dispatcher: SyncDispatcher, graph_provider: "IGraphDBProvider", spec: SyncSpec) -> SubmitResult:
    """Submit a sync for a change at the source. Declined because one is running, the request is kept on the connector's
    row: that sync may have read the source before the change, and its finalizer re-issues the request."""
    result = await dispatcher.submit(spec)
    if result is SubmitResult.DECLINED_RUNNING:
        await graph_provider.update_node(
            spec.connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_RESYNC: True},
        )
        # The finalizer reads the flag after it releases the lease: if that sync ended before the flag landed,
        # nothing re-issues it, so ask again.
        if not await dispatcher.is_running(spec.connector_id):
            result = await dispatcher.submit(replace(spec, trigger="follow_up"))
    return result


class _Registry:
    dispatcher: SyncDispatcher | None = None


def set_dispatcher(dispatcher: SyncDispatcher) -> None:
    _Registry.dispatcher = dispatcher


def get_dispatcher() -> SyncDispatcher | None:
    return _Registry.dispatcher
