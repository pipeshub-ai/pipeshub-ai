"""One-time clean-up of the saved filter rows that a strict read refuses, for GitHub, GitHub Teams, Box and SharePoint Online.

These connectors read every saved filter strictly: a row that cannot be read stops the run, where an older release's lenient read ignored it (or read it as a
filter that bounded nothing). For GitHub and GitHub Teams that ignored row is moved, verbatim, out of the active filters into ``legacyIgnoredFilters`` of the
same stored config, so the run reads exactly what it read before and nothing the admin entered is lost (``strict_filter_rows`` says why a repair would not do).
A null row holds nothing and is dropped. Box and SharePoint Online already stopped on such a row, so theirs are left and logged: removing one would widen what
they sync. A pin or an Include row is never touched. Only connector ids and keys are logged, never a value.

Idempotent (the result depends only on the saved config), so replicas running it at once save the same result.
"""

from typing import Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.registry.strict_filter_rows import (
    LEGACY_FIELD,
    LENIENT_BEFORE,
    STRICT_FILTER_CONNECTORS,
    settle_rows,
)
from app.core.org_jobs import for_each_org
from app.services.graph_db.common.utils import org_id_from_app_edge
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/strict_filter_rows_v1"
CONNECTOR_TYPES = tuple(sorted(STRICT_FILTER_CONNECTORS))


async def _migrate_connector(config_service: ConfigurationService, connector_id: str, connector_type: str, logger: Any) -> bool:
    """Settle one connector's saved filter rows; True when it changed them."""
    path = f"/services/connectors/{connector_id}/config"
    config = await config_service.get_config(path, use_cache=False, raise_on_error=True)
    filters = config.get("filters") if isinstance(config, dict) else None
    if not isinstance(filters, dict):
        return False
    changed = False
    for section in ("sync", "indexing"):
        part = filters.get(section)
        values = part.get("values") if isinstance(part, dict) else None
        if not isinstance(values, dict):
            continue
        dropped, moved, left = settle_rows(values, move=connector_type in LENIENT_BEFORE)
        if dropped or moved:
            changed = True
        if dropped:
            logger.info(f"Strict filter rows migration: connector {connector_id} dropped the null {section} rows {sorted(dropped)}")
        if moved:
            legacy = config.get(LEGACY_FIELD)
            if not isinstance(legacy, dict):
                legacy = config[LEGACY_FIELD] = {}
            if not isinstance(legacy.get(section), dict):
                legacy[section] = {}
            legacy[section].update(moved)
            logger.info(f"Strict filter rows migration: connector {connector_id} moved the ignored {section} rows {sorted(moved)} to {LEGACY_FIELD}")
        if left:
            logger.warning(
                f"Strict filter rows migration: connector {connector_id} keeps the unreadable {section} rows {sorted(left)}; "
                "its sync stops until they are saved again"
            )
    if changed and not await config_service.set_config(path, config):
        raise RuntimeError(f"could not save {path}")
    return changed


async def run_strict_filter_rows_migration(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    logger: Any,
) -> dict[str, Any]:
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False)
        if isinstance(flag, dict) and flag.get("done") is True:
            return {"success": True, "skipped": True, "migrated": 0}
    except Exception as e:
        logger.debug(f"Unable to read the strict filter rows migration flag (assuming not done): {e}")

    migrated = failures = 0

    async def migrate_org(bound_org_id: str) -> None:
        nonlocal migrated, failures
        for connector_type in CONNECTOR_TYPES:
            try:
                apps = await graph_provider.get_nodes_by_filters(
                    CollectionNames.APPS.value, {"type": connector_type}, raise_on_error=True
                )
            except Exception as e:
                logger.error(f"Strict filter rows migration: could not list the {connector_type} connectors: {type(e).__name__}")
                failures += 1
                continue
            for app in apps:
                connector_id = app.get("_key") or app.get("id")
                try:
                    org_id = app.get("orgId") or await org_id_from_app_edge(graph_provider, connector_id, raise_on_error=True)
                    if not org_id:
                        logger.warning(f"Strict filter rows migration: connector {connector_id} has no org; skipped")
                        continue
                    if org_id != bound_org_id:
                        continue  # Arango and Neo4j list every org's apps; its own org's pass migrates it
                    migrated += await _migrate_connector(config_service, connector_id, connector_type, logger)
                except Exception as e:
                    failures += 1
                    logger.error(f"Strict filter rows migration: connector {connector_id} failed: {type(e).__name__}")

    try:
        failed_orgs = await for_each_org(
            graph_provider, "strict_filter_rows_migration", migrate_org, logger, raise_on_error=True,
        )
        failures += len(failed_orgs)
    except Exception as e:
        failures += 1
        logger.error(f"Strict filter rows migration: could not list the organizations: {type(e).__name__}")

    # Left unset after a failure so the next start retries.
    if not failures and not await config_service.set_config(MIGRATION_FLAG_KEY, {"done": True, "migrated": migrated}):
        logger.warning("Strict filter rows migration finished but its completion flag was not saved")
    return {"success": not failures, "skipped": False, "migrated": migrated, "failures": failures}
