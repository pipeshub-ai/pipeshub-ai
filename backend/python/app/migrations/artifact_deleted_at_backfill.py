"""Give discarded artifact records the ``deletedAtTimestamp`` the trash purge selects on.

The create-race loser and a failed fork copy were marked ``isDeleted`` with no
timestamp, so the purge never removed them, their type node or their blob. Each
gets ``deletedAtTimestamp`` = its ``updatedAtTimestamp`` (when it was discarded),
and the purge removes it once that is older than its minimum age. Only records
still without a timestamp match, so a rerun after a partial run is harmless.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordTypes
from app.core.org_jobs import for_each_org
from app.services.artifact_registry.registry import SYSTEM_DISCARD_REASONS
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/artifactDeletedAtBackfill"
PAGE = 1000


async def run_artifact_deleted_at_backfill(
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    logger,
) -> dict[str, Any]:
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY)
        if flag and flag.get("done") is True:
            return {"success": True, "stamped": 0, "skipped": True}
    except Exception as e:
        logger.debug(f"Unable to read the artifact deletedAt backfill flag (assuming not done): {error_text(e)}")

    stamped = 0

    async def backfill_org(org_id: str) -> None:
        nonlocal stamped
        while True:
            count = await graph_provider.backfill_trash_timestamps(
                org_id, record_type=RecordTypes.ARTIFACT.value, reasons=list(SYSTEM_DISCARD_REASONS), limit=PAGE,
            )
            stamped += count
            if count < PAGE:
                return

    try:
        failed = await for_each_org(
            graph_provider, "artifact_deleted_at_backfill", backfill_org, logger, raise_on_error=True,
        )
    except Exception as e:
        return {"success": False, "stamped": stamped, "error": f"could not list the organizations: {e}"}
    if failed:
        return {"success": False, "stamped": stamped, "error": f"{len(failed)} organization(s) failed"}

    try:
        await config_service.set_config(
            MIGRATION_FLAG_KEY, {"done": True, "stamped": stamped, "timestamp": get_epoch_timestamp_in_ms()},
        )
    except Exception as e:
        logger.warning(f"Failed to set the artifact deletedAt backfill flag: {error_text(e)}; it will re-run (harmlessly)")
    return {"success": True, "stamped": stamped}
