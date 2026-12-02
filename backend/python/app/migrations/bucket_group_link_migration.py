"""One-time setting of the link-visibility flag on S3, MinIO and Cloudflare R2 bucket groups.

A bucket group's webUrl is a storage-console link, hidden as the bucket's files hide theirs. A full sync writes
the flag (``_create_record_groups_for_buckets``), but an incremental sync does not rewrite groups, so groups
written before the flag existed are set here once, before syncs resume.

Writes are idempotent (they only set the flag), so two replicas running this at once save the same result.
"""

from typing import Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_jobs import for_each_org
from app.models.entities import RecordGroupType
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.error_class import log_failure

MIGRATION_FLAG_KEY = "/migrations/bucket_group_link_v1"
CONNECTOR_NAMES = (Connectors.S3.value, Connectors.MINIO.value, Connectors.CLOUDFLARE_R2.value)


async def run_bucket_group_link_migration(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    logger: Any,  # noqa: ANN401
) -> dict[str, Any]:
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False)
        if isinstance(flag, dict) and flag.get("done") is True:
            return {"success": True, "skipped": True, "updated": 0}
    except Exception:
        logger.debug("bucket_group_link_migration.flag_unreadable")  # assumed not done

    updated = failures = 0

    async def migrate_org(bound_org_id: str) -> None:
        nonlocal updated, failures
        for connector_name in CONNECTOR_NAMES:
            try:
                groups = await graph_provider.get_nodes_by_filters(
                    CollectionNames.RECORD_GROUPS.value,
                    {"groupType": RecordGroupType.BUCKET.value, "connectorName": connector_name},
                    raise_on_error=True,
                )
            except Exception as e:
                failures += 1
                log_failure(logger, "bucket_group_link_migration.failed", e, step="list", connector=connector_name, include_error_text=False)
                continue
            for group in groups:
                if group.get("orgId") != bound_org_id or group.get("hideWeburl") is True:
                    continue  # Arango and Neo4j list every org's groups; its own org's pass sets it
                key = group.get("_key") or group.get("id")
                try:
                    if not await graph_provider.update_node(key, CollectionNames.RECORD_GROUPS.value, {"hideWeburl": True}):
                        raise RuntimeError("the update matched no group")
                    updated += 1
                except Exception as e:
                    failures += 1
                    log_failure(logger, "bucket_group_link_migration.failed", e, step="update", group_id=key, include_error_text=False)

    try:
        failed_orgs = await for_each_org(
            graph_provider, "bucket_group_link_migration", migrate_org, logger, raise_on_error=True,
        )
        failures += len(failed_orgs)
    except Exception as e:
        failures += 1
        log_failure(logger, "bucket_group_link_migration.failed", e, step="orgs", include_error_text=False)

    # Left unset after a failure so the next start retries.
    if not failures and not await config_service.set_config(MIGRATION_FLAG_KEY, {"done": True, "updated": updated}):
        logger.warning("bucket_group_link_migration.flag_not_saved")
    logger.info("bucket_group_link_migration.end", extra={"updated": updated, "failures": failures})
    return {"success": not failures, "skipped": False, "updated": updated, "failures": failures}
