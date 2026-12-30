"""Setting of the link-visibility flag on S3, MinIO and Cloudflare R2 bucket groups, at every start of the connector service.

A bucket group's webUrl is a storage-console link, hidden as the bucket's files hide theirs. A full sync writes
the flag (``_create_record_groups_for_buckets``), but an incremental sync does not rewrite groups, so groups
written before the flag existed are set here before syncs resume. It runs at every start, not once: a build
from before the flag (during a rolling upgrade, or after a rollback) can write a group without it at any time,
and the next start of this build sets it again. It reads only bucket groups and writes only those lacking the flag.

Writes are idempotent (they only set the flag), so two replicas running this at once save the same result.
"""

from typing import Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_jobs import for_each_org, of_org
from app.models.entities import RecordGroupType
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.error_class import log_failure

CONNECTOR_NAMES = (Connectors.S3.value, Connectors.MINIO.value, Connectors.CLOUDFLARE_R2.value)


async def run_bucket_group_link_migration(graph_provider: IGraphDBProvider, logger: Any) -> dict[str, Any]:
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
            for group in of_org(groups, bound_org_id):
                if group.get("hideWeburl") is True:
                    continue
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

    logger.info("bucket_group_link_migration.end", extra={"updated": updated, "failures": failures})
    return {"success": not failures, "updated": updated, "failures": failures}
