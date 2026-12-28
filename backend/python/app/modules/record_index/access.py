"""The access fields of a record's index document, from the graph (never from a viewer).

The same fields, computed the same way, as the record's vector points carry
(``membership.record_membership`` and ``permissions.ScopeProjector``), so one
``ScopeFilter`` admits a record in search and in the record index alike. Inherited
access is stored as the container's id: a re-share changes who reads the container
and rewrites no document.

Anything that cannot be computed exactly is written ``legacy``, which no filter
admits: the record is hidden from index reads, never shown to the wrong person.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.permissions.mode import graph_serves_scope_fields
from app.services.permissions.projector import Projection, ScopeProjector
from app.services.permissions.scope_fields import ScopeFields, Stamp
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.membership import RecordMembership, record_membership

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

#: Graph reads in flight at once while resolving one page.
ACCESS_READ_CONCURRENCY = 16


@dataclass
class AccessOutcome:
    payloads: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    #: Records the graph says have no point to hold (deleted, placeholder).
    skipped: set[str] = field(default_factory=set[str])
    #: Records written ``legacy`` (refused by the stamp rules, or a read failed): hidden from index reads.
    legacy: set[str] = field(default_factory=set[str])
    #: Of ``legacy``, those no rule refused: a read failed, or the record moved between two reads. Their refusal is not a
    #: decision, so it must not be stored as one: they stay where the sweep reads them again.
    undecided: set[str] = field(default_factory=set[str])


def _payload(connector_id: str, groups: Sequence[str], root: str | None, fields: ScopeFields) -> dict[str, Any]:
    return {CONNECTOR_IDS_FIELD: [connector_id] if connector_id else [], RECORD_GROUP_IDS_FIELD: list(groups),
            ROOT_RECORD_GROUP_IDS_FIELD: [root] if root else [], **fields.to_payload()}


def _moved(m: RecordMembership, p: Projection) -> bool:
    """Membership and stamp are two reads: a record (or a group above it) moved between them would carry the old groups
    or root under the new container's stamp, and the container arm admits through both."""
    if set(p.groups) != set(m.record_group_ids):
        return True
    return bool(m.root_record_group_id) and m.root_record_group_id not in p.roots


async def resolve_access(
    graph_provider: Any, org_id: str, records: Sequence[Mapping[str, Any]], *,  # noqa: ANN401
    projector: ScopeProjector | None = None, correlation_id: str = "",
) -> AccessOutcome:
    """Access payloads for ``records`` (graph record documents of one org)."""
    out = AccessOutcome()
    if not records:
        return out
    gate = asyncio.Semaphore(ACCESS_READ_CONCURRENCY)
    root_cache: dict[str, str | None] = {}

    async def edges_of(key: str) -> Any:  # noqa: ANN401
        async with gate:
            return await graph_provider.get_edges_from_node(
                f"{CollectionNames.RECORDS.value}/{key}", CollectionNames.BELONGS_TO.value, raise_on_error=True,
            )

    keys = [str(r.get("_key") or r.get("id")) for r in records]
    edge_lists = await asyncio.gather(*(edges_of(k) for k in keys), return_exceptions=True)
    memberships: dict[str, RecordMembership] = {}
    for key, rec, edges in zip(keys, records, edge_lists):
        if isinstance(edges, BaseException):
            out.undecided.add(key)
            memberships[key] = await record_membership(graph_provider, rec, (), root_cache)
            continue
        memberships[key] = await record_membership(graph_provider, rec, edges, root_cache)

    by_app: dict[str, list[str]] = defaultdict(list)
    for key, m in memberships.items():
        if m.connector_id:
            by_app[m.connector_id].append(key)
        else:
            out.legacy.add(key)
    if projector is None and graph_serves_scope_fields(graph_provider):
        projector = ScopeProjector(graph_provider.permission_stamp_graph())
    stamps: dict[str, ScopeFields] = {}
    moved = 0
    for app_id, ids in by_app.items():
        if projector is None:      # the store does not serve scope fields: no stamp is written
            out.undecided.update(ids)
            continue
        try:
            projections = await projector.project(org_id, app_id, ids)
        except Exception as exc:
            logger.warning("record index %s: scope fields not computed for %d records of %s (%s); written legacy",
                           correlation_id, len(ids), app_id, type(exc).__name__)
            out.undecided.update(ids)
            continue
        for rid in ids:
            p = projections.get(rid)
            if p is None:
                out.undecided.add(rid)
            elif p.skipped:
                out.skipped.add(rid)
            else:
                stamps[rid] = p.fields
                if p.refused or not p.fields.exact:
                    out.legacy.add(rid)
                elif p.fields.stamp is Stamp.CONTAINER and _moved(memberships[rid], p):
                    out.undecided.add(rid)
                    moved += 1
    if moved:
        logger.info("record index %s: %d records changed groups or root while their access was read; written legacy",
                    correlation_id, moved)

    for key, m in memberships.items():
        if key in out.skipped:
            continue
        if not m.root_resolved:
            out.undecided.add(key)
        fields = ScopeFields.legacy() if key in out.legacy or key in out.undecided else stamps.get(key, ScopeFields.legacy())
        if key in out.undecided:
            out.legacy.add(key)
        out.payloads[key] = _payload(m.connector_id or "", m.record_group_ids, m.root_record_group_id, fields)
    logger.debug("record index %s: access for %d records (%d legacy, %d skipped)",
                 correlation_id, len(out.payloads), len(out.legacy), len(out.skipped))
    return out
