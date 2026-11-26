"""Hard delete of what a complete full sync no longer saw.

The unlink after a full sync (``sync_runner._unlink_what_full_sync_missed``) only removes edges: the records
stay, with their vectors and stored content. For a connector that opts in (``full_sync_deletes_unseen``) this
deletes them first, through the normal connector delete path, and the unlink then handles what was kept.

Nothing is deleted unless every guard holds: the sync read the whole source (checked by the caller), the
connector opted in, the plan was read in full, and the share of live records about to go stays under the
valve (``dataRetention.fullSyncDelete``). A filter save that narrowed the scope relaxes the valve once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, DeleteSource
from app.connectors.core.constants import ConnectorStateKeys
from app.services.janitor.switches import FULL_SYNC_DELETE, load_switches
from app.telemetry.modules.sync_cleanup_metrics import record_full_sync_delete
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.connectors.core.base.connector.connector_service import BaseConnector
    from app.connectors.core.sync.full_sync_coverage import (
        FullSyncCoverage,
        FullSyncSeen,
    )
    from app.services.graph_db.common.full_sync_unlink import FullSyncRemovalPlan
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORD_BATCH = 100      # as the Drive reconciler deletes
_PROGRESS_EVERY = 10    # batches

RECORDS = CollectionNames.RECORDS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
GROUPS = CollectionNames.GROUPS.value
ROLES = CollectionNames.ROLES.value


@dataclass(frozen=True)
class FullSyncDeleteSettings:
    enabled: bool = True
    dry_run: bool = True
    max_delete_fraction: float = 0.5
    min_deletes_for_valve: int = 10
    max_delete_fraction_after_scope_change: float = 1.0

    @classmethod
    def from_switches(cls, switches: dict[str, Any]) -> FullSyncDeleteSettings:
        return cls(
            enabled=bool(switches["enabled"]),
            dry_run=bool(switches["dryRun"]),
            max_delete_fraction=float(switches["maxDeleteFraction"]),
            min_deletes_for_valve=int(switches["minDeletesForValve"]),
            max_delete_fraction_after_scope_change=float(switches["maxDeleteFractionAfterScopeChange"]),
        )


@dataclass(frozen=True)
class DeleteDecision:
    delete: bool
    dry_run: bool
    reason: str             # deleted | dry_run | valve | nothing
    kept: frozenset[str] = frozenset()
    fraction: float = 0.0
    limit: float = 0.0
    records: list[str] = field(default_factory=list)
    record_groups: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)


def decide(
    plan: FullSyncRemovalPlan,
    kept: Collection[str],
    settings: FullSyncDeleteSettings,
    *,
    scope_changed: bool,
) -> DeleteDecision:
    """What to delete from the plan: the unseen records minus ``kept``, and the unseen groups and roles, unless
    the valve trips. A tripped valve, or dry-run, deletes nothing of any kind."""
    records = [r for r in plan.unlink.get(RECORDS, []) if r not in kept]
    record_groups = list(plan.unlink.get(RECORD_GROUPS, []))
    groups = list(plan.unlink.get(GROUPS, []))
    roles = list(plan.unlink.get(ROLES, []))
    fraction = len(records) / max(plan.live_records, 1)
    limit = settings.max_delete_fraction_after_scope_change if scope_changed else settings.max_delete_fraction
    if not (records or record_groups or groups or roles):
        return DeleteDecision(False, settings.dry_run, "nothing", frozenset(kept), fraction, limit)
    if len(records) >= settings.min_deletes_for_valve and fraction > limit:
        return DeleteDecision(False, settings.dry_run, "valve", frozenset(kept), fraction, limit, records=records)
    if settings.dry_run:
        return DeleteDecision(False, True, "dry_run", frozenset(kept), fraction, limit, records, record_groups, groups, roles)
    return DeleteDecision(True, False, "deleted", frozenset(kept), fraction, limit, records, record_groups, groups, roles)


def _connector_type(connector: BaseConnector) -> str:
    name = getattr(connector, "connector_name", None)
    return str(getattr(name, "value", name) or "unknown")


async def _scope_changed(graph_provider: IGraphDBProvider, connector_id: str) -> bool:
    app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
    changed = app.get(ConnectorStateKeys.SCOPE_CHANGED_AT)
    last = app.get(ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT) or 0
    return isinstance(changed, (int, float)) and changed > last


async def _external_ids(
    graph_provider: IGraphDBProvider, collection: str, ids: list[str], field_name: str,
) -> dict[str, str]:
    if not ids:
        return {}
    rows = await graph_provider.get_nodes_by_field_in(
        collection, "id", ids, return_fields=["id", field_name], raise_on_error=True,
    )
    return {str(r.get("id") or r.get("_key")): r[field_name] for r in rows if r.get(field_name)}


async def delete_what_full_sync_missed(
    connector: BaseConnector,
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    seen: FullSyncSeen,
    coverage: FullSyncCoverage,
) -> bool:
    """Delete what a complete full sync did not see, where every guard allows it. False only when a delete
    failed part of the way, so another full sync is owed; everything else (not opted in, a failed plan read,
    the valve, dry-run) returns True and leaves the nodes to the unlink."""
    connector_type = _connector_type(connector)
    if getattr(connector, "full_sync_deletes_unseen", False) is not True:
        record_full_sync_delete(connector_type, "not_opted_in", 0)
        return True
    processor = getattr(connector, "data_entities_processor", None)
    config_service = getattr(connector, "config_service", None) or getattr(processor, "config_service", None)
    if processor is None or config_service is None:
        return True
    settings = FullSyncDeleteSettings.from_switches(await load_switches(config_service, FULL_SYNC_DELETE, logger))
    if not settings.enabled:
        record_full_sync_delete(connector_type, "disabled", 0)
        return True
    try:
        plan = await graph_provider.plan_nodes_missed_by_full_sync(
            connector_id, seen.by_collection,
            window_start_ms=coverage.window_start_ms, windowed_group_types=coverage.windowed_group_types,
        )
        unseen_records = plan.unlink.get(RECORDS, [])
        kept = await graph_provider.get_unseen_records_to_keep(connector_id, unseen_records, set(unseen_records))
        scope_changed = await _scope_changed(graph_provider, connector_id)
    except Exception as e:
        logger.warning("full_sync_delete connector=%s outcome=plan_failed: %s", connector_id, e)
        record_full_sync_delete(connector_type, "plan_failed", 0)
        return True
    decision = decide(plan, kept, settings, scope_changed=scope_changed)
    level = logging.WARNING if decision.reason == "valve" else logging.INFO
    logger.log(
        level,
        "full_sync_delete connector=%s would_delete records=%d record_groups=%d groups=%d roles=%d kept=%d "
        "live=%d fraction=%.2f limit=%.2f outcome=%s%s",
        connector_id, len(decision.records), len(decision.record_groups), len(decision.groups), len(decision.roles),
        len(kept), plan.live_records, decision.fraction, decision.limit, decision.reason,
        "; raise dataRetention.fullSyncDelete.maxDeleteFraction or change the filter to allow it"
        if decision.reason == "valve" else "",
    )
    record_full_sync_delete(connector_type, decision.reason, len(decision.records))
    if not decision.delete:
        return True
    return await _delete(processor, connector_id, graph_provider, logger, seen, decision)


async def _delete(
    processor: Any,  # noqa: ANN401
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    seen: FullSyncSeen,
    decision: DeleteDecision,
) -> bool:
    try:
        records = decision.records
        for n, i in enumerate(range(0, len(records), RECORD_BATCH), start=1):
            result = await processor.on_records_deleted_cascade(
                records[i:i + RECORD_BATCH], connector_id,
                cascade_children=False, include_trashed_roots=False, delete_source=DeleteSource.CONNECTOR,
            )
            if not (result or {}).get("success", False):
                logger.warning(
                    "full_sync_delete connector=%s stopped after %d of %d records: %s",
                    connector_id, i, len(records), (result or {}).get("reason"),
                )
                return False
            if n % _PROGRESS_EVERY == 0:
                logger.info("full_sync_delete connector=%s deleted %d of %d records", connector_id, i + RECORD_BATCH, len(records))
        # Groups after their records: a group delete takes every record still in it.
        record_groups = await _external_ids(graph_provider, RECORD_GROUPS, decision.record_groups, "externalGroupId")
        if not await processor.delete_unseen_record_groups(connector_id, record_groups, seen, decision.kept):
            return False
        for external_id in (await _external_ids(graph_provider, GROUPS, decision.groups, "externalGroupId")).values():
            await processor.on_user_group_deleted(external_id, connector_id)
        for external_id in (await _external_ids(graph_provider, ROLES, decision.roles, "externalRoleId")).values():
            await processor.on_app_role_deleted(external_id, connector_id)
        # Last: a crash before it repeats the step on the next full sync, which finds only what is left.
        await graph_provider.update_node(
            connector_id, CollectionNames.APPS.value,
            {ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: get_epoch_timestamp_in_ms()},
        )
    except Exception as e:
        logger.error("full_sync_delete connector=%s failed: %s", connector_id, e, exc_info=True)
        return False
    return True
