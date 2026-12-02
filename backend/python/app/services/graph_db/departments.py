"""The default departments every org classifies records into, written through ``IGraphDBProvider`` so every store gets them.

A department is global: ``orgId`` is null and its key is ``global_department_key(name)``. ArangoDB and Neo4j hold one such
node per name for the whole store (their ``ensure_schema`` seeds them too); PostgreSQL holds each org's copy in that org's
partition, so it is written under the org, when the org is created and at start-up. Every write here is idempotent.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, DepartmentNames
from app.services.graph_db.taxonomy import global_department_key
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_DEPARTMENTS = CollectionNames.DEPARTMENTS.value


async def _global_departments(graph_provider: IGraphDBProvider) -> list[dict]:
    # raise_on_error: a failed read must not look like "none", or every name would be written again under a second key
    return await graph_provider.get_nodes_by_filters(_DEPARTMENTS, {"orgId": None}, raise_on_error=True) or []


async def seed_departments(graph_provider: IGraphDBProvider) -> int:
    """Write the global department of each ``DepartmentNames`` name that has none; how many were written.
    A name that exists keeps its node, whatever its key (older stores keyed them at random)."""
    existing = {d.get("departmentName") for d in await _global_departments(graph_provider)}
    missing = [
        {"id": global_department_key(dept.value), "departmentName": dept.value, "orgId": None}
        for dept in DepartmentNames
        if dept.value not in existing
    ]
    if missing:
        await graph_provider.batch_upsert_nodes(missing, _DEPARTMENTS)
    return len(missing)


async def link_org_departments(graph_provider: IGraphDBProvider, org_id: str) -> int:
    """Link the org's node to every global department it has no link to (``orgDepartmentRelation``); how many links were written.
    A link that exists is left alone, its timestamp too; every store merges an edge by its two ends, so a racing writer adds none."""
    linked = {
        (e.get("_to") or "").rpartition("/")[2] or e.get("to_id")
        for e in await graph_provider.get_edges_from_node(
            f"{CollectionNames.ORGS.value}/{org_id}", CollectionNames.ORG_DEPARTMENT_RELATION.value, raise_on_error=True,
        ) or []
    }
    edges = [
        {
            "from_id": org_id,
            "from_collection": CollectionNames.ORGS.value,
            "to_id": dept_id,
            "to_collection": _DEPARTMENTS,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
        }
        for department in await _global_departments(graph_provider)
        if (dept_id := department.get("id") or department.get("_key")) and dept_id not in linked
    ]
    if edges:
        await graph_provider.batch_create_edges(edges, CollectionNames.ORG_DEPARTMENT_RELATION.value)
    return len(edges)


async def ensure_org_departments(graph_provider: IGraphDBProvider, org_id: str) -> int:
    """The org's departments and its links to them, for an org that exists; how many departments were written.
    Run under the org (``for_org``): on PostgreSQL that is the partition written."""
    created = await seed_departments(graph_provider)
    await link_org_departments(graph_provider, org_id)
    return created
