"""The connector type of a source that another system pushes into.

Nothing is read from a source, so every sync method does nothing, and a full sync must unlink nothing. A record's
content is not looked up through this class by the caller's id (``externalRecordId`` is the caller's own).

``check_every_source`` is what start-up does for the sources that are there.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app import edition_services
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AccessLimit,
    CollectionNames,
    Connectors,
    PermissionModel,
)
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.data_store.graph_data_store import RESYNC_FIELDS
from app.connectors.core.constants import IconPaths
from app.connectors.core.interfaces.connector.apps import App
from app.connectors.core.registry.connector_builder import (
    ConnectorBuilder,
    ConnectorScope,
    SyncStrategy,
)
from app.connectors.core.registry.filters import FilterOptionsResponse
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.custom_source import credentials, old_text, watch
from app.connectors.sources.custom_source.model import SOURCE_TYPE, is_custom_source
from app.connectors.sources.custom_source.stream import stream_stored_content
from app.core.org_jobs import for_each_org, of_org

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from fastapi.responses import StreamingResponse

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.models.entities import Record

logger = logging.getLogger(__name__)


class CustomSourceApp(App):
    def __init__(self, connector_id: str) -> None:
        super().__init__(Connectors.CUSTOM_SOURCE, "Custom Sources", connector_id)


@ConnectorBuilder(SOURCE_TYPE)\
    .in_group("Custom Sources")\
    .with_supported_auth_types("NONE")\
    .with_description("Content that another system pushes into PipesHub")\
    .with_categories(["Knowledge Management"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_permission_model(PermissionModel.RECORD_LEVEL)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(SOURCE_TYPE))\
        .with_sync_strategies([SyncStrategy.MANUAL])\
        .with_scheduled_config(False, 0)\
        .with_sync_support(False)
        .with_agent_support(True)
    )\
    .build_decorator()
class CustomSourceConnector(BaseConnector):
    # The processor holds only org-level state, so the org's sources share one.
    shares_org_processor = True

    def __init__(
        self,
        logger: logging.Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            CustomSourceApp(connector_id), logger, data_entities_processor, data_store_provider, config_service,
            connector_id, scope, created_by,
        )
        self.connector_name = Connectors.CUSTOM_SOURCE

    async def init(self) -> bool:
        return True

    async def test_connection_and_access(self) -> bool:
        return True

    async def get_signed_url(self, record: Record) -> str | None:
        return None

    async def stream_record(
        self, record: Record, user_id: str | None = None, convertTo: str | None = None,
    ) -> StreamingResponse:
        return await stream_stored_content(record, config_service=self.config_service, logger=self.logger)

    def full_sync_coverage(self) -> FullSyncCoverage:
        return FullSyncCoverage(lists_everything=False)

    async def run_sync(self) -> None:
        return

    async def run_incremental_sync(self) -> None:
        return

    def handle_webhook_notification(self, notification: dict) -> None:
        return

    async def cleanup(self) -> None:
        return

    async def reindex_records(self, record_results: list[Record]) -> None:
        files = [r for r in record_results if r.mime_type not in FOLDER_MIME_TYPES]
        await self.data_entities_processor.reindex_existing_records(files)

    async def get_filter_options(
        self, filter_key: str, page: int = 1, limit: int = 20, search: str | None = None, cursor: str | None = None,
    ) -> FilterOptionsResponse:
        return FilterOptionsResponse(success=True, options=[], page=page, limit=limit, has_more=False)

    @classmethod
    async def create_connector(
        cls,
        logger: logging.Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> CustomSourceConnector:
        return cls(logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)


async def settle_sources(
    processor: DataSourceEntitiesProcessor, graph_provider: Any, org_id: str, documents: list[dict],  # noqa: ANN401
) -> list[str]:
    """For the custom sources among one org's connector documents:

    - one holding groups or org-wide grants that this edition cannot write is closed to everyone, since their removals
      can no longer arrive;
    - a limit to the creator, which a release that did not know this type may have set, is cleared: the creator would
      read every item and nobody else any.

    A source for which that fails is not confirmed: it is closed and takes no push until a later try succeeds. Returns
    the ids of those."""
    edition = edition_services.custom_source_edition()
    # Closing goes by what the edition has at all, so that a state that cannot be read closes nothing for good.
    # Opening goes by what can be written now.
    no_groups = edition.groups is None
    current = await edition.can_update_shared_access()
    failed: list[str] = []
    for document in documents:
        if not is_custom_source(document):
            continue
        connector_id = document.get("_key") or document.get("id")
        limit, pending = document.get("accessLimit"), document.get("accessCheckPending")
        # Only a NONE that says it waits for this check is lifted: one for a resync, or for no known reason, stays.
        waits = any(document.get(field) for field in RESYNC_FIELDS)
        try:
            if limit == AccessLimit.NONE.value and (pending is not True or waits):
                pass
            elif no_groups and await _holds_shared_grants(graph_provider, org_id, connector_id, document):
                await processor.close_for_resync(connector_id, {"resyncReason": "shared_access"})
                logger.warning("Closed custom source %s: it holds grants to groups or the organization", connector_id)
            elif limit == AccessLimit.CREATOR.value or (pending and limit != AccessLimit.NONE.value):
                if not (no_groups or current) and await _holds_shared_grants(
                        graph_provider, org_id, connector_id, document):
                    raise RuntimeError("its shared grants cannot be kept up to date now")
                await old_text.drain(processor.data_store_provider, org_id, connector_id)
                await processor.clear_access_limit(connector_id, PermissionModel.RECORD_LEVEL)
            elif pending:
                await old_text.drain(processor.data_store_provider, org_id, connector_id)
                if not await processor.reopen_after_check(
                    connector_id, PermissionModel.RECORD_LEVEL, only_unshared=not current,
                ):
                    raise RuntimeError("it changed while it was being checked")
            credentials.unconfirmed.discard(connector_id)
        except Exception as e:
            failed.append(connector_id)
            logger.error("Could not settle custom source %s: %s", connector_id, type(e).__name__)
            await _close_until_confirmed(processor, connector_id)
    return failed


async def _close_until_confirmed(processor: DataSourceEntitiesProcessor, connector_id: str) -> None:
    credentials.unconfirmed.add(connector_id)
    try:
        await processor.close_until_checked(connector_id)
    except Exception as e:
        # It may be open to readers, and this process is the one whose counters are scraped.
        watch.close_failed(connector_id)
        logger.error("Could not close custom source %s: %s", connector_id, type(e).__name__)


OpenGraph = Callable[[], "Awaitable[Any]"]
# the processor of one org
OpenProcessor = Callable[[str], "Awaitable[DataSourceEntitiesProcessor]"]


async def check_every_source(open_graph: OpenGraph, open_processor: OpenProcessor) -> bool:
    """One pass of ``settle_sources`` over the sources of every org, with its own reads, which raise: a failed list
    must not look like an org without sources. Once every org's sources have been listed, ``credentials`` lets pushes
    in. True when, in addition, every source is confirmed. Never raises."""
    unsettled: list[str] = []
    try:
        graph_provider = await open_graph()

        async def check(org_id: str) -> None:
            apps = of_org(await graph_provider.get_nodes_by_filters(
                CollectionNames.APPS.value, {"orgId": org_id}, raise_on_error=True), org_id)
            if any(is_custom_source(app) for app in apps):
                processor = await open_processor(org_id)
                unsettled.extend(await settle_sources(processor, graph_provider, org_id, apps))

        unlisted = await for_each_org(
            graph_provider, "custom_source_check", check, logger, raise_on_error=True)
    except Exception as e:
        logger.error("Could not check the custom sources: %s", type(e).__name__)
        return False
    if unlisted:
        return False
    credentials.sources_listed = True
    return not unsettled


async def check_until_done(
    open_graph: OpenGraph, open_processor: OpenProcessor, *, first_wait: float = 5, longest_wait: float = 300,
) -> None:
    """Repeats ``check_every_source``, with growing waits, until one pass confirms everything."""
    wait = first_wait
    while True:
        await asyncio.sleep(wait)
        wait = min(wait * 2, longest_wait)
        if await check_every_source(open_graph, open_processor):
            return


async def _holds_shared_grants(graph_provider: Any, org_id: str, connector_id: str, document: dict) -> bool:  # noqa: ANN401
    if document.get("orgGrantsAllowed"):
        return True
    return bool(await graph_provider.get_documents_paginated(
        CollectionNames.GROUPS.value, limit=1, filters={"orgId": org_id, "connectorId": connector_id},
        raise_on_error=True,
    ))
