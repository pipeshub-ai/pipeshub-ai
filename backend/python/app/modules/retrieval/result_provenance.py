"""Where a result comes from, for the person looking at it: source dates, the folder trail, Author and Last modified by.

The records here are already the reader's: search hits after the access check, or the records the chat access check
just found readable. People come from one batched graph read per response. This is display data, so a read that fails
leaves the people out (logged as ``provenance.read_failed``) and never fails the response.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.location import (
    resolve_ancestor_trails,
    shown_location,
)
from app.config.constants.arangodb import CollectionNames
from app.models.source_dates import epoch_ms
from app.modules.retrieval.person_identity import is_address
from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
    edge_types_for,
)
from app.modules.retrieval.selection_scope import connection_bound_scope
from app.services.graph_db.common.record_people_summary import (
    RECORDS_PEOPLE_SUMMARY_MAX_IDS,
)
from app.services.graph_db.interface.graph_db_provider import (
    CONNECTION_BOUND_FILTER_KEYS,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    import logging
    from collections.abc import Collection, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_USERS = "users"
PEOPLE_ROLES = ("author", "lastModifiedBy")


def people_view(summary: Mapping[str, Any] | None, viewer_node_ids: Collection[str]) -> dict[str, dict | None]:
    """A record's people as a reader sees them: ``{"author", "lastModifiedBy"}``, each ``{"id", "name",
    "isCurrentUser"}`` or None. ``isCurrentUser`` is true only for the reader's own graph user. A non-member's
    name that carries an e-mail address is no name, so that person is left out."""
    out: dict[str, dict | None] = {}
    for role in PEOPLE_ROLES:
        person = (summary or {}).get(role)
        by_address = person and person.get("collection") == CollectionNames.PEOPLE.value and is_address(person["name"])
        out[role] = None if not person or by_address else {
            "id": person["id"],
            "name": person["name"],
            "isCurrentUser": person.get("collection") == _USERS and person["id"] in viewer_node_ids,
        }
    return out


def source_dates(record: Mapping[str, Any] | None) -> dict[str, int | None]:
    """The record's own source dates; a missing one is None, never the sync time."""
    record = record or {}
    return {
        "sourceCreatedAtTimestamp": epoch_ms(record.get("sourceCreatedAtTimestamp")),
        "sourceLastModifiedTimestamp": epoch_ms(record.get("sourceLastModifiedTimestamp")),
    }


async def read_people(
    record_ids: Sequence[str], *, graph_provider: IGraphDBProvider, org_id: str, logger: logging.Logger,
) -> dict[str, dict] | None:
    """One batched people read for at most ``RECORDS_PEOPLE_SUMMARY_MAX_IDS`` records, or None when it failed (logged)."""
    ids = list(dict.fromkeys(r for r in record_ids if r))[:RECORDS_PEOPLE_SUMMARY_MAX_IDS]
    if not ids:
        return {}
    try:
        summary = await graph_provider.get_records_people_summary(
            ids, org_id,
            author_edges=edge_types_for(AUTHOR_FACET_ROLES),
            modifier_edges=edge_types_for(LAST_MODIFIED_FACET_ROLES),
        )
        if not isinstance(summary, dict):
            raise TypeError("people summary is not a mapping")
        return summary
    except Exception as exc:
        log_failure(logger, "provenance.read_failed", exc, include_error_text=False, record_count=len(ids))
        return None


async def attach_provenance(
    results: dict[str, Any], *, graph_provider: IGraphDBProvider, org_id: str, viewer_user_key: str | None,
    logger: logging.Logger, trails: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    failed: Collection[str] = (),
) -> None:
    """Set provenance on each hit's ``metadata`` in a search response (``searchResults`` and ``records``):
    ``sourceCreatedAtTimestamp``, ``sourceLastModifiedTimestamp``, ``location`` (the shown trail's names, from
    ``trails``; None for a record in ``failed``, whose trail could not be read) and, when the people read answers,
    ``author`` and ``lastModifiedBy``."""
    hits = [h for h in results.get("searchResults") or [] if isinstance(h, dict) and isinstance(h.get("metadata"), dict)]
    records = {r.get("_key"): r for r in results.get("records") or [] if isinstance(r, dict) and r.get("_key")}
    hit_ids = [h["metadata"].get("recordId") for h in hits if h["metadata"].get("recordId") in records]
    if not hit_ids:
        return
    people = await read_people(hit_ids, graph_provider=graph_provider, org_id=org_id, logger=logger)
    viewer = frozenset([viewer_user_key] if viewer_user_key else [])
    for hit in hits:
        meta = hit["metadata"]
        rid = meta.get("recordId")
        if rid not in records:
            continue
        meta.update(source_dates(records[rid]))
        meta["location"] = None if rid in failed else shown_location((trails or {}).get(rid))
        if people is not None:
            meta.update(people_view(people.get(rid), viewer))


async def read_provenance(
    record_ids: Sequence[str], *, graph_provider: IGraphDBProvider, org_id: str, viewer_user_key: str | None,
    logger: logging.Logger, connection_limit: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """``{record_id: {sourceCreatedAtTimestamp, sourceLastModifiedTimestamp, location, author?, lastModifiedBy?}}`` for
    records the caller has already found readable by ``viewer_user_key``. One record read, one trail read and one
    people read. Fails open: a failed record read answers ``{}``; a failed trail or people read leaves those out.

    ``connection_limit`` (``{"apps", "recordGroups", "records"}``) is the limit of the connected app the viewer reads
    through: the trail keeps only the part inside it, and is left out for a record whose app it does not cover whole,
    as ``hide_record_source_paths`` leaves a search hit's. A record the limit does not admit gets no provenance at all,
    and a limit that cannot be resolved gives none for any record: provenance never crosses the limit."""
    ids = list(dict.fromkeys(r for r in record_ids if r))[:RECORDS_PEOPLE_SUMMARY_MAX_IDS]
    if not ids or not org_id:
        return {}
    try:
        docs = await graph_provider.get_records_by_record_ids(ids, org_id)
    except Exception as exc:
        log_failure(logger, "provenance.read_failed", exc, include_error_text=False, record_count=len(ids))
        return {}
    records = {d["_key"]: d for d in docs or [] if isinstance(d, dict) and d.get("_key") in ids}
    if not records:
        return {}
    found = [r for r in ids if r in records]
    limit_scope = None
    if connection_limit is not None:
        if not viewer_user_key:
            return {}
        try:
            limit_scope = await connection_bound_scope(graph_provider, viewer_user_key, org_id, {
                key: list(connection_limit.get(target) or ()) for key, target in CONNECTION_BOUND_FILTER_KEYS.items()
            })
        except Exception as exc:
            log_failure(logger, "provenance.read_failed", exc, include_error_text=False, record_count=len(found))
            return {}
        found = [r for r in found if limit_scope is not None and limit_scope.admits(_limit_row(records[r]))]
        if not found:
            return {}
    trails: Mapping[str, Sequence[Mapping[str, Any]]] = {}
    failed: set[str] = set(found)
    if viewer_user_key:
        try:
            failed = set()
            trails = await resolve_ancestor_trails(
                found, graph_provider=graph_provider, org_id=org_id, user_key=viewer_user_key, record_docs=records,
                connection_limit=limit_scope, failed_out=failed,
            )
        except Exception as exc:
            trails, failed = {}, set(found)
            log_failure(logger, "provenance.read_failed", exc, include_error_text=False, record_count=len(found))
    whole_apps = None if connection_limit is None else frozenset(connection_limit.get("apps") or ())
    people = await read_people(found, graph_provider=graph_provider, org_id=org_id, logger=logger)
    viewer = frozenset([viewer_user_key] if viewer_user_key else [])
    out: dict[str, dict[str, Any]] = {}
    for rid in found:
        entry: dict[str, Any] = {**source_dates(records[rid])}
        hidden = rid in failed or (whole_apps is not None and records[rid].get("connectorId") not in whole_apps)
        entry["location"] = None if hidden else shown_location(trails.get(rid))
        if people is not None:
            entry.update(people_view(people.get(rid), viewer))
        out[rid] = entry
    return out


def _limit_row(record: Mapping[str, Any]) -> dict[str, Any]:
    """A record as ``SelectionScope.admits`` reads a row: its id, app and the record group it belongs to."""
    group = record.get("recordGroupId")
    return {"id": record.get("_key"), "connectorId": record.get("connectorId"), "groupIds": [group] if group else []}
