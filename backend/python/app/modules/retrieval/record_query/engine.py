"""Running a record query: candidates from the provider, every one decided by
the access check every entity tool uses, then evaluated and aggregated over
the admitted rows only. See ``docs/record-query.md``.

A total is exact unless a limit stopped the count, and then it says so
(``approximate``), but only once a record was admitted: before that, saying so
would tell of records the user cannot read. The scan cap counts admitted
records, never candidates, so a user who can read few records among many
unreadable ones still gets an exact total: while the scan is capped and
fewer than ``scan_cap`` records are admitted it is read again with a larger
candidate cap. A deadline, or the candidate ceiling, stops it as ``incomplete``
(the count is a lower bound; it does not say more records match). A provider
or access failure raises ``EntityAccessError``, never an empty answer.

A condition an extension added (``extensions``) is resolved before the scan.
Its walk is decided strictly: the walk stops at every record the user cannot
open, so nothing below one counts and nothing about it is said.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.modules.attributes.definition import ANY_SOURCE
from app.modules.retrieval.entity_filters import (
    TOO_BROAD_MESSAGE,
    EntityFilterHit,
    EntityFilterMatch,
    EntityFilterResolver,
    EntityFilterUnavailableError,
)
from app.modules.retrieval.entity_permissions import (
    RECORD_GROUP_ENTITY_TYPE,
    AdmittedIds,
    EntityAccessError,
    admit,
    admitted_node_ids,
)
from app.modules.retrieval.person_identity import MAX_PERSON_NODES, people_of
from app.modules.retrieval.record_fields import FIELDS
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.evaluate import (
    NOT_CLASSIFIED,
    ROLE_OF_EDGE,
    STATE_CATEGORY,
    aggregate_value,
    evaluate,
    field_value,
    groups,
    is_work_item,
    raw_status,
    state_category,
    stored_value,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.extensions import (
    Resolution,
    ResolveContext,
    WalkSummary,
    registry,
)
from app.modules.retrieval.record_query.model import (
    MAX_DESCRIBED_VALUES,
    AllOf,
    AnyOf,
    Condition,
    EntityCondition,
    ExtensionCondition,
    FieldCondition,
    Group,
    LinkCondition,
    MentionCondition,
    Not,
    PersonCondition,
    RecordQuery,
    RecordQueryResult,
    is_attribute_key,
    walk_conditions,
)
from app.modules.retrieval.record_query.paging import page
from app.modules.retrieval.record_query.pushdown import Pushdown, pushdown
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.modules.retrieval.selection_scope import candidate_filters
from app.services.graph_db.common.record_query_rows import (
    classification_pending,
    has_searchable_text,
    never_has_text,
)
from app.utils import clock
from app.utils.logging_fields import log_event
from app.utils.time_conversion import utc_day

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.evaluate import Row
    from app.services.graph_db.common.record_query_rows import (
        RecordCandidates,
        WalkEdge,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# Admitted records one query counts before its total is reported as approximate.
SCAN_CAP = 20_000
# A capped scan is read again with the candidate cap times this, up to the ceiling times ``scan_cap``.
RESCAN_GROWTH = 4
CANDIDATE_CEILING_FACTOR = 16
WINDOW = 500
DEADLINE_SECONDS = 20.0
_SERVER_GRACE_SECONDS = 2.0
# A person id that names the user asking.
SELF_ID = "me"
# Names no node: a node key never holds a space. A person condition whose name matched no one carries it, so it
# matches nothing while the conditions around it are still evaluated.
NO_PERSON_ID = "no person"
# Records one query hands to classification on first use, as one search does.
MAX_TO_CLASSIFY = 50
_FIRST_USE_FIELDS = ("_key", "virtualRecordId", "contentRev", "connectorId", "connectorName", "mimeType",
                     "indexingStatus", "extractionStatus")


def _connector_ids(context: EntityAccessContext, query: RecordQuery) -> list[str]:
    """As ``connector_scope``, per condition: a record group the user cannot reach
    lists only app-level connectors' records, where app access alone grants them.
    The groups of one container condition are alternatives (their connectors add
    up); every condition must hold (theirs intersect)."""
    pushed = pushdown(query)
    clauses = [[e["id"]] for e in pushed.get("entities", []) if e["type"] == RECORD_GROUP_ENTITY_TYPE]
    clauses += [list(named) for named in pushed.get("containers", [])]
    connectors = set(context.app_ids)
    for clause in clauses:
        connectors &= {c for g in clause for c in context.connector_scope(RECORD_GROUP_ENTITY_TYPE, g)}
    return sorted(connectors)


def _attribute_connectors(query: RecordQuery, binding: attr.AttributeBinding | None) -> set[str] | None:
    """The connectors a top-level attribute condition that must hold leaves: only records of the key's connector can
    hold its value. None when no such condition narrows (none, ``missing``, or a key every source carries)."""
    if binding is None:
        return None
    out: set[str] | None = None
    for cond in query.where:
        if not isinstance(cond, FieldCondition) or not cond.attribute:
            continue
        d = binding.definitions.get(cond.field)
        if d is None or d.connector_id == ANY_SOURCE:
            continue
        out = {d.connector_id} if out is None else out & {d.connector_id}
    return out


async def run_record_query(
    graph_provider: IGraphDBProvider,
    context: EntityAccessContext,
    query: RecordQuery,
    *,
    scan_cap: int = SCAN_CAP,
    window: int = WINDOW,
    deadline_seconds: float = DEADLINE_SECONDS,
    correlation_id: str | None = None,
    apps: Iterable[str] | None = None,
    user_id: str = "",
    people_and_companies: bool = False,
    attributes: attr.AttributeBinding | None = None,
    anchor: TimeAnchor | None = None,
    candidate_ceiling: int | None = None,
    until_deadline: bool = False,
    holders_only: bool = False,
) -> RecordQueryResult:
    """``attributes`` binds the attribute keys the query names (``attributes.bind``); every row is read without its claim
    maps, with the resolved value of each bound key. ``anchor`` is the ``now`` relative date bounds are read at (the
    product clock when None). ``candidate_ceiling`` bounds the candidates read in all (``scan_cap`` times
    ``CANDIDATE_CEILING_FACTOR`` when None). ``until_deadline`` lifts that bound: the scan reads candidates until
    ``scan_cap`` records are admitted, the candidates run out or the deadline, so where it stops never depends on how
    many records the asker cannot read precede a readable one (the holder probe; ``checked_all`` says it ran out).
    ``holders_only`` (the holder probe) reads only records whose stored claims name an attribute key the conditions use
    (``pushdown``): the caller reads values and ``named`` alone, so ``unknown`` counts only among those records.

    ``apps``, when given, narrows the connectors read to those of them in scope.
    ``user_id`` (the asking user's ``userId``) counts a mention too broad across
    the org within the records that user can read. ``people_and_companies`` is the
    request's policy: without it a row carries no person or organisation."""
    qid = correlation_id or uuid.uuid4().hex[:12]
    query.anchor_time(anchor or TimeAnchor.current())
    connector_ids = _connector_ids(context, query)
    if apps is not None:
        wanted = set(apps)
        connector_ids = [c for c in connector_ids if c in wanted]
    if (holding := _attribute_connectors(query, attributes)) is not None:
        connector_ids = [c for c in connector_ids if c in holding]
    if attributes is not None and attributes.definitions:
        path, reason = attr.route(attributes)
        log_event(logger, "record_query.attributes.route", level=logging.DEBUG, query_id=qid, route=path.value,
                  reason=reason.value, keys=len(attributes.definitions))
    if not connector_ids:
        logger.debug("record query %s: no connector in scope", qid)
        return RecordQueryResult(total=0, resolved_query=query, checked_all=True)
    query = await resolve_people(graph_provider, context, query, query_id=qid)
    query = await resolve_links(graph_provider, context, query)
    query = await resolve_mentions(
        graph_provider, context, query, connector_ids, scan_cap=scan_cap, query_id=qid, user_id=user_id,
    )
    if _names_no_readable_link(query):
        # As a link to a record that does not exist: one the user cannot read matches nothing.
        return RecordQueryResult(total=0, resolved_query=query, connector_ids=connector_ids, checked_all=True)
    started = clock.monotonic()
    deadline = started + deadline_seconds
    query = await resolve_extensions(graph_provider, context, query, query_id=qid, timeout_seconds=deadline_seconds)
    pushed = pushdown(query, attributes, holders_only=holders_only)
    logger.debug("record query %s: scan start org=%s connectors=%d keys=%s", qid, context.org_id,
                 len(connector_ids), sorted(pushed))
    decided: dict[str, Row | None] = {}
    admitted_count, candidate_cap, scans = 0, scan_cap, 0
    ceiling = candidate_ceiling if candidate_ceiling is not None else scan_cap * CANDIDATE_CEILING_FACTOR
    stopped_early = False
    walk: HierarchyWalk | None = None
    while True:
        try:
            found = await graph_provider.get_record_query_candidates(
                context.org_id, connector_ids=connector_ids, pushdown=pushed, scan_cap=candidate_cap,
                # A rescan gets what is left of the deadline, so the whole query ends within one deadline.
                timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
                within=candidate_filters(context.row_scopes),
            )
        except Exception as exc:
            logger.debug("record query %s: scan failed", qid)
            raise EntityAccessError("Record query failed") from exc
        scans += 1
        logger.debug("record query %s: scan done candidates=%d capped=%s ms=%d", qid, len(found.keys), found.capped,
                     (clock.monotonic() - started) * 1000)
        walk = await _walk(graph_provider, context, query, found, connector_ids, window=window, deadline=deadline,
                           query_id=qid)
        # A candidate an earlier, narrower walk did not reach may be reached by this one through a readable path.
        todo = [
            k for k in found.keys
            if k.id not in decided or (decided[k.id] is None and walk is not None and k.id in walk.members)
        ]
        for start in range(0, len(todo), window):
            if start and clock.monotonic() >= deadline:
                stopped_early = True
                break
            keys = todo[start:start + window]
            # A walked candidate was decided with the walk; one it does not reach is out.
            proof = (_walked(walk).restrict(k.id for k in keys if k.id in walk.members) if walk is not None else
                     await admit(graph_provider, context, (k.id for k in keys)))
            try:
                rows = await graph_provider.get_record_query_rows(
                    context.org_id, admitted=proof, pushdown=pushed,
                    timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
                ) if proof.ids else []
            except Exception as exc:
                logger.debug("record query %s: rows failed at window %d", qid, start // window)
                raise EntityAccessError("Record query failed") from exc
            by_id = {str(r.get("_key")): r for r in rows}
            for k in keys:
                row = by_id.get(k.id)
                if row is not None:
                    # Claim maps never travel past this point: only bound keys' resolved values do.
                    row = attr.resolve_row(row, attributes)
                decided[k.id] = without_people(row) if row is not None and not people_and_companies else row
                admitted_count += row is not None
            if admitted_count >= scan_cap:
                break
        if stopped_early or admitted_count >= scan_cap or not found.capped:
            break
        if candidate_cap >= ceiling and not until_deadline:
            stopped_early = True
            break
        if clock.monotonic() >= deadline:
            stopped_early = True
            break
        candidate_cap = candidate_cap * RESCAN_GROWTH if until_deadline else min(candidate_cap * RESCAN_GROWTH, ceiling)
    # Rows keep the scan's order and the time it ordered them by.
    admitted_rows: list[Row] = []
    over = False
    for k in found.keys:
        row = decided.get(k.id)
        if row is None:
            continue
        if len(admitted_rows) >= scan_cap:
            over = True
            break
        admitted_rows.append({**row, "sortTs": k.sort_ts})
    undecided = any(k.id not in decided for k in found.keys)
    stopped = None
    # The admissions of every scan: one admitted by an earlier scan that has since left the candidates still
    # stopped this scan at the cap, before every candidate was decided.
    if admitted_count >= scan_cap and (over or found.capped or undecided):
        stopped = "limit"
    elif stopped_early or found.capped or (walk is not None and walk.approximate):
        stopped = "incomplete"
    # A count stopped among records none of which the user can read reads as one
    # that found nothing: "approximate" would say such records exist.
    seen_any = bool(admitted_rows) or (walk is not None and bool(walk.members))
    result = _result(query, admitted_rows, approximate=stopped is not None and seen_any, app_names=context.app_names,
                     binding=attributes)
    result.stopped = stopped if result.approximate else None
    # A row admitted past the cap and dropped was read but not returned: a holder may be among them.
    result.checked_all = not (over or stopped_early or found.capped or undecided
                              or (walk is not None and walk.approximate))
    result.connector_ids, result.resolved_query = connector_ids, query
    _count_where(query, admitted_rows, result.matched_ids)
    result.notes = _notes(query, walk, approximate=result.approximate)
    logger.info(
        "record query %s org=%s scans=%d scanned=%d admitted=%d total=%d approximate=%s stopped=%s "
        "not_classified=%d ms=%d",
        qid, context.org_id, scans, len(found.keys), len(admitted_rows), result.total, result.approximate,
        result.stopped, result.unknown.get(NOT_CLASSIFIED, 0), (clock.monotonic() - started) * 1000,
    )
    return result


def without_people(row: Row) -> Row:
    """A row of a request whose policy has no people and companies: none of them, so no later step can show one."""
    return {k: v for k, v in row.items() if k not in ("people", "organizations")}


def _names_no_readable_link(query: RecordQuery) -> bool:
    return any(isinstance(c, LinkCondition) and not c.linked_to.ids for c in query.where)


def _added(query: RecordQuery) -> list[ExtensionCondition]:
    return [c for c in query.where if isinstance(c, ExtensionCondition)]


async def resolve_extensions(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, *, query_id: str = "",
    timeout_seconds: float = DEADLINE_SECONDS,
) -> RecordQuery:
    """``query`` with every added condition resolved by its extension. An
    extension reads rows only through the access check, so a record the user
    cannot open reads exactly as an id that names nothing."""
    if not _added(query):
        return query
    resolved = query.model_copy(deep=True)

    async def read_rows(ids: list[str]) -> list[Row]:
        proof = await admit(graph_provider, context, ids)
        try:
            return await graph_provider.get_record_query_rows(
                context.org_id, admitted=proof, pushdown=Pushdown(),
                timeout_seconds=timeout_seconds + _SERVER_GRACE_SECONDS,
            ) if proof.ids else []
        except Exception as exc:
            logger.debug("record query id=%s extension: row read failed", query_id)
            raise EntityAccessError("Record query failed") from exc

    async def from_readable_roots(resolution: Resolution) -> Resolution:
        # The walk is pruned at every record the user cannot open, its roots too: an extension that names a root
        # without reading it must not count what lies below a record the user cannot see. A walk with no readable
        # root matches nothing, as an id that names nothing does.
        if resolution.walk is None:
            return resolution
        roots = resolution.walk.root_ids
        admitted = await admitted_node_ids(graph_provider, context, list(roots)) if roots else frozenset()
        kept = tuple(r for r in roots if r in admitted)
        if not kept:
            return Resolution(note=resolution.note)
        return resolution if kept == roots else replace(resolution, walk=replace(resolution.walk, root_ids=kept))

    ctx = ResolveContext(context=context, read_rows=read_rows, query_id=query_id)
    conditions = registry().conditions
    for cond in _added(resolved):
        resolution = await from_readable_roots(await conditions[cond.name].resolve(cond.value, ctx))
        cond.resolve(resolution)
        logger.debug("record query id=%s extension %s: conditions=%d walk=%s nothing=%s", query_id, cond.name,
                     len(resolution.conditions), resolution.walk is not None, resolution.matches_nothing)
    if sum(c.resolution.walk is not None for c in _added(resolved)) > 1:
        raise QueryNotRunnable("only one condition per query may walk the hierarchy; ask for one at a time")
    return resolved


@dataclass(frozen=True)
class HierarchyWalk:
    """The part of a walk the user may count: ``members`` (records the user
    can open, reached from a root through records they can open, within the
    depth), each one's level, whether readable records lie below the depth,
    and whether a bound stopped the walk or its access check."""

    members: frozenset[str]
    levels: dict[str, int]
    deeper: bool
    approximate: bool
    # The access check's proof for the records the walk admitted; ``members`` is within it.
    admitted: AdmittedIds | None = None


def _walked(walk: HierarchyWalk) -> AdmittedIds:
    if walk.admitted is None:
        raise EntityAccessError("Record query walk was not checked")
    return walk.admitted


def prune_walk(roots: Iterable[str], edges: Iterable[WalkEdge], admitted: frozenset[str], depth: int) -> HierarchyWalk:
    """Breadth first from ``roots`` over ``edges``, entering admitted records
    only: a record the user cannot open ends the walk there, so its subtree
    counts only where another readable path reaches it."""
    children: dict[str, list[str]] = {}
    for edge in edges:
        children.setdefault(edge.parent_id, []).append(edge.id)
    seen = set(roots)
    frontier, level, levels = list(seen), 0, {}
    while frontier and level <= depth:
        level += 1
        reached = []
        for parent in frontier:
            for child in children.get(parent, ()):
                if child not in seen and child in admitted:
                    seen.add(child)
                    levels[child] = level
                    reached.append(child)
        frontier = reached
    members = {n: lv for n, lv in levels.items() if lv <= depth}
    return HierarchyWalk(frozenset(members), members, deeper=len(members) < len(levels), approximate=False)


def _walking(query: RecordQuery) -> ExtensionCondition | None:
    return next((c for c in _added(query) if c.resolution is not None and c.resolution.walk is not None), None)


async def _walk(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, found: RecordCandidates,
    connector_ids: list[str], *, window: int, deadline: float, query_id: str,
) -> HierarchyWalk | None:
    """The walk the scan returned, pruned at every record the access check
    refuses, and its members set on the condition for the evaluator. None
    when the query walks nothing."""
    cond = _walking(query)
    if cond is None:
        return None
    spec = cond.resolution.walk
    ids = sorted({e.id for e in found.walk})
    proof = await admit(graph_provider, context, ())
    stopped = False
    for start in range(0, len(ids), window):
        if start and clock.monotonic() >= deadline:
            # Unchecked records are not admitted: the walk stops short, never wide.
            stopped = True
            break
        proof = proof.merged(await admit(graph_provider, context, ids[start:start + window]))
    admitted = frozenset(proof.ids)
    walk = prune_walk(spec.root_ids, found.walk, admitted, spec.depth)
    in_scope = {e.id for e in found.walk if e.connector_id in set(connector_ids)}
    walk = HierarchyWalk(walk.members, {n: lv for n, lv in walk.levels.items() if n in in_scope}, walk.deeper,
                         approximate=found.walk_capped or stopped, admitted=proof.restrict(walk.members))
    cond.set_walk_members(walk.members)
    logger.debug("record query id=%s walk: walked=%d admitted=%d members=%d deeper=%s approximate=%s",
                 query_id, len(ids), len(admitted), len(walk.members), walk.deeper, walk.approximate)
    return walk


def _count_where(query: RecordQuery, rows: list[Row], matched_ids: frozenset[str]) -> None:
    """Hands each added condition the number of matched records its ``count_where`` holds for."""
    for cond in _added(query):
        resolution = cond.resolution
        if resolution is None or resolution.count_where is None:
            continue
        counted = sum(1 for row in rows
                      if str(row["_key"]) in matched_ids and evaluate(resolution.count_where, row).value is True)
        cond.resolve(replace(resolution, counted=counted))


def _notes(query: RecordQuery, walk: HierarchyWalk | None, *, approximate: bool) -> list[str]:
    """What each added condition says it counted."""
    out = []
    conditions = registry().conditions
    for cond in _added(query):
        if cond.resolution.matches_nothing:
            # An id the user cannot open reads as one that names nothing: nothing to say.
            continue
        summary = None
        if cond.resolution.walk is not None and walk is not None:
            summary = WalkSummary(items=len(walk.levels), levels=max(walk.levels.values(), default=0),
                                  depth=cond.resolution.walk.depth, deeper=walk.deeper, approximate=approximate)
        line = conditions[cond.name].summary(cond.value, cond.resolution, summary)
        if line:
            out.append(line)
    return out


class QueryNotRunnable(ValueError):
    """The query cannot run as asked (a mention too broad to list); the message says what to change."""


TOO_MANY_PEOPLE_MSG = (
    "The query names too many people to resolve every account of each at once; ask about fewer people per call."
)


TOO_BROAD_MENTION_MSG = (
    "The mentions condition matches too many records to list; narrow it with a tighter range or a name, "
    "or add another condition."
)


async def resolve_mentions(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
    connector_ids: list[str], *, scan_cap: int = SCAN_CAP, query_id: str = "", user_id: str = "",
) -> RecordQuery:
    """``query`` with each mentions condition resolved to the records of
    ``connector_ids`` whose text mentions the value (the named-entity graph),
    at most ``scan_cap`` of them; the provider then scans only those. A value
    too broad across the org is matched again within the records ``user_id``
    can read, so "too many" is never decided by records they cannot read."""
    mentions = [c for c in query.where if isinstance(c, MentionCondition)]
    if not mentions:
        return query
    resolved = query.model_copy(deep=True)
    resolver, in_scope = EntityFilterResolver(graph_provider), set(connector_ids)
    for cond in (c for c in resolved.where if isinstance(c, MentionCondition)):
        try:
            match = await resolver.match(context.org_id, cond.entity_filter(), limit=scan_cap)
        except EntityFilterUnavailableError as exc:
            raise EntityAccessError("Record query failed") from exc
        if match.error == TOO_BROAD_MESSAGE:
            match = await _match_within_readable(
                graph_provider, resolver, context, cond, connector_ids, user_id, scan_cap, query_id,
            )
        if match.error == TOO_BROAD_MESSAGE:
            raise QueryNotRunnable(TOO_BROAD_MENTION_MSG)
        if match.error:
            raise QueryNotRunnable(match.error)
        cond.resolve(frozenset(h.record_id for h in match.hits if h.connector_id in in_scope))
        logger.debug("record query id=%s mention resolved: hits=%d in_scope=%d", query_id, len(match.hits),
                     len(cond.record_ids or ()))
    return resolved


async def _match_within_readable(
    graph_provider: IGraphDBProvider, resolver: EntityFilterResolver, context: EntityAccessContext,
    cond: MentionCondition, connector_ids: list[str], user_id: str, scan_cap: int, query_id: str,
) -> EntityFilterMatch:
    # shortcut: counted over the connectors in scope, not only the turn's selection
    # inside them (the readable-record query has no selection filter); rows are
    # still decided by the access check of the scan.
    try:
        readable = await graph_provider.get_accessible_virtual_record_ids(
            user_id, context.org_id, {"apps": connector_ids}, raise_on_error=True,
        )
        # One record id per virtual record id: the other readable copies of a document are records of their own.
        within = list(dict.fromkeys(readable.values()))
        match = await resolver.match(context.org_id, cond.entity_filter(), within=within, limit=scan_cap)
        if match.error is None and match.hits:
            match = await _with_readable_copies(graph_provider, context, match)
    except EntityAccessError:
        raise
    except Exception as exc:
        logger.debug("record query id=%s mention: readable-records match failed", query_id)
        raise EntityAccessError("Record query failed") from exc
    logger.debug("record query id=%s mention too broad across the org: readable=%d hits=%d too_broad=%s",
                 query_id, len(within), len(match.hits), match.error == TOO_BROAD_MESSAGE)
    return match


_COPY_LOOKUPS_AT_ONCE = 25


async def _with_readable_copies(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, match: EntityFilterMatch,
) -> EntityFilterMatch:
    """``match`` plus every other record of the same documents the access check admits: the records are counted
    one by one (a copy is a record), so the readable copy a hit's document has elsewhere is a hit too."""
    known = {h.record_id for h in match.hits}
    by_virtual = {h.virtual_record_id: h for h in match.hits if h.virtual_record_id}
    copies: list[tuple[str, EntityFilterHit]] = []
    virtual_ids = list(by_virtual)
    for start in range(0, len(virtual_ids), _COPY_LOOKUPS_AT_ONCE):
        chunk = virtual_ids[start:start + _COPY_LOOKUPS_AT_ONCE]
        found = await asyncio.gather(*(
            graph_provider.get_records_by_virtual_record_id(v, raise_on_error=True) for v in chunk
        ))
        copies += [(rid, by_virtual[v]) for v, ids in zip(chunk, found, strict=True) for rid in ids if rid not in known]
    admitted = await admitted_node_ids(graph_provider, context, (rid for rid, _ in copies))
    extra = tuple(
        EntityFilterHit(rid, hit.virtual_record_id, hit.connector_id, hit.record_type, hit.sort_ts)
        for rid, hit in dict(copies).items() if rid in admitted
    )
    return EntityFilterMatch(hits=(*match.hits, *extra)) if extra else match


async def resolve_links(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
) -> RecordQuery:
    """``query`` with each ``linked_to`` naming only the records the user may read, decided by the access check
    every record passes. A link to a record they cannot read is a link to one that does not exist: the scan is
    never seeded from it, so the records linked to it cannot tell it is there."""
    if not any(isinstance(c, LinkCondition) for c in walk_conditions(query.where)):
        return query
    resolved = query.model_copy(deep=True)
    conditions = [c for c in walk_conditions(resolved.where) if isinstance(c, LinkCondition)]
    readable = await admitted_node_ids(graph_provider, context, (i for c in conditions for i in c.linked_to.ids))
    for cond in conditions:
        cond.linked_to.ids = [i for i in cond.linked_to.ids if i in readable]
    return resolved


async def resolve_people(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, *, query_id: str = "",
) -> RecordQuery:
    """``query`` with each person condition naming every node of the people
    its ids name (``person_identity``), and ``me`` as the user asking. Ids
    are resolved inside the user's org only; one the org does not hold stays
    as given and matches nothing. A person named as an entity is a person
    condition in any role, so it names every node of that person too, as
    ``find_records_by_entity`` does."""
    if not any(isinstance(c, PersonCondition) or _person_entity(c) for c in walk_conditions(query.where)):
        return query
    resolved = query.model_copy(deep=True)
    resolved.where = _person_entities_as_people(resolved.where)
    conditions = [c for c in walk_conditions(resolved.where) if isinstance(c, PersonCondition)]
    if any(not c.person.ids for c in conditions):
        # The tool resolves names first: the engine never guesses who a name is.
        raise QueryNotRunnable("a person condition reached the engine without ids")

    def named(ids: list[str]) -> list[str]:
        return [context.user_key if i.strip().casefold() == SELF_ID else i for i in ids]

    asked = list(dict.fromkeys(i for c in conditions for i in named(c.person.ids)))
    try:
        people = await people_of(graph_provider, context.org_id, asked)
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    if sum(len(person.nodes) for person in people) >= MAX_PERSON_NODES:
        # The lookup stops at the limit, so a person's other accounts may be missing: refuse rather than count short.
        logger.debug("record query id=%s people: node limit reached asked=%d", query_id, len(asked))
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG)
    mates = {i: person.ids for person in people for i in person.ids}
    for cond in conditions:
        ids = named(cond.person.ids)
        cond.person.ids = list(dict.fromkeys([*ids, *(m for i in ids for m in mates.get(i, ()))]))
    logger.debug(
        "record query id=%s people resolved: conditions=%d asked=%d people=%d nodes=%d",
        query_id, len(conditions), len(asked), len(people), len(mates),
    )
    return resolved


def _person_entity(cond: Condition) -> bool:
    return isinstance(cond, EntityCondition) and cond.entity.type == "person"


def _person_entities_as_people(conditions: list[Condition]) -> list[Condition]:
    out: list[Condition] = []
    for cond in conditions:
        if _person_entity(cond):
            out.append(PersonCondition(person={"ids": [cond.entity.id]}))
        elif isinstance(cond, AllOf):
            out.append(cond.model_copy(update={"all_of": _person_entities_as_people(cond.all_of)}))
        elif isinstance(cond, AnyOf):
            out.append(cond.model_copy(update={"any_of": _person_entities_as_people(cond.any_of)}))
        elif isinstance(cond, Not):
            out.append(cond.model_copy(update={"not_": _person_entities_as_people([cond.not_])[0]}))
        else:
            out.append(cond)
    return out


def _result(
    query: RecordQuery, admitted: list[Row], *, approximate: bool, app_names: Mapping[str, str] | None = None,
    binding: attr.AttributeBinding | None = None,
) -> RecordQueryResult:
    found = tally(query, admitted, keep_not_classified=MAX_TO_CLASSIFY)
    matched = found.matched
    value, missing = aggregate_value(query, matched) if query.aggregate.op != "count" else (float(len(matched)), 0)
    added = registry().aggregates.get(query.aggregate.op)
    shown, start, next_cursor = page(
        matched, sort=query.sort, cursor=query.cursor, limit=query.limit, value_of=field_value,
    )
    # Classification reads a record's text: one that will never have any is not handed to it.
    waiting = {r["_key"]: r for r in [*shown, *found.not_classified]
               if classification_pending(r) and not never_has_text(r)}
    # A row read without its indexing fields says nothing about its text.
    unsearchable = [r for r in matched if "indexingStatus" in r and not has_searchable_text(r)]
    never = sum(1 for r in unsearchable if never_has_text(r))
    # A null status says neither that indexing will run nor that it will not.
    unstated = sum(1 for r in unsearchable if r.get("indexingStatus") is None)
    no_state_category = Counter(found.no_state_category)
    grouped_by_state_category = query.group_by is not None and query.group_by.field == STATE_CATEGORY
    if STATE_CATEGORY in query.describe and not grouped_by_state_category:
        # A grouping by state category lists these as its unassigned groups already.
        no_state_category.update(raw_status(r) for r in matched if is_work_item(r) and state_category(r) is None)
    return RecordQueryResult(
        total=len(matched), approximate=approximate, value=value, value_missing=missing,
        extension_value=added.compute(query, matched, grouped=False) if added is not None else None,
        groups=groups(query, matched, app_names=app_names),
        unassigned=unassigned(query, matched),
        unknown=dict(found.unknown), lacking=dict(found.lacking),
        included_without_value=dict(found.included), described=_described(query, matched), no_state_category=dict(no_state_category.most_common()),
        no_state_category_unjudged=sum(found.no_state_category.values()),
        rows=[row_view(r, app_names) for r in shown], offset=start, next_cursor=next_cursor,
        not_classified=[_first_use_doc(r) for r in list(waiting.values())[:MAX_TO_CLASSIFY]],
        matched_rows=list(matched) if query.text is not None else [],
        matched_ids=frozenset(str(r["_key"]) for r in matched),
        matched_virtual_ids=frozenset(str(r["virtualRecordId"]) for r in matched if r.get("virtualRecordId")),
        attribute_summaries={k: attr.summarize(k, matched) for k in query.describe if is_attribute_key(k)},
        named=dict(Counter(k for r in admitted for k in r.get(attr.NAMED) or ())),
        includes_extracted=_counts_extracted(query, binding, matched),
        text_pending=len(unsearchable) - never - unstated, text_never=never, text_unstated=unstated,
        no_searchable_text=len(unsearchable),
    )


def _counts_extracted(query: RecordQuery, binding: attr.AttributeBinding | None, matched: list[Row]) -> bool:
    """Whether a value extraction found decided a match: a condition, the grouping or the aggregate read one."""
    if binding is None:
        return False
    # A key ``describe`` also names still decided the match when a condition, the grouping or the aggregate read it.
    read = set(query.deciding_attribute_keys)
    return any(set(r.get(attr.EXTRACTED) or ()) & read for r in matched)


def _first_use_doc(row: Row) -> dict[str, Any]:
    return {k: row.get(k) for k in _FIRST_USE_FIELDS}


def _described(query: RecordQuery, matched: list[Row]) -> dict[str, list[Group]]:
    out: dict[str, list[Group]] = {}
    for name in query.describe:
        if name not in FIELDS:  # an attribute: summarised apart (``attribute_summaries``), or a lookup the caller answers
            continue
        counts: Counter[str] = Counter()
        for row in matched:
            value = field_value(row, name)
            if isinstance(value, list):
                counts.update(set(value))
            elif value is not None:
                counts[str(value)] += 1
        out[name] = [Group(key=k, label=k, count=n) for k, n in counts.most_common(MAX_DESCRIBED_VALUES)]
    return out


def _day(epoch_ms: int | None) -> str | None:
    return None if epoch_ms is None else utc_day(epoch_ms)


def _state_category_view(row: Row, app_names: Mapping[str, str]) -> str | None:
    """A record's state category, with the source's own status name when that says
    something else ("done (Jira: Won't do)", the app named as the user named
    it, else its connector); "not mapped" when its status maps to none, never
    a guess."""
    if not is_work_item(row):
        return None
    category = state_category(row)
    ticket, project = row.get("ticket") or {}, row.get("project") or {}
    named = ticket.get("sourceStatus") or project.get("status")
    if category is None:
        return "not mapped" if (named or ticket.get("status")) else None
    if not named or str(named).strip().lower().replace(" ", "_").replace("-", "_") == category:
        return category
    source = app_names.get(str(row.get("connectorId") or "")) or row.get("connectorName") or "source"
    return f"{category} ({source}: {named})"


def _percent(share: float | None) -> str | None:
    return None if share is None else f"{round(float(share) * 100)}%"


def row_view(row: Row, app_names: Mapping[str, str] | None = None) -> dict[str, Any]:
    """A row as the agent reads it: names, not ids, first; empty values left
    out. ``app_names`` (connector id to the app's name) names the source in a state category."""
    project = row.get("project") or {}
    people: dict[str, list[str]] = {}
    for p in row.get("people") or []:
        role = ROLE_OF_EDGE.get(p["role"], p["role"].lower())
        people.setdefault(role, []).append(p.get("name") or p["id"])

    def stored(name: str) -> Any:  # noqa: ANN401 - as the provider returned it
        return stored_value(row, FIELDS[name])

    view = {
        "title": row.get("recordName"), "type": stored("record_type"), "item_type": stored("item_type"),
        "source": stored("source"),
        "status": stored("source_status") or stored("status") or stored("project_status"),
        # A project's priority and lead are shown but are not fields a query filters on.
        "state_category": _state_category_view(row, app_names or {}), "priority": stored("priority") or project.get("priority"),
        "created": _day(stored("created")), "updated": _day(stored("updated")),
        "resolved": _day(stored("resolved")),
        "releases": stored("release"), "milestone": stored("milestone"),
        "iterations": stored("iteration"), "components": stored("component"),
        "labels": stored("labels"), "points": stored("points"),
        "health": stored("health"), "progress": _percent(stored("progress")),
        "lead": project.get("leadName"), "start_date": _day(stored("start_date")),
        "target_date": _day(stored("target_date")), "completed": _day(stored("completed")),
        "amount": stored("amount"),
        "outcome": field_value(row, "deal_outcome"), "close_date": stored("close_date"),
        # Bound attribute keys' resolved values; the tool shows them by label.
        "attributes": dict(row.get(attr.VALUES) or {}) or None,
        "people": {k: sorted(set(v)) for k, v in people.items()} or None,
        "organizations": sorted({o.get("name") or o["id"] for o in row.get("organizations") or []}) or None,
        # No URL: a row is cited by record_id, and a link the source hides must never show.
        "record_id": row.get("_key"),
        **({"indexed": has_searchable_text(row), "indexing_status": row.get("indexingStatus")}
           if "indexingStatus" in row else {}),
    }
    return {k: v for k, v in view.items() if v not in (None, "", [], {})}


__all__ = [
    "DEADLINE_SECONDS", "MAX_TO_CLASSIFY", "NO_PERSON_ID", "SCAN_CAP", "SELF_ID", "TOO_BROAD_MENTION_MSG", "WINDOW",
    "HierarchyWalk", "QueryNotRunnable", "prune_walk", "resolve_extensions", "resolve_mentions", "resolve_people",
    "row_view", "run_record_query",
]
