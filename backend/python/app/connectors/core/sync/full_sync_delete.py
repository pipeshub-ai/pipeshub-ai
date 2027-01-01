"""Hard delete of what a complete full sync no longer saw.

The unlink after a full sync (``sync_runner._unlink_what_full_sync_missed``) only removes edges: the records
stay, with their vectors and stored content. For a connector that opts in (``full_sync_deletes_unseen``) this
deletes them first, through the normal connector delete path, and the unlink then handles what was kept.

Nothing is deleted unless every guard holds: the sync read the whole source (checked by the caller), the
connector opted in, the plan was read in full, and the share of live records about to go stays under the
valve (``dataRetention.fullSyncDelete``), checked per kind of node. A filter save relaxes the record share for
the first full sync after it that reaches a decision, whatever that decision is.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.config.constants.arangodb import CollectionNames, DeleteSource
from app.connectors.core.constants import ConnectorStateKeys
from app.services.graph_db.conditions import NULL_OR_LE, Cond, holds
from app.services.janitor.switches import FULL_SYNC_DELETE, load_switches
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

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
    max_delete_fraction_after_scope_change: float = 0.9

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
    tripped_by: tuple[str, ...] = ()    # each kind over the valve, as ``kind:unseen/total``


def _node_valve(unseen: int, seen: int, settings: FullSyncDeleteSettings) -> tuple[float, bool]:
    """The share of one kind of node about to go, and whether it trips the valve. A listing that saw none of a
    kind it had before trips it at any size: that is a lost scope or a broken listing, not a real cleanup."""
    fraction = unseen / max(unseen + seen, 1)
    return fraction, unseen > 0 and (
        seen == 0 or (unseen >= settings.min_deletes_for_valve and fraction > settings.max_delete_fraction)
    )


def decide(
    plan: FullSyncRemovalPlan,
    kept: Collection[str],
    settings: FullSyncDeleteSettings,
    *,
    scope_changed: bool,
    seen_counts: Mapping[str, int],
) -> DeleteDecision:
    """What to delete from the plan: the unseen records minus ``kept``, and the unseen groups and roles, unless
    the valve trips for any of them. A tripped valve, or dry-run, deletes nothing of any kind.

    ``seen_counts`` is how many nodes of each collection the sync saw; record groups, groups and roles are
    valved against it. Records are valved against the live count, with the relaxed limit after a scope change."""
    # A record group delete takes its subtree, so the records a windowed sync did not read keep their group.
    group_keep = frozenset(kept) | frozenset(plan.outside_window.get(RECORDS, []))
    records = [r for r in plan.unlink.get(RECORDS, []) if r not in kept]
    record_groups = list(plan.unlink.get(RECORD_GROUPS, []))
    groups = list(plan.unlink.get(GROUPS, []))
    roles = list(plan.unlink.get(ROLES, []))
    fraction = len(records) / max(plan.live_records, 1)
    limit = settings.max_delete_fraction_after_scope_change if scope_changed else settings.max_delete_fraction
    if not (records or record_groups or groups or roles):
        return DeleteDecision(False, settings.dry_run, "nothing", group_keep, fraction, limit)
    tripped_by: list[str] = []
    if len(records) >= settings.min_deletes_for_valve and fraction > limit:
        tripped_by.append(f"records:{len(records)}/{plan.live_records}")
    for kind, collection, unseen in (
        ("record_groups", RECORD_GROUPS, record_groups), ("groups", GROUPS, groups), ("roles", ROLES, roles),
    ):
        seen = seen_counts.get(collection, 0)
        share, over = _node_valve(len(unseen), seen, settings)
        if over:
            tripped_by.append(f"{kind}:{len(unseen)}/{len(unseen) + seen}")
            fraction, limit = max(fraction, share), settings.max_delete_fraction
    if tripped_by:
        return DeleteDecision(
            False, settings.dry_run, "valve", group_keep, fraction, limit, records=records, tripped_by=tuple(tripped_by),
        )
    if settings.dry_run:
        return DeleteDecision(False, True, "dry_run", group_keep, fraction, limit, records, record_groups, groups, roles)
    return DeleteDecision(True, False, "deleted", group_keep, fraction, limit, records, record_groups, groups, roles)


def _connector_type(connector: BaseConnector) -> str:
    name = getattr(connector, "connector_name", None)
    return str(getattr(name, "value", name) or "unknown")


async def _scope_changed(graph_provider: IGraphDBProvider, connector_id: str) -> bool:
    app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
    changed = app.get(ConnectorStateKeys.SCOPE_CHANGED_AT)
    last = app.get(ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT) or 0
    return isinstance(changed, (int, float)) and changed > last


async def _retire_scope_change(
    graph_provider: IGraphDBProvider, connector_id: str, started_ms: int, logger: logging.Logger,
) -> None:
    """Use up the relaxed share. Stamped with the time the plan was read, so a filter save after it still counts."""
    try:
        await graph_provider.update_node(
            connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: started_ms},
        )
    except Exception as e:
        logger.warning("full_sync_delete connector=%s could not retire the scope change: %s", connector_id, e)


async def _unchanged_since(graph_provider: IGraphDBProvider, keys: list[str], started_ms: int) -> list[str]:
    """Those of ``keys`` still there and not written since the plan was read: a webhook or an incremental sync that
    upserts a record while the batches run keeps it (the batch after this read is the only window left)."""
    rows = await graph_provider.get_nodes_by_field_in(
        RECORDS, "id", keys, return_fields=["id", "updatedAtTimestamp"], raise_on_error=True,
    )
    unchanged = Cond("updatedAtTimestamp", NULL_OR_LE, started_ms)
    still = {str(r.get("id") or r.get("_key")) for r in rows if holds(unchanged, r)}
    return [k for k in keys if k in still]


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
        platform_events.emit(
            "connector.full_sync_delete.decided", connector=connector_type, outcome="not_opted_in", count=0
        )
        return True
    processor = getattr(connector, "data_entities_processor", None)
    config_service = getattr(connector, "config_service", None) or getattr(processor, "config_service", None)
    if processor is None or config_service is None:
        return True
    settings = FullSyncDeleteSettings.from_switches(await load_switches(config_service, FULL_SYNC_DELETE, logger))
    if not settings.enabled:
        platform_events.emit(
            "connector.full_sync_delete.decided", connector=connector_type, outcome="disabled", count=0
        )
        return True
    started_ms = get_epoch_timestamp_in_ms()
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
        platform_events.emit(
            "connector.full_sync_delete.decided", connector=connector_type, outcome="plan_failed", count=0
        )
        return True
    seen_counts = {collection: len(ids) for collection, ids in seen.by_collection.items()}
    decision = decide(plan, kept, settings, scope_changed=scope_changed, seen_counts=seen_counts)
    level = logging.WARNING if decision.reason == "valve" else logging.INFO
    # The group and role counts come from the plan: a tripped valve leaves the decision's own lists empty.
    logger.log(
        level,
        "full_sync_delete connector=%s would_delete records=%d record_groups=%d groups=%d roles=%d kept=%d "
        "live=%d fraction=%.2f limit=%.2f outcome=%s%s",
        connector_id, len(decision.records), len(plan.unlink.get(RECORD_GROUPS, [])),
        len(plan.unlink.get(GROUPS, [])), len(plan.unlink.get(ROLES, [])),
        len(kept), plan.live_records, decision.fraction, decision.limit, decision.reason,
        f" tripped_by={','.join(decision.tripped_by)}"
        "; raise dataRetention.fullSyncDelete.maxDeleteFraction or change the filter to allow it"
        if decision.reason == "valve" else "",
    )
    platform_events.emit(
        "connector.full_sync_delete.decided", connector=connector_type, outcome=decision.reason, count=len(decision.records)
    )
    if not decision.delete:
        # A tripped valve keeps the relaxation: nothing was decided about the new scope yet.
        if scope_changed and decision.reason in ("nothing", "dry_run"):
            await _retire_scope_change(graph_provider, connector_id, started_ms, logger)
        return True
    return await _delete(processor, connector_id, graph_provider, logger, seen, decision, started_ms)


async def _delete(
    processor: Any,  # noqa: ANN401
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    seen: FullSyncSeen,
    decision: DeleteDecision,
    started_ms: int,
) -> bool:
    try:
        records = decision.records
        for n, i in enumerate(range(0, len(records), RECORD_BATCH), start=1):
            batch = await _unchanged_since(graph_provider, records[i:i + RECORD_BATCH], started_ms)
            if len(batch) < len(records[i:i + RECORD_BATCH]):
                logger.info("full_sync_delete connector=%s keeps %d record(s) written since the plan",
                            connector_id, len(records[i:i + RECORD_BATCH]) - len(batch))
            if not batch:
                continue
            result = await processor.on_records_deleted_cascade(
                batch, connector_id,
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
            connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: started_ms},
        )
    except Exception as e:
        logger.error("full_sync_delete connector=%s failed: %s", connector_id, e, exc_info=True)
        return False
    return True
