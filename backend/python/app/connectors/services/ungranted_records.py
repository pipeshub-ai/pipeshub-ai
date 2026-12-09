"""Deleting the records of a per-user connector that nobody can read any more.

In per-user mode each record is reachable only through the grants of the users whose own sign-in read it. When the
last of them disconnects, the record is unreachable but still holds vectors and stored content. The disconnect
deletes the records only that user held; the ``ungrantedPerUserRecords`` janitor task catches any it missed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import DeleteSource

if TYPE_CHECKING:
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

DELETE_BATCH = 100


async def build_processor(logger: Logger, data_store_provider: Any, config_service: Any, org_id: str) -> Any:  # noqa: ANN401
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    processor = DataSourceEntitiesProcessor(logger, data_store_provider, config_service)
    await processor.initialize(org_id=org_id)
    return processor


async def delete_ungranted_records(
    graph_provider: IGraphDBProvider,
    processor: Any,  # noqa: ANN401
    connector_id: str,
    record_ids: list[str],
    *,
    dry_run: bool,
) -> list[str]:
    """Delete those of ``record_ids`` nobody holds a grant on (in dry-run, only find them). Returns them.
    A failed read raises before anything is deleted; a failed delete raises after the batches before it."""
    ungranted = await graph_provider.get_records_without_grants(connector_id, record_ids)
    if dry_run:
        return ungranted
    for i in range(0, len(ungranted), DELETE_BATCH):
        result = await processor.on_records_deleted_cascade(
            ungranted[i:i + DELETE_BATCH], connector_id, cascade_children=False, delete_source=DeleteSource.CONNECTOR,
        )
        if not (result or {}).get("success", False):
            raise RuntimeError(f"record delete failed: {(result or {}).get('reason')}")
    return ungranted
