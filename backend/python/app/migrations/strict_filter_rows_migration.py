"""One-time clean-up of the saved filter rows that a strict read refuses, for GitHub, GitHub Teams, Box, SharePoint Online and Notion.

These connectors read every saved filter strictly: a row that cannot be read stops the run, where the last release's (v1.3.0) lenient read ignored it, or kept it
as a filter in the form that read gave it. For all of them, an ignored row is moved, verbatim, out of the active filters into ``legacyIgnoredFilters`` of the same
stored config, so the run reads exactly what it read before and nothing the admin entered is lost; a date that read kept stays active as it kept it
(``strict_filter_rows`` says why a repair would not do). A null row holds nothing and is dropped. On the GitHub connectors (the only ones with them) a pin or an Include row is never touched: its run stops until the
row is changed, and the error names it. A row whose lenient read raised (a date bound ``int()`` cannot take) crashed the v1.3.0 sync, so it is left too: moving it would make the connector run without it. Only connector ids and keys are logged, never a value. One row that cannot be judged is left; it never stops the others.

Each connector's config is read and written under the lock the token refresher takes, so a rotated token is not written back. Idempotent (the result depends only
on the saved config), so replicas running it at once save the same result. Once per connector type: the flag names the types it was done for, so a connector
that starts to read strictly later gets its pass on a deployment that already ran the others'.
"""

from typing import Any

from app.config.configuration_service import NO_CHANGE, ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.token_service.token_refresh_service import (
    connector_refresh_lock_key,
)
from app.connectors.core.registry.strict_filter_rows import (
    CODE_ENTRY_CONNECTORS,
    CODE_ENTRY_ROWS,
    LEGACY_FIELD,
    STRICT_FILTER_CONNECTORS,
    settle_rows,
)
from app.core.org_jobs import for_each_org
from app.services.graph_db.common.utils import org_id_from_app_edge
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.cluster_refresh_lock import cluster_refresh_lock

MIGRATION_FLAG_KEY = "/migrations/strict_filter_rows_v1"
CONNECTOR_TYPES = tuple(sorted(STRICT_FILTER_CONNECTORS))
#: What a flag that names no types was done for: it was written before Notion read strictly.
_TYPES_BEFORE_THE_FLAG_NAMED_THEM = ("Box", "GitHub Teams", "Github", "SharePoint Online")


async def _migrate_connector(config_service: ConfigurationService, connector_id: str, connector_type: str, logger: Any) -> bool:
    """Settle one connector's saved filter rows; True when it changed them.

    Under the lock the token refresher takes for the same config: both read the whole config and write it back, and a refresh that rotated the
    token between this read and this write would be undone."""
    path = f"/services/connectors/{connector_id}/config"
    outcome: dict[str, Any] = {}

    async def settle(config: Any) -> Any:
        """The config with its refused rows settled, or NO_CHANGE. It runs again on a lost race, so it starts from nothing each time."""
        outcome.clear()
        filters = config.get("filters") if isinstance(config, dict) else None
        if not isinstance(filters, dict):
            return NO_CHANGE
        changed = False
        for section in ("sync", "indexing"):
            part = filters.get(section)
            values = part.get("values") if isinstance(part, dict) else None
            if not isinstance(values, dict):
                continue
            dropped, moved, left = settle_rows(values, move=True, code_entry_rows=CODE_ENTRY_ROWS if connector_type in CODE_ENTRY_CONNECTORS else ())
            changed = changed or bool(dropped or moved)
            outcome[section] = (dropped, moved, left)
            if moved:
                legacy = config.get(LEGACY_FIELD)
                if not isinstance(legacy, dict):
                    legacy = config[LEGACY_FIELD] = {}
                if not isinstance(legacy.get(section), dict):
                    legacy[section] = {}
                legacy[section].update(moved)
        if not changed:
            return NO_CHANGE
        # Just before the write: the lock expires after its TTL, and past it this write could put back a token the refresher stored since
        # (RefreshLockLostError: this connector fails, the flag stays unset). A lost race makes ``update_config`` run this again, and so check again.
        await lock.ensure_held()
        return config

    # The whole config (the token among it) is read and written back, so it goes through ``update_config`` (a compare-and-set that reads the stored bytes and
    # writes only if they are unchanged) under the lock the token refresher takes: a refresh that rotated the token meanwhile is not undone.
    async with cluster_refresh_lock(config_service, connector_refresh_lock_key(connector_id)) as lock:
        await config_service.update_config(path, settle)
    changed = False
    for section, (dropped, moved, left) in outcome.items():
        changed = changed or bool(dropped or moved)
        if dropped:
            logger.info(f"Strict filter rows migration: connector {connector_id} dropped the null {section} rows {sorted(dropped)}")
        if moved:
            logger.info(f"Strict filter rows migration: connector {connector_id} moved the ignored {section} rows {sorted(moved)} to {LEGACY_FIELD}")
        if left:
            logger.warning(
                f"Strict filter rows migration: connector {connector_id} keeps the unreadable {section} rows {sorted(left)}; "
                "its sync stops until they are changed"
            )
    return changed


async def run_strict_filter_rows_migration(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    logger: Any,
) -> dict[str, Any]:
    done: set[str] = set()
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False)
        if isinstance(flag, dict) and flag.get("done") is True:
            done.update(flag.get("types") or _TYPES_BEFORE_THE_FLAG_NAMED_THEM)
        if done.issuperset(CONNECTOR_TYPES):
            return {"success": True, "skipped": True, "migrated": 0}
    except Exception as e:
        logger.debug(f"Unable to read the strict filter rows migration flag (assuming not done): {e}")

    migrated = failures = 0

    async def migrate_org(bound_org_id: str) -> None:
        nonlocal migrated, failures
        for connector_type in (t for t in CONNECTOR_TYPES if t not in done):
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
    if not failures and not await config_service.set_config(
        MIGRATION_FLAG_KEY, {"done": True, "types": sorted(done.union(CONNECTOR_TYPES)), "migrated": migrated}
    ):
        logger.warning("Strict filter rows migration finished but its completion flag was not saved")
    return {"success": not failures, "skipped": False, "migrated": migrated, "failures": failures}
