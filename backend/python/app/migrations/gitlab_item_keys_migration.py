"""Bring the keys of the stored GitLab issues and merge requests in line when the service starts.

A sync does it before it writes anything (``ItemKeys``). A connector that is switched off, paused or cannot sign in
does not sync, while what it stored can still be opened and searched. So the service does it for every GitLab
connector, whatever its state, unless it is being deleted.

It runs beside the service, which does not wait for it, in one process at a time. A connector in line has a mark, so
every later start only reads one sync point per GitLab connector. What fails is left to the next start and to the
connector's next sync.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.connectors.services.ungranted_records import build_processor
from app.connectors.sources.gitlab.item_keys import LAST_SYNC, ItemKeys, is_in_line
from app.core.org_context import for_org
from app.migrations.file_type_requeue.migration import _list_apps, _org_of
from app.modules.indexing.connector_off_events import ConnectorState, connector_state
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.utils import error_class

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

LEASE_KEY = "pipeshub:migrations:gitlab_item_keys"
LEASE_TTL_SECONDS = 600
# As long as a lease lives: past that its holder has stopped, or is at work on a very large connector.
LEASE_TRIES = 20
LEASE_WAIT_SECONDS = 30.0
_JOB = "gitlab_item_keys"
_CONNECTOR_TYPES = frozenset({"gitlab", "gitlabpersonal"})


def _is_gitlab(app: dict[str, Any]) -> bool:
    return str(app.get("type") or "").replace(" ", "").lower() in _CONNECTOR_TYPES


async def run_gitlab_item_keys(
    graph_provider: IGraphDBProvider, data_store: DataStoreProvider, config_service: ConfigurationService, logger: Logger,
    *, lock: LeaderLock,
) -> bool:
    """True when every GitLab connector is in line."""
    # Another process at work: when it ends, all is in line and costs a read here. Without the lease after all tries it
    # is done as well, since two at once do no harm.
    for attempt in range(LEASE_TRIES):
        if attempt:
            await asyncio.sleep(LEASE_WAIT_SECONDS)
        if await lock.try_acquire():
            break
    complete = True
    for app in await _list_apps(graph_provider):
        org_id, connector_id = _org_of(app), app.get("_key") or app.get("id")
        if not _is_gitlab(app) or not org_id or not connector_id:
            continue
        if connector_state(app) in (ConnectorState.DELETING, ConnectorState.REMOVED):
            continue
        processor = None
        try:
            with for_org(str(org_id), job=_JOB):
                sync_point = SyncPoint(
                    connector_id=str(connector_id), org_id=str(org_id), sync_data_point_type=SyncDataPointType.RECORDS,
                    data_store_provider=data_store,
                )
                if is_in_line(await sync_point.read_sync_point(LAST_SYNC) or {}):
                    continue
                processor = await build_processor(logger, data_store, config_service, str(org_id))
                await ItemKeys(processor, str(connector_id), sync_point, logger).bring_in_line()
        except Exception as e:
            complete = False
            error_class.log_failure(logger, "migration.gitlab_item_keys.failed", e, include_error_text=False,
                                    connector_id=connector_id)
        finally:
            if processor is not None:
                await processor.cleanup()
        await lock.refresh()
    return complete


async def run_gitlab_item_keys_at_startup(
    graph_provider: IGraphDBProvider, data_store: DataStoreProvider, config_service: ConfigurationService, logger: Logger,
    *, redis_config: Any,
) -> None:
    """The start-up call, a task of its own: under a leader lease, which is given back when it ends."""
    lock = VectorMembershipBackfillLeaderLock(
        logger, redis_config, f"{_JOB}:{uuid4().hex}", ttl_seconds=LEASE_TTL_SECONDS, key=LEASE_KEY,
    )
    try:
        await run_gitlab_item_keys(graph_provider, data_store, config_service, logger, lock=lock)
    except Exception as e:
        error_class.log_failure(logger, "migration.gitlab_item_keys.failed", e, include_error_text=False)
    finally:
        await lock.release()
        await lock.close()
