"""Running a record query: candidates from the provider, every one decided by
the access check every entity tool uses, then evaluated and aggregated over
the admitted rows only. See ``docs/record-query.md``.

A total is exact unless a limit stopped the count, and then it says so:
``approximate`` once a record was admitted, a lower bound; before that
``stopped_before_any``, which is no number at all. The scan cap counts admitted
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
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.content_state import ContentState
from app.models.work_state import StateCategory
from app.modules.attributes.definition import (
    ANY_SOURCE,
    AttributeDefinition,
    AttributeType,
)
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
    readable_people,
)
from app.modules.retrieval.person_identity import MAX_PERSON_NODES, people_of
from app.modules.retrieval.record_fields import (
    FIELDS,
    PERSON_EDGES,
    ROLE_EDGES,
    Store,
)
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.evaluate import (
    CONTENT_STATE,
    NOT_CLASSIFIED,
    ROLE_CARRIERS,
    ROLE_OF_EDGE,
    ROLES_HELD,
    STATE_CATEGORY,
    aggregate_value,
    bounded_groups,
    evaluate,
    evaluate_all,
    field_value,
    is_work_item,
    may_be_in_another_group,
    other_group,
    raw_status,
    state_category,
    stored_value,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.extensions import (
    MAX_WALK_NODES,
    ConditionNotRunnable,
    Resolution,
    ResolveContext,
    WalkSummary,
    registry,
)
from app.modules.retrieval.record_query.membership import (
    DeclarationReader,
    no_declarations,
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
    walks_to_parent,
)
from app.modules.retrieval.record_query.paging import candidate_key, decode_cursor, page
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedFacts,
    PushedWalk,
    pushdown,
)
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.modules.retrieval.record_query.role_carriers import known_role_carriers
from app.modules.retrieval.selection_scope import candidate_filters
from app.services.graph_db.common.record_query_fragments import PARENTS_PER_ROW
from app.services.graph_db.common.record_query_rows import (
    LINKED_PER_ROW,
    classification_pending,
    has_searchable_text,
    never_has_text,
)
from app.utils import clock
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from app.utils.time_conversion import utc_day

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.person_identity import Person
    from app.modules.retrieval.record_query.evaluate import Row
    from app.modules.retrieval.record_query.extensions import Walk
    from app.modules.retrieval.record_query.paging import SortKey
    from app.services.graph_db.common.record_query_rows import (
        CandidateKey,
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
# What a question whether anyone holds a role waits, at most, for a connector whose roles are not known yet.
ROLE_CARRIERS_WAIT_SECONDS = 5.0
# A record with as many parents as were asked for is asked for this many times more, until it has fewer; one read asks for
# about so many parents in all.
_MORE_PARENTS = 20
_PARENTS_AT_ONCE = 20_000
# What deciding whether an asked person outside the org may be told of can take, for one who shares an address.
_OUTSIDERS_SECONDS = 3.0
# Records one query hands to classification on first use, as one search does.
MAX_TO_CLASSIFY = 50
_FIRST_USE_FIELDS = ("_key", "virtualRecordId", "contentRev", "connectorId", "connectorName", "mimeType",
                     "indexingStatus", "extractionStatus")


class IdsUndecided(EntityAccessError):
    """Whether a record the user can read names the people of ``ids`` was not found out in time. That takes so long only
    among many records they cannot read, so whoever answers has to say what they say of ids that name nothing."""

    def __init__(self, ids: list[str]) -> None:
        super().__init__("Record query failed")
        self.ids = ids


def _connector_ids(context: EntityAccessContext, query: RecordQuery) -> list[str]:
    """As ``connector_scope``, per condition: a record group the user cannot reach
    lists only app-level connectors' records, where app access alone grants them.
    The groups of one container condition are alternatives (their connectors add
    up); every condition must hold (theirs intersect), so two sources named
    apart leave no connector."""
    pushed = pushdown(query)
    clauses = [[e["id"]] for e in pushed.get("entities", []) if e["type"] == RECORD_GROUP_ENTITY_TYPE]
    clauses += [list(named) for named in pushed.get("containers", [])]
    connectors = set(context.app_ids)
    for clause in clauses:
        connectors &= {c for g in clause for c in context.connector_scope(RECORD_GROUP_ENTITY_TYPE, g)}
    for cond in query.where:
        if isinstance(cond, FieldCondition) and cond.connectors is not None:
            connectors &= cond.connectors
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
    declarations: DeclarationReader | None = None,
    walk_node_cap: int = MAX_WALK_NODES,
    group_key_cap: int = policy.MAX_GROUP_KEYS,
    holders_only: bool = False,
    pointers: bool = True,
    every_described_value: bool = False,
) -> RecordQueryResult:
    """``attributes`` binds the attribute keys the query names (``attributes.bind``); every row is read without its claim
    maps, with the resolved value of each bound key. ``anchor`` is the ``now`` relative date bounds are read at (the
    product clock when None). ``candidate_ceiling`` bounds the candidates read in all (``scan_cap`` times
    ``CANDIDATE_CEILING_FACTOR`` when None). ``until_deadline`` lifts that bound: the scan reads candidates until
    ``scan_cap`` records are admitted, the candidates run out or the deadline, so where it stops never depends on how
    many records the asker cannot read precede a readable one (the holder probe; ``checked_all`` says it ran out).
    ``declarations`` reads the connector declarations that say how a work record holds its sub-items (none
    declared when None). ``walk_node_cap`` and ``group_key_cap`` bound a hierarchy walk and a grouping's keys.
    ``holders_only`` (the holder probe) reads only records whose stored claims name an attribute key the conditions use
    (``pushdown``): the caller reads values and ``named`` alone, so ``unknown`` counts only among those records.
    ``pointers`` False leaves out the advice of a zero (``_zero_guards``) and its reads: for a caller that takes the result
    as evidence and says none of its notes. ``every_described_value``: ``described`` holds every value, not the top ones,
    for a caller that asks whether a value exists.

    ``apps``, when given, narrows the connectors read to those of them in scope.
    ``user_id`` (the asking user's ``userId``) counts a mention too broad across
    the org within the records that user can read. ``people_and_companies`` is the
    request's policy: without it a row carries no person or organisation."""
    qid = correlation_id or uuid.uuid4().hex[:12]
    query.anchor_time(anchor or TimeAnchor.current())
    connector_ids = _connector_ids(context, query)
    apps_read = None if apps is None else set(apps)
    if apps_read is not None:
        connector_ids = [c for c in connector_ids if c in apps_read]
    if (holding := _attribute_connectors(query, attributes)) is not None:
        connector_ids = [c for c in connector_ids if c in holding]
    if attributes is not None and attributes.definitions:
        path, reason = attr.route(attributes)
        log_event(logger, "record_query.attributes.route", level=logging.DEBUG, query_id=qid, route=path.value,
                  reason=reason.value, keys=len(attributes.definitions))
    if not connector_ids:
        logger.debug("record query %s: no connector in scope", qid)
        return RecordQueryResult(total=0, resolved_query=query, checked_all=True)
    query, outsiders = await resolve_people_and_outsiders(
        graph_provider, context, query, query_id=qid, seconds=min(_OUTSIDERS_SECONDS, deadline_seconds))
    query = await resolve_links(graph_provider, context, query)
    query = await resolve_mentions(
        graph_provider, context, query, connector_ids, scan_cap=scan_cap, query_id=qid, user_id=user_id,
    )
    if _names_no_readable_link(query):
        # As a link to a record that does not exist: one the user cannot read matches nothing.
        return RecordQueryResult(total=0, resolved_query=query, connector_ids=connector_ids, checked_all=True)
    started = clock.monotonic()
    deadline = started + deadline_seconds
    query = _parents_as_walks(query)
    query = await resolve_extensions(graph_provider, context, query, query_id=qid, timeout_seconds=deadline_seconds,
                                     declarations=declarations, walk_node_cap=walk_node_cap, apps=apps_read)
    pushed = pushdown(query, attributes, holders_only=holders_only)
    parents = ParentAdmission(graph_provider, context, window) if (pushed.get("facts") or {}).get("parents") else None
    carriers = await _role_carriers(graph_provider, context, query, connector_ids, deadline=deadline)
    logger.debug("record query %s: scan start org=%s connectors=%d keys=%s", qid, context.org_id,
                 len(connector_ids), sorted(pushed))
    decided: dict[str, Row | None] = {}
    after = decode_cursor(query.sort, query.cursor) if query.cursor else None

    def priority(k: CandidateKey) -> tuple[bool, SortKey]:
        # A time-sorted page is decided in its own order, the rows after its cursor first: a deadline then stops it
        # at one place, before which every candidate is decided, and a continuation goes further than the last.
        place = candidate_key(query.sort, k.sort_ts, k.id)
        return after is not None and place <= after, place

    timed = candidate_key(query.sort, 0, "") is not None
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
        if timed:
            todo.sort(key=priority)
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
            unread = await parents.settle(rows, proof, deadline=deadline) if parents is not None else frozenset()
            by_id = {str(r.get("_key")): r for r in rows}
            for k in keys:
                if k.id in unread:
                    # Not decided, as a candidate the deadline left out: it may have a parent the user can open.
                    stopped_early = True
                    continue
                row = by_id.get(k.id)
                if row is not None:
                    # Claim maps never travel past this point: only bound keys' resolved values do.
                    row = attr.resolve_row(row, attributes)
                    if carriers is not None:
                        row[ROLES_HELD] = frozenset(p["role"] for p in row.get("people") or [])
                        pairs = carriers.get(str(row.get("connectorId") or ""))
                        if pairs is not None:
                            row[ROLE_CARRIERS] = pairs
                decided[k.id] = without_people(row) if row is not None and not people_and_companies else row
                admitted_count += row is not None
            if stopped_early or admitted_count >= scan_cap:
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
    # Rows keep the scan's order and the time it ordered them by; the cap keeps them in the order they were decided.
    kept: set[str] = set()
    over = False
    for k in sorted(found.keys, key=priority) if timed else found.keys:
        if decided.get(k.id) is None:
            continue
        if len(kept) >= scan_cap:
            over = True
            break
        kept.add(k.id)
    admitted_rows = [{**decided[k.id], "sortTs": k.sort_ts} for k in found.keys if k.id in kept]
    undecided = any(k.id not in decided for k in found.keys)
    stop, resume = _page_bounds(query, found.keys, decided, kept, after) if timed else (None, None)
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
    # Split only now, over admitted rows, so the count in the archived line tells of no record the user cannot read.
    admitted_rows, archived = split_archived(query, admitted_rows)
    result = _result(query, admitted_rows, approximate=stopped is not None and seen_any, app_names=context.app_names,
                     binding=attributes, group_key_cap=group_key_cap, stop=stop, resume=resume,
                     not_exact=[*_qualifiers(query, walk), *_roles_not_read(query, admitted_rows, carriers)],
                     stopped=stopped is not None,
                     every_described_value=every_described_value)
    if query.limit and not result.page_stopped and (not timed or not result.next_cursor) and (
        found.capped or (walk is not None and walk.approximate) or (not timed and (stopped_early or undecided))
    ):
        # Candidates were left unread, or read in no order the page follows: no place to resume from is safe, so the
        # page says it stopped instead of reading as the end of the list. A full field-sorted page holds only the scan's
        # prefix, so its cursor would skip an unread record that sorts earlier.
        result.next_cursor = None
        result.page_stopped = True
    result.stopped = stopped if result.approximate else None
    # A row admitted past the cap and dropped was read but not returned: a holder may be among them.
    result.checked_all = not (over or stopped_early or found.capped or undecided
                              or (walk is not None and walk.approximate))
    result.stopped_before_any = not result.checked_all and not seen_any
    result.connector_ids, result.resolved_query = connector_ids, query
    _count_where(query, admitted_rows, result.matched_ids)
    result.notes = _notes(query, walk, approximate=not result.complete)
    if archived_matched := tally(query, archived).matched:
        result.archived_not_counted = len(archived_matched)
        result.notes.append(policy.archived_not_counted(
            [str(r.get("recordType") or "") for r in archived_matched],
            None if result.approximate else len(archived_matched),
        ))
    if parents is not None:
        await parents.name_groups(result, query, deadline=deadline)
    if pointers and not result.total and result.complete:
        result.notes += [policy.PERSON_NOT_MEMBER_ZERO.format(person_id=i) for i in outsiders[:policy.MAX_ZERO_GUARD_ROOTS]]
        result.notes += await _zero_guards(graph_provider, context, query, walk, connector_ids,
                                           window=window, walk_node_cap=walk_node_cap, deadline=deadline,
                                           declarations=declarations, query_id=qid, apps=apps_read)
    logger.info(
        "record query %s org=%s scans=%d scanned=%d admitted=%d total=%d approximate=%s stopped=%s "
        "not_classified=%d ms=%d",
        qid, context.org_id, scans, len(found.keys), len(admitted_rows), result.total, result.approximate,
        result.stopped, result.unknown.get(NOT_CLASSIFIED, 0), (clock.monotonic() - started) * 1000,
    )
    return result


def leaves_out_archived(query: RecordQuery) -> bool:
    """Whether ``query`` leaves archived records out: it names content_state nowhere (a condition, nested or added by an
    extension, the grouping, the aggregate or describe). The query tool has no condition that names a matched record
    by its own id."""
    name = CONTENT_STATE
    conditions = list(walk_conditions(query.where))
    for cond in _added(query):
        if cond.resolution is not None:
            conditions += walk_conditions(list(cond.resolution.conditions))
    return not (_shows_state(query) or any(isinstance(c, FieldCondition) and c.field == name for c in conditions))


def _shows_state(query: RecordQuery) -> bool:
    """Whether the answer itself shows content_state: described, grouped by or aggregated."""
    by = query.group_by
    return (CONTENT_STATE in query.describe or query.aggregate.field == CONTENT_STATE
            or (by is not None and by.field == CONTENT_STATE))


def is_archived(row: Row) -> bool:
    """A record its source stores as archived; one with no stored state is not stated, and counted."""
    return str(row.get(field_spec(CONTENT_STATE).row_name) or "").lower() == ContentState.ARCHIVED.value


def split_archived(query: RecordQuery, rows: list[Row]) -> tuple[list[Row], list[Row]]:
    """``rows`` without the archived ones, and those, when the query leaves archived records out. Every path that
    answers with records applies it: the count here, the recall check on the hits it reads."""
    if not leaves_out_archived(query):
        return rows, []
    kept, archived = [], []
    for row in rows:
        (archived if is_archived(row) else kept).append(row)
    return kept, archived


def _page_bounds(
    query: RecordQuery, keys: list[CandidateKey], decided: Mapping[str, Row | None], kept: set[str],
    after: SortKey | None,
) -> tuple[SortKey | None, SortKey | None]:
    """For a time sort: the place of the first candidate after the cursor that was not decided (or was left out at
    the cap), and the place of the last admitted record before it. That record may match nothing; it is still one
    the user can open, so a cursor naming it tells of no record the access check refused."""
    def place(k: CandidateKey) -> SortKey:
        return candidate_key(query.sort, k.sort_ts, k.id)

    later = [k for k in keys if after is None or place(k) > after]
    open_ = [place(k) for k in later if k.id not in decided or (decided[k.id] is not None and k.id not in kept)]
    stop = min(open_, default=None)
    if stop is None:
        return None, None
    resume = max((place(k) for k in later if k.id in kept and place(k) < stop), default=None)
    return stop, resume


def without_people(row: Row) -> Row:
    """A row of a request whose policy has no people and companies: none of them, so no later step can show one."""
    return {k: v for k, v in row.items() if k not in ("people", "organizations")}


def _names_no_readable_link(query: RecordQuery) -> bool:
    return any(isinstance(c, LinkCondition) and not c.linked_to.ids for c in query.where)


def _added(query: RecordQuery) -> list[ExtensionCondition]:
    return [c for c in query.where if isinstance(c, ExtensionCondition)]


async def resolve_extensions(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, *, query_id: str = "",
    timeout_seconds: float = DEADLINE_SECONDS, declarations: DeclarationReader | None = None,
    walk_node_cap: int = MAX_WALK_NODES, apps: Iterable[str] | None = None,
) -> RecordQuery:
    """``query`` with every added condition resolved by its extension. An
    extension reads rows only through the access check, and only of the apps
    the request reads (``apps``, those in scope when None), so a record the user
    cannot open, or one of an app left out, reads exactly as an id that names
    nothing."""
    if not _added(query):
        return query
    resolved = query.model_copy(deep=True)

    async def from_readable_roots(resolution: Resolution) -> Resolution:
        # The walk is pruned at every record the user cannot open, its roots too: an extension that names a root
        # without reading it must not count what lies below a record the user cannot see, nor speak of one whose app
        # is left out. A walk with no readable root matches nothing, as an id that names nothing does.
        if resolution.walk is None:
            return resolution
        roots = resolution.walk.root_ids
        # An id the extension read was decided then, for the same asker and apps; only the others are read here.
        if unread := [r for r in roots if r not in read]:
            await read_rows(unread)
        kept = tuple(r for r in roots if read[r])
        if not kept:
            return Resolution(note=resolution.note)
        return resolution if kept == roots else replace(resolution, walk=replace(resolution.walk, root_ids=kept))

    ctx = _resolve_context(graph_provider, context, query_id=query_id, deadline=clock.monotonic() + timeout_seconds,
                           declarations=declarations, apps=apps)
    read: dict[str, bool] = {}  # each id asked for, and whether its row was given

    async def read_rows(ids: list[str]) -> list[Row]:
        rows = await ctx.read_rows(ids)
        given = {str(row["_key"]) for row in rows}
        read.update({i: i in given for i in ids})
        return rows

    noting = replace(ctx, read_rows=read_rows)
    conditions = registry().conditions
    for cond in _added(resolved):
        try:
            resolution = await from_readable_roots(await conditions[cond.name].resolve(cond.value, noting))
        except ConditionNotRunnable as exc:
            raise QueryNotRunnable(str(exc)) from exc
        if resolution.walk is not None and resolution.walk.max_nodes > walk_node_cap:
            resolution = replace(resolution, walk=replace(resolution.walk, max_nodes=walk_node_cap))
        cond.resolve(resolution)
        logger.debug("record query id=%s extension %s: conditions=%d walk=%s nothing=%s", query_id, cond.name,
                     len(resolution.conditions), resolution.walk is not None, resolution.matches_nothing)
    if sum(c.resolution.walk is not None for c in _added(resolved)) > 1:
        raise QueryNotRunnable("only one condition per query may walk the hierarchy; ask for one at a time")
    return resolved


def _resolve_context(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, *, query_id: str, deadline: float,
    declarations: DeclarationReader | None, apps: Iterable[str] | None, optional: bool = False,
) -> ResolveContext:
    """What an added condition resolves with: rows only through the access check and only of the apps the request
    reads, and the declarations of the asker's own connectors only (never an id the caller named that the asker may
    not use). Each read gets the time left until ``deadline`` when it starts, however many came before it.
    ``optional``: the rows are for advice only, so none are read (and none given) once the access check used the time up."""
    in_scope = context.app_ids if apps is None else context.app_ids & set(apps)

    async def read_rows(ids: list[str]) -> list[Row]:
        proof = await admit(graph_provider, context, ids)
        if optional and clock.monotonic() >= deadline:
            return []
        try:
            rows = await graph_provider.get_record_query_rows(
                context.org_id, admitted=proof, pushdown=Pushdown(),
                timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
            ) if proof.ids else []
        except Exception as exc:
            logger.debug("record query id=%s extension: row read failed", query_id)
            raise EntityAccessError("Record query failed") from exc
        read = []
        for row in rows:
            if row.get("connectorId") in in_scope:
                read.append(row)
            else:
                # The answer says nothing of it. No connector id means a damaged record: the line finds it.
                log_event(logger, "record_query.record_app_not_read", level=logging.DEBUG, query_id=query_id,
                          record_id=row["_key"], connector_id=row.get("connectorId"))
        return read

    reader = declarations or no_declarations
    memo: dict[str, Any] = {}

    async def declared(connector_ids: list[str]) -> Mapping[str, Any]:
        wanted = [c for c in dict.fromkeys(connector_ids) if c in context.app_ids and c not in memo]
        if wanted:
            try:
                found = await reader(context, wanted)
            except Exception as exc:
                # Read as undeclared, an outage would change which membership answers: never.
                logger.debug("record query id=%s declarations: read failed", query_id)
                raise EntityAccessError("Record query failed") from exc
            memo.update({c: found.get(c) for c in wanted})
        return {c: memo[c] for c in connector_ids if memo.get(c) is not None}

    return ResolveContext(context=context, read_rows=read_rows, query_id=query_id, declarations=declared)


async def readable_records(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, ids: Iterable[str], *, apps: Iterable[str] | None = None,
    timeout_seconds: float = DEADLINE_SECONDS,
) -> frozenset[str]:
    """Those of ``ids`` that name a record the asker can open, in the apps the request reads. A record they cannot open and
    an id that names nothing are left out alike."""
    asked = list(dict.fromkeys(ids))
    ctx = _resolve_context(graph_provider, context, query_id="", deadline=clock.monotonic() + timeout_seconds,
                           declarations=None, apps=apps)
    return frozenset(str(row["_key"]) for row in (await ctx.read_rows(asked) if asked else ()))


def _parents_as_walks(query: RecordQuery) -> RecordQuery:
    """``query`` with each ``parent in [ids]`` as the inside condition at depth 1 over those ids: one walk, so the
    two never answer differently."""
    if not any(walks_to_parent(c) for c in query.where):
        return query
    inside = registry().conditions.get("inside")
    if inside is None:
        raise QueryNotRunnable(policy.INSIDE_NOT_OFFERED_MSG)
    resolved = query.model_copy(deep=True)
    where: list[Condition] = []
    for cond in resolved.where:
        if walks_to_parent(cond):
            ids = list(dict.fromkeys(cond.in_ or ()))
            value = inside.model.model_validate({"id": ids[0], "depth": 1, "more_ids": ids[1:]})
            where.append(ExtensionCondition(name=inside.name, value=value))
        else:
            where.append(cond)
    resolved.where = where
    if sum(isinstance(c, ExtensionCondition) and c.name == inside.name for c in where) > 1:
        raise QueryNotRunnable("only one condition per query may walk the hierarchy; ask for one at a time")
    return resolved


async def _role_carriers(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, connector_ids: list[str], *,
    deadline: float,
) -> Mapping[str, frozenset[str]] | None:
    """For a query that asks whether anyone holds a role: the record types each connector writes each role for
    (``role_carriers``); None when the query asks no such thing. A connector whose set is not known decides nothing,
    so its records are unknown for the condition: the first question waits for the set, a quarter of its time at most."""
    if not any(isinstance(c, PersonCondition) and c.asks_missing for c in walk_conditions(query.where)):
        return None
    wait = min(ROLE_CARRIERS_WAIT_SECONDS, max(0.0, deadline - clock.monotonic()) / 4)
    return await known_role_carriers(graph_provider, context.org_id, connector_ids, wait_seconds=wait)


def _qualifiers(query: RecordQuery, walk: HierarchyWalk | None) -> list[str]:
    """The lines that withhold "exact" from the answer: a condition's own, always or when its walk reached no record
    the user can open (over admitted records only, so hidden records never change it)."""
    out = []
    for cond in _added(query):
        res = cond.resolution
        if res is None or res.qualifier is None:
            continue
        if res.when_empty and walk is not None and walk.levels:
            continue
        out.append(res.qualifier)
    return list(dict.fromkeys(out))


def _roles_not_read(query: RecordQuery, admitted: list[Row], carriers: Mapping[str, frozenset[str]] | None) -> list[str]:
    """The line that withholds "exact" while a connector has not been read through for the roles its records carry: one of
    its records the user can open may still match."""
    if carriers is None:
        return []
    undecided = any(ROLE_CARRIERS not in row and evaluate_all(query.where, row).value is None for row in admitted)
    return [policy.ROLES_NOT_READ_YET] if undecided else []


class ParentAdmission:
    """Each row's parent, kept only once the access check admits it: a parent the user cannot open reads as none.
    Distinct parent ids are admitted in windows, each once per query. A row carries a few parents (``PARENTS_PER_ROW``) and
    not which others there are: of a record that may have more all are read, or some the user cannot open would hide the one
    they can."""

    def __init__(self, graph_provider: IGraphDBProvider, context: EntityAccessContext, window: int) -> None:
        self.graph, self.context, self.window = graph_provider, context, window
        self.readable: dict[str, bool] = {}
        self.proof: AdmittedIds | None = None

    async def settle(self, rows: list[Row], proof: AdmittedIds, *, deadline: float) -> frozenset[str]:
        """Sets the parent of each of ``rows``, which ``proof`` admits. Returns the ids of those whose parents were not all
        looked at before ``deadline``: what such a row says of its parent is not to be used."""
        parents = {str(r.get("_key")): [str(p) for p in r.pop("parentIds", None) or ()] for r in rows}
        unread = await self._read_whole(parents, proof, deadline=deadline)
        new = sorted({p for ids in parents.values() for p in ids if p not in self.readable})
        for start in range(0, len(new), self.window):
            if start and clock.monotonic() >= deadline:
                break
            chunk = new[start:start + self.window]
            admitted = await admit(self.graph, self.context, chunk)
            self.proof = admitted if self.proof is None else self.proof.merged(admitted)
            ids = set(admitted.ids)
            self.readable.update({p: p in ids for p in chunk})
        for row in rows:
            row[field_spec("parent").row_name] = min((p for p in parents[str(row.get("_key"))] if self.readable.get(p)), default=None)
        return frozenset(i for i, ids in parents.items() if i in unread or any(p not in self.readable for p in ids))

    async def _read_whole(self, parents: dict[str, list[str]], proof: AdmittedIds, *, deadline: float) -> set[str]:
        """Asks again, for more each time, for the parents of every record that has as many as were asked for. Returns the
        records it had no time for."""
        at_most = PARENTS_PER_ROW
        full = [i for i, ids in parents.items() if len(ids) >= at_most]
        while full:
            at_most *= _MORE_PARENTS
            at_once = max(1, _PARENTS_AT_ONCE // at_most)
            for start in range(0, len(full), at_once):
                left = deadline - clock.monotonic()
                if left <= 0:
                    return set(full[start:]) | {i for i in full[:start] if len(parents[i]) >= at_most}
                try:
                    rows = await self.graph.get_record_query_rows(
                        self.context.org_id, admitted=proof.restrict(full[start:start + at_once]),
                        pushdown=Pushdown(facts=PushedFacts(parents=True, parents_at_most=at_most)),
                        timeout_seconds=left + _SERVER_GRACE_SECONDS,
                    )
                except Exception as exc:
                    raise EntityAccessError("Record query failed") from exc
                parents.update({str(r.get("_key")): [str(p) for p in r.get("parentIds") or ()] for r in rows})
            full = [i for i in full if len(parents[i]) >= at_most]
        return set()

    async def name_groups(self, result: RecordQueryResult, query: RecordQuery, *, deadline: float) -> None:
        """Labels a grouping by parent with each shown parent's name, read with the access check's proof."""
        by = query.group_by
        if by is None or by.field is None or is_attribute_key(by.field) or field_spec(by.field).store is not Store.PARENT:
            return
        if self.proof is None or not result.groups:
            return
        proof = self.proof.restrict(g.key for g in result.groups)
        try:
            rows = await self.graph.get_record_query_rows(
                self.context.org_id, admitted=proof, pushdown=Pushdown(),
                timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
            ) if proof.ids else []
        except Exception as exc:
            raise EntityAccessError("Record query failed") from exc
        names = {str(r.get("_key")): str(r.get("recordName") or r.get("_key")) for r in rows}
        result.groups = [g.model_copy(update={"label": names.get(g.key, g.key)}) for g in result.groups]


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
    """What the walks from each of ``roots`` alone reach, together, each record at
    its lowest level. Breadth first over ``edges``, entering admitted records
    only: a record the user cannot open ends the walk there, so its subtree
    counts only where another readable path reaches it. A root counts when
    another root reaches it, never for a way back to itself. The caller names
    admitted roots only."""
    children: dict[str, list[str]] = {}
    for edge in edges:
        children.setdefault(edge.parent_id, []).append(edge.id)
    # The two nearest roots of a record are enough: one of them is another root than the record itself, so a third
    # would change no level. From a single root this is a plain breadth-first search.
    nearest = {root: root for root in roots}
    reached_twice: set[str] = set()
    frontier, level, levels = list(nearest.items()), 0, {}
    while frontier and level <= depth:
        level += 1
        reached = []
        for parent, root in frontier:
            for child in children.get(parent, ()):
                if child not in admitted:
                    continue
                first = nearest.get(child)
                if first is None:
                    nearest[child] = root
                elif first == root or child in reached_twice:
                    continue
                else:
                    reached_twice.add(child)
                levels.setdefault(child, level)
                reached.append((child, root))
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
    walk = await _pruned(graph_provider, context, cond.resolution.walk, found, connector_ids, window=window,
                         deadline=deadline)
    cond.set_walk_members(walk.members)
    logger.debug("record query id=%s walk: walked=%d members=%d deeper=%s approximate=%s",
                 query_id, len({e.id for e in found.walk}), len(walk.members), walk.deeper, walk.approximate)
    return walk


async def _pruned(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, spec: Walk, found: RecordCandidates,
    connector_ids: list[str], *, window: int, deadline: float,
) -> HierarchyWalk:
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
    return HierarchyWalk(walk.members, {n: lv for n, lv in walk.levels.items() if n in in_scope}, walk.deeper,
                         approximate=found.walk_capped or stopped, admitted=proof.restrict(walk.members))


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
    relations = sorted({c.linked_to.relation for c in walk_conditions(query.where)
                        if isinstance(c, LinkCondition) and c.linked_to.relation})
    out = [policy.EITHER_DIRECTION.format(relation=r) for r in relations]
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


@contextmanager
def _costs_only_its_pointer() -> Iterator[None]:
    """A failed read of one pointer is logged and leaves that pointer unsaid. The count is finished, every record of it
    decided by access checks that answered: it stands, and so do the other pointers."""
    try:
        yield
    except EntityAccessError as exc:
        log_failure(logger, "record_query.pointer_not_read", exc, level=logging.WARNING, include_error_text=False)


async def _zero_guards(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, walk: HierarchyWalk | None,
    connector_ids: list[str], *, window: int, walk_node_cap: int, deadline: float,
    declarations: DeclarationReader | None, query_id: str, apps: Iterable[str] | None,
) -> list[str]:
    """Pointer lines for a zero that the other relation explains: a record ``linked_to`` names with no links but with
    sub-items, and an ``inside`` root with no sub-items but with links. Every count is of records the user can open, of
    the apps the request reads, archived ones only when the answer shows content_state: the number is the one the
    question the line gives answers with, asked without the query's other conditions, so a condition on content_state
    brings none in. Any other record changes no line, and none is said when that count is 0. Past the deadline no other
    record is started, and a count that is not read yet is not said. A read that fails costs its own line only."""
    lines = []

    def counted(rows: list[Row]) -> list[Row]:
        return rows if _shows_state(query) else [row for row in rows if not is_archived(row)]

    ctx = _resolve_context(graph_provider, context, query_id=query_id, deadline=deadline, declarations=declarations,
                           apps=apps, optional=True)
    walking = _walking(query)
    note = walking.resolution.note if walking is not None else None
    link_ids = getattr(note, "link_ids", ())
    if walk is not None and not walk.levels and link_ids and clock.monotonic() < deadline:
        with _costs_only_its_pointer():
            links_read = counted(await ctx.read_rows(list(link_ids)))
            if links_read:
                count = policy.count_text(len(links_read), complete=bool(getattr(note, "links_complete", True)))
                # The record the links are of, not the one the query names first: that one may not be read.
                lines.append(policy.INSIDE_ZERO_GUARD.format(record_id=note.link_root, n=count))
    linked = [i for c in query.where if isinstance(c, LinkCondition) for i in c.linked_to.ids]
    linked = list(dict.fromkeys(linked))[:policy.MAX_ZERO_GUARD_ROOTS]
    if not linked or clock.monotonic() >= deadline:
        return lines
    # Imported here: the hierarchy module is an extension, loaded through the registry.
    from app.modules.retrieval.record_query.inside import resolve_hierarchy

    roots: list[Row] = []
    with _costs_only_its_pointer():
        roots = await ctx.read_rows(linked)
    for root in roots:
        if clock.monotonic() >= deadline:
            break
        with _costs_only_its_pointer():
            links = [str(link["id"]) for link in root.get("links") or []]
            if len(links) >= LINKED_PER_ROW or (links and (await admit(graph_provider, context, links)).ids):
                continue
            if clock.monotonic() >= deadline:
                break
            try:
                resolution = await resolve_hierarchy([root], 1, ctx)
            except ConditionNotRunnable:
                continue
            if resolution.walk is None:
                continue
            if clock.monotonic() >= deadline:
                break
            spec = replace(resolution.walk, max_nodes=min(resolution.walk.max_nodes, walk_node_cap))
            sub = await _count_walk(graph_provider, context, spec, connector_ids, window=window, deadline=deadline)
            if sub is None:
                continue
            n, complete = len(sub.levels), not sub.approximate
            if n and not _shows_state(query):
                if clock.monotonic() >= deadline:
                    break
                # One window of rows at most, for a line of advice: past it the count is "at least".
                kept = counted(await ctx.read_rows(list(sub.levels)[:window]))
                n, complete = len(kept), complete and n <= window
            if n:
                lines.append(policy.LINKED_ZERO_GUARD.format(
                    record_id=root["_key"], n=policy.count_text(n, complete=complete)))
    logger.debug("record query id=%s zero guards: linked=%d lines=%d", query_id, len(linked), len(lines))
    return lines


async def _count_walk(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, spec: Walk, connector_ids: list[str], *,
    window: int, deadline: float,
) -> HierarchyWalk | None:
    """One walk run on its own, pruned at every record the user cannot open. None when reading it used the time up."""
    pushed = Pushdown(walk=PushedWalk(
        ids=list(spec.root_ids), link_relations=list(spec.link_relations), depth=spec.depth,
        record_types=sorted(spec.record_types), link_direction=spec.link_direction,
        root_children=spec.root_children, max_nodes=spec.max_nodes, containment=list(spec.relations),
    ))
    try:
        found = await graph_provider.get_record_query_candidates(
            context.org_id, connector_ids=connector_ids, pushdown=pushed, scan_cap=spec.max_nodes,
            timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
            within=candidate_filters(context.row_scopes),
        )
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    if clock.monotonic() >= deadline:
        return None
    return await _pruned(graph_provider, context, spec, found, connector_ids, window=window, deadline=deadline)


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
    """As ``resolve_people_and_outsiders``, the query alone."""
    resolved, _ = await resolve_people_and_outsiders(graph_provider, context, query, query_id=query_id)
    return resolved


async def resolve_people_and_outsiders(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, *, query_id: str = "",
    seconds: float = _OUTSIDERS_SECONDS,
) -> tuple[RecordQuery, list[str]]:
    """The resolved query, and the ids it was asked with that are no member's: a person
    only records name, or an id the org does not hold (out of date, or
    never valid). The two are one list so that a note built from it cannot
    tell the asker which ids exist.

    ``query`` with each person condition naming every node of the people
    its ids name (``person_identity``), and ``me`` as the user asking. Ids
    are resolved inside the user's org only; one the org does not hold stays
    as given and matches nothing, and so does one of somebody outside the org
    whom only records the user cannot read name (``_unseen_outsiders``). A person named as an entity is a person
    condition in any role, so it names every node of that person too, as
    ``find_records_by_entity`` does."""
    if not any(isinstance(c, PersonCondition) or _person_entity(c) for c in walk_conditions(query.where)):
        return query, []
    resolved = query.model_copy(deep=True)
    resolved.where = _person_entities_as_people(resolved.where)
    conditions = [c for c in walk_conditions(resolved.where) if isinstance(c, PersonCondition) and not c.asks_missing]
    if not conditions:
        return resolved, []
    if any(not c.person.ids for c in conditions):
        # The tool resolves names first: the engine never guesses who a name is.
        raise QueryNotRunnable("a person condition reached the engine without ids")

    def named(ids: list[str]) -> list[str]:
        return [context.user_key if i.strip().casefold() == SELF_ID else i for i in ids]

    asked = list(dict.fromkeys(i for c in conditions for i in named(c.person.ids)))
    # Whoever was asked for by name was found for this question on records the user can read: none of their ids is out of
    # date, and none has to be looked for there again.
    by_id = {i for c in conditions if c.person.name is None for i in named(c.person.ids)}
    try:
        people = await people_of(graph_provider, context.org_id, asked)
        unseen = await _unseen_outsiders(graph_provider, context, people, by_id, seconds)
    except IdsUndecided:
        raise
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    if sum(len(person.nodes) for person in people) >= MAX_PERSON_NODES:
        # The lookup stops at the limit, so a person's other accounts may be missing: refuse rather than count short.
        logger.debug("record query id=%s people: node limit reached asked=%d", query_id, len(asked))
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG)
    mates = {i: person.ids for person in people for i in person.ids if i not in unseen}
    # An id names a member when it is one's account. That a member has the address of the outsider it names is told by no
    # record.
    members = {i for person in people for collection, i in person.nodes if collection == CollectionNames.USERS.value}
    outsiders = [i for i in asked if i in by_id and i != context.user_key and i not in members]
    for cond in conditions:
        ids = named(cond.person.ids)
        cond.person.ids = list(dict.fromkeys([*ids, *(m for i in ids for m in mates.get(i, ()))]))
    logger.debug(
        "record query id=%s people resolved: conditions=%d asked=%d people=%d nodes=%d",
        query_id, len(conditions), len(asked), len(people), len(mates),
    )
    return resolved, outsiders


async def _unseen_outsiders(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, people: list[Person], asked: set[str], seconds: float,
) -> set[str]:
    """Of the asked ids, those of people outside the org who share their address with others and whom only records the user
    cannot read name. Such an id stands for nobody else, or it would tell whose address those records hold: it reads as an id
    that names nothing. Raises ``IdsUndecided`` when ``seconds`` were too few to find that out."""
    users, outside = CollectionNames.USERS.value, CollectionNames.PEOPLE.value
    shared = [i for person in people if len(person.nodes) > 1 for collection, i in person.nodes
              if collection == outside and i in asked and (users, i) not in person.nodes]
    if not shared:
        return set()
    seen, complete = await readable_people(graph_provider, context, [[(outside, i)] for i in shared], edge_types=PERSON_EDGES,
                                           deadline_seconds=seconds)
    unseen = [i for i, readable in zip(shared, seen, strict=True) if not readable]
    if not complete:
        raise IdsUndecided(unseen)
    return set(unseen)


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
    binding: attr.AttributeBinding | None = None, group_key_cap: int = policy.MAX_GROUP_KEYS,
    stop: SortKey | None = None, resume: SortKey | None = None, not_exact: Sequence[str] = (),
    stopped: bool = False, every_described_value: bool = False,
) -> RecordQueryResult:
    found = tally(query, admitted, keep_not_classified=MAX_TO_CLASSIFY)
    matched = found.matched
    value, missing = aggregate_value(query, matched) if query.aggregate.op != "count" else (float(len(matched)), 0)
    added = registry().aggregates.get(query.aggregate.op)
    shown, start, next_cursor, page_stopped = page(
        matched, sort=query.sort, cursor=query.cursor, limit=query.limit, value_of=field_value, stop=stop,
        resume=resume,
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
    to_group = _grouped_rows(query, matched, binding)
    grouped = bounded_groups(query, to_group, key_cap=group_key_cap, app_names=app_names)
    if STATE_CATEGORY in query.describe and not grouped_by_state_category:
        # A grouping by state category lists these as its unassigned groups already.
        no_state_category.update(raw_status(r) for r in matched if is_work_item(r) and state_category(r) is None)
    return RecordQueryResult(
        total=len(matched), approximate=approximate, value=value, value_missing=missing,
        extension_value=added.compute(query, matched, grouped=False) if added is not None else None,
        groups=grouped.shown, groups_capped=grouped.capped, other_groups=grouped.beyond,
        # A record the conditions could not judge may match, in a group of its own, and so may one a stopped scan did
        # not reach: ``approximate`` leaves that out when the scan stopped before any record the user can read.
        other_groups_at_least=query.group_by is not None and (
            grouped.capped or approximate or stopped or bool(not_exact) or bool(found.unknown)
            or any(may_be_in_another_group(query, r) for r in matched)),
        other=other_group(query, to_group, grouped.shown) if _reconciles(query) else None,
        unassigned=unassigned(query, to_group), not_exact=list(not_exact),
        unknown=dict(found.unknown), unjudged=found.unjudged, lacking=dict(found.lacking),
        never_carried=dict(sorted(found.never_carried.items())), included_without_value=dict(found.included),
        described=_described(query, matched, top=None if every_described_value else MAX_DESCRIBED_VALUES),
        by_container=_by_container(query, matched), words_without_match=_words_without_match(query.where, matched),
        finished=_finished(query, matched), roles=_roles(query, matched),
        no_state_category=dict(no_state_category.most_common()),
        no_state_category_unjudged=sum(found.no_state_category.values()),
        rows=[row_view(r, app_names) for r in shown], offset=start, next_cursor=next_cursor, page_stopped=page_stopped,
        not_classified=[_first_use_doc(r) for r in list(waiting.values())[:MAX_TO_CLASSIFY]],
        matched_rows=list(matched) if query.text is not None else [],
        matched_ids=frozenset(str(r["_key"]) for r in matched),
        matched_virtual_ids=frozenset(str(r["virtualRecordId"]) for r in matched if r.get("virtualRecordId")),
        attribute_summaries={k: attr.summarize(k, matched, definition=_definition(binding, k))
                             for k in query.describe if is_attribute_key(k)},
        named=dict(Counter(k for r in admitted for k in r.get(attr.NAMED) or ())),
        includes_extracted=_counts_extracted(query, binding, matched),
        text_pending=len(unsearchable) - never - unstated, text_never=never, text_unstated=unstated,
        no_searchable_text=len(unsearchable),
    )


def _definition(binding: attr.AttributeBinding | None, key: str) -> AttributeDefinition | None:
    return binding.definitions.get(key) if binding is not None else None


def _grouped_rows(query: RecordQuery, matched: list[Row], binding: attr.AttributeBinding | None) -> list[Row]:
    """The rows a grouping counts: by an enum key, its values as shown, so a group is an option's label, never its
    stored id, and two values shown alike are one group that counts a record once."""
    by = query.group_by
    d = _definition(binding, str(by.field)) if by is not None and is_attribute_key(by.field) else None
    if d is None or d.type is not AttributeType.ENUM:
        return matched
    return attr.with_shown_values(matched, d.key, d)


def _reconciles(query: RecordQuery) -> bool:
    """Groupings whose answer adds an other group, so its parts add up to the total: a grouping by parent, and the
    latest months, whose other group is the older ones."""
    by = query.group_by
    return query.latest_months or (
        by is not None and by.field is not None and not is_attribute_key(by.field)
        and field_spec(by.field).store is Store.PARENT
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


def _by_container(query: RecordQuery, matched: list[Row]) -> dict[str, int]:
    if not query.per_container:
        return {}
    return dict(Counter(str(r["recordGroupId"]) for r in matched if r.get("recordGroupId")))


_WORK_STATE_FIELDS = frozenset({STATE_CATEGORY, "status", "source_status", "resolved"})
_FINISHED = frozenset({StateCategory.DONE.value, StateCategory.CANCELLED.value})


def _finished(query: RecordQuery, matched: list[Row]) -> int:
    """How many matches are finished, for a question on due dates that are over: "overdue" is what is not done yet to most
    people, and the date alone does not say it. None are counted for a question that names a state of the work itself."""
    fields = [c for c in walk_conditions(query.where) if isinstance(c, FieldCondition)]
    if any(c.field in _WORK_STATE_FIELDS for c in fields) or not any(c.field == "due" and c.is_over for c in fields):
        return 0
    return sum(state_category(row) in _FINISHED for row in matched)


def _roles(query: RecordQuery, matched: list[Row]) -> list[str]:
    if query.group_by is None or not query.group_by.by_person:
        return []
    held = {ROLE_OF_EDGE.get(p["role"]) for row in matched for p in row.get("people") or []}
    return [role for role in ROLE_EDGES if role in held]


def _words_without_match(conditions: Iterable[Condition], matched: list[Row]) -> dict[str, list[str]]:
    """Of the words a query offers as alternatives, those no match holds: one of them may be misspelt, and the total does not
    show it. A match whose value is not known may hold any of them. A condition under a not asks for records without its words,
    so it tells nothing here."""
    out: dict[str, list[str]] = {}
    for cond in conditions if matched else ():
        if isinstance(cond, AllOf | AnyOf):
            for name, words in _words_without_match(cond.all_of if isinstance(cond, AllOf) else cond.any_of, matched).items():
                out.setdefault(name, []).extend(words)
        elif isinstance(cond, FieldCondition) and not cond.attribute and cond.in_ and cond.field not in ("container", "parent"):
            for word in cond.in_ or ():
                if word in cond.read_as or word in cond.read_as.values():
                    continue
                one = cond.model_copy(update={"in_": [word]})
                if all(evaluate(one, row).value is False for row in matched):
                    out.setdefault(cond.field, []).append(word)
    return {name: list(dict.fromkeys(words)) for name, words in out.items()}


def _described(query: RecordQuery, matched: list[Row], *, top: int | None = MAX_DESCRIBED_VALUES) -> dict[str, list[Group]]:
    out: dict[str, list[Group]] = {}
    for name in query.describe:
        if name not in FIELDS or FIELDS[name].store is Store.PARENT:
            # An attribute (summarised apart, ``attribute_summaries``), a lookup the caller answers, or the hierarchy,
            # which the answer explains how to ask for.
            continue
        counts: Counter[str] = Counter()
        for row in matched:
            value = field_value(row, name)
            if isinstance(value, list):
                counts.update(set(value))
            elif value is not None:
                counts[str(value)] += 1
        out[name] = [Group(key=k, label=k, count=n) for k, n in counts.most_common(top)]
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
        # Bound attribute keys' stored values (an enum's option id); the tool shows keys and options by label.
        "attributes": dict(row.get(attr.VALUES) or {}) or None,
        "people": {k: sorted(set(v)) for k, v in sorted(people.items())} or None,
        "organizations": sorted({o.get("name") or o["id"] for o in row.get("organizations") or []}) or None,
        # No URL: a row is cited by record_id, and a link the source hides must never show.
        "record_id": row.get("_key"),
        **({"indexed": has_searchable_text(row), "indexing_status": row.get("indexingStatus")}
           if "indexingStatus" in row else {}),
    }
    return {k: v for k, v in view.items() if v not in (None, "", [], {})}


__all__ = [
    "DEADLINE_SECONDS", "MAX_TO_CLASSIFY", "SCAN_CAP", "SELF_ID", "TOO_BROAD_MENTION_MSG", "WINDOW",
    "HierarchyWalk", "IdsUndecided", "ParentAdmission", "QueryNotRunnable", "is_archived", "leaves_out_archived", "prune_walk", "readable_records", "split_archived", "resolve_extensions", "resolve_mentions", "resolve_people",
    "row_view", "run_record_query",
]
