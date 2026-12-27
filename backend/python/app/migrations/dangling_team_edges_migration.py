from typing import Any

from app.config.configuration_service import ConfigurationService
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms


class DanglingTeamEdgesMigrationService:
    """Deletes the edges an older team delete left behind on ArangoDB (see
    ``IGraphDBProvider.remove_dangling_team_edges``): the team document went,
    its grants to records, apps and agents stayed.

    Removes only edges whose team no longer exists, which no query can use.
    Idempotent; a failure leaves the flag unset and the next startup runs it again.
    Backends that delete a vertex with its edges have nothing to remove.
    """

    MIGRATION_FLAG_KEY = "/migrations/dangling_team_edges_v1"

    def __init__(self, graph_provider: IGraphDBProvider, config_service: ConfigurationService, logger) -> None:
        self.graph_provider = graph_provider
        self.config_service = config_service
        self.logger = logger

    async def _is_migration_already_done(self) -> bool:
        try:
            flag = await self.config_service.get_config(self.MIGRATION_FLAG_KEY)
            return bool(flag and flag.get("done") is True)
        except Exception as e:
            self.logger.debug(f"Unable to read migration flag (assuming not done): {error_text(e)}")
            return False

    async def migrate(self) -> dict[str, Any]:
        if await self._is_migration_already_done():
            return {"success": True, "removed": 0, "skipped": True}
        try:
            result = await self.graph_provider.remove_dangling_team_edges()
        except NotImplementedError:
            return {"success": True, "removed": 0, "skipped": True, "unsupported": True}
        except Exception as e:
            self.logger.error(f"Dangling team edges migration failed: {error_text(e)}", exc_info=True)
            return {"success": False, "removed": 0, "error": str(e)}

        removed = (result or {}).get("removed", 0)
        try:
            await self.config_service.update_config(
                self.MIGRATION_FLAG_KEY,
                lambda _current: {"done": True, "removed": removed, "timestamp": get_epoch_timestamp_in_ms()},
            )
        except Exception as e:
            self.logger.warning(f"Failed to set the dangling team edges flag: {error_text(e)}; it will re-run (harmlessly)")
        return {"success": True, "removed": removed, "by_collection": (result or {}).get("by_collection", {})}


async def run_dangling_team_edges_migration(
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    logger,
) -> dict[str, Any]:
    return await DanglingTeamEdgesMigrationService(graph_provider, config_service, logger).migrate()
