"""Starts the record-index projector (``app.modules.record_index.projector``) in the indexing service.

Off unless both release switches are on; then it starts only for a vector store whose provider has a document v2 writer
that serves a reader, and nothing is read or created before that.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.coverage import CoverageStore
from app.modules.indexing.vector_membership_backfill import _resolve_indexing_pipeline
from app.modules.record_index.projector import (
    FULL_PASS_LOOP_SHARE,
    FULL_PASS_MAX_PAUSE_S,
    start_projector_loop,
    switched_on,
)
from app.modules.record_index.projector_state import ConfigProjectorState
from app.utils.logging_fields import log_event
from app.utils.loop_share import LoopShare

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

#: The stores and the indexing pipeline are settled before the projector starts.
STARTUP_DELAY_SECONDS = 60.0
#: A pipeline that did not resolve (its store was down at start) is asked for again after this long, never given up on.
RESOLVE_RETRY_SECONDS = 60.0


async def run_record_index_projector_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    all_org_ids: Callable[[IGraphDBProvider], Awaitable[list[str]]],
    *,
    sleep: Any = asyncio.sleep,  # noqa: ANN401
) -> None:
    if not switched_on():
        return
    logger = app_container.logger()
    await sleep(STARTUP_DELAY_SECONDS)
    pipeline = await _resolve_indexing_pipeline(app_container)
    while pipeline is None:
        log_event(logger, "record_index.project.no_pipeline", retry_seconds=RESOLVE_RETRY_SECONDS)
        await sleep(RESOLVE_RETRY_SECONDS)
        pipeline = await _resolve_indexing_pipeline(app_container)
    writer = pipeline.vector_db_service.record_index_writer()
    if writer is None:
        log_event(logger, "record_index.project.no_writer")
        return
    config = app_container.config_service()

    async def connectors(org_id: str) -> list[str]:
        apps = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or []
        return [str(app.get("_key") or app.get("id")) for app in apps]

    task = await start_projector_loop(
        graph_provider, writer, ConfigProjectorState(config), GenerationalCatalogStore(config),
        store=type(writer).__name__, org_ids=lambda: all_org_ids(graph_provider), connector_ids=connectors,
        coverage=CoverageStore(config), pacer=LoopShare(FULL_PASS_LOOP_SHARE, max_pause_seconds=FULL_PASS_MAX_PAUSE_S),
    )
    if task is not None:
        await task
