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
import functools
import logging
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ParamSpec

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.chat_authors import (
    CHAT_AUTHORS_VERSION,
    writes_chat_authors,
)
from app.connectors.core.base.data_processor.commenters import (
    COMMENTERS_BACKFILL_VERSION,
    comment_record_types,
    writes_commenters,
)
from app.connectors.core.base.data_processor.partial_marks import PARTIAL_MARK_OF
from app.connectors.core.base.data_processor.record_people import (
    MULTI_AUTHOR_SOURCES,
    PARTIAL_ROLE_NOTES,
    PARTIAL_ROLE_WRITERS,
)
from app.models.content_state import ContentState
from app.models.entities import RecordType
from app.models.page_labels import (
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
    fresh_read_at,
    labels_fresh_after,
    labels_read_since,
)
from app.modules.attributes.canonical import Case, keyword_set
from app.modules.attributes.definition import (
    ANY_SOURCE,
    AttributeDefinition,
    AttributeType,
)
from app.modules.retrieval import carried_fields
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
from app.modules.retrieval.record_fields import (
    FIELDS,
    ROLE_EDGES,
    FieldKind,
    Store,
    older_no_value_form,
    role_edges,
)
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query import attribute_refs, policy
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.evaluate import (
    COMMENTER,
    CONTENT_STATE,
    NOT_CLASSIFIED,
    PAGE_ROW_SECTION,
    ROLE_CARRIERS,
    ROLE_OF_EDGE,
    ROLES_HELD,
    STATE_CATEGORY,
    Tally,
    aggregate_value,
    bounded_groups,
    described_values,
    edge_may_be_untold,
    evaluate,
    field_value,
    is_work_item,
    may_be_in_another_group,
    other_group,
    raw_status,
    record_type,
    settle,
    state_category,
    stored_value,
    tally,
    unassigned,
    without_group,
)
from app.modules.retrieval.record_query.extensions import (
    MAX_WALK_NODES,
    ConditionNotRunnable,
    Resolution,
    ResolveContext,
    WalkSummary,
    registry,
)
from app.modules.retrieval.record_query.folded import (
    AskedRow,
    NotAsked,
    folds,
    log_not_asked,
    row_fields,
)
from app.modules.retrieval.record_query.membership import (
    DeclarationReader,
    no_declarations,
)
from app.modules.retrieval.record_query.model import (
    BUILTIN_AGGREGATES,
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
from app.modules.retrieval.record_query.paging import (
    candidate_key,
    decode_cursor,
    in_order,
    page,
)
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedWalk,
    pruned_keys,
    pushdown,
)
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.modules.retrieval.record_query.role_carriers import known_role_carriers
from app.modules.retrieval.selection_scope import candidate_filters
from app.services.graph_db.common.record_query_rows import (
    LINKED_PER_ROW,
    classification_pending,
    has_searchable_text,
    never_has_text,
    page_label_prune_for,
)
from app.services.graph_db.common.record_query_rows import (
    matches_nothing as matches_nothing_pushed,
)
from app.utils import clock
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from app.utils.time_conversion import utc_day

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.evaluate import Row
    from app.modules.retrieval.record_query.extensions import Walk
    from app.modules.retrieval.record_query.folded import RowFields
    from app.modules.retrieval.record_query.paging import SortKey
    from app.services.graph_db.common.record_query_rows import (
        CandidateKey,
        RecordCandidates,
        WalkEdge,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)
P = ParamSpec("P")

# Admitted records one query counts before its total is reported as approximate.
SCAN_CAP = 20_000
# A capped scan is read again with the candidate cap times this, up to the ceiling times ``scan_cap``.
RESCAN_GROWTH = 4
CANDIDATE_CEILING_FACTOR = 16
WINDOW = 500
DEADLINE_SECONDS = 20.0
# How long a read before the scan waits: which roles a question's connectors write (``role_carriers``), and whether a
# chat connector's older records name their authors yet (``get_chat_author_stamps``).
ROLE_CHECK_WAIT_SECONDS = 2.0
_SERVER_GRACE_SECONDS = 2.0
#: The least time naming the people and records an answer counts gets after the scan, which may end at the deadline.
NAMING_FLOOR_SECONDS = 5.0
# A person id that names the user asking.
SELF_ID = "me"
# Names no node: a node key never holds a space. A person condition whose name matched no one carries it, so it
# matches nothing while the conditions around it are still evaluated.
NO_PERSON_ID = "no person"
# The commenter probe (``marked_readable``): candidates read per scan at first, how much a capped scan grows,
# and the most it reads before it gives up and the answer keeps its line.
PROBE_SCAN_CAP = 500
PROBE_CANDIDATE_CEILING = 8_000
# The most the probe may take, and at most a quarter of what is left of the query's own time: it only decides a note, so
# it never takes the time the answer's own scan needs. Past it the answer keeps its line.
PROBE_WAIT_SECONDS = 2.0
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


def _without_apps(query: RecordQuery, context: EntityAccessContext) -> tuple[RecordQuery, set[str] | None]:
    """``query`` without the container conditions that name whole apps of the asker, and the apps that meet them all (None without
    one). A record names its group, never its app, and an upload into a knowledge base names no group: asked of the store, such
    a condition matched nothing. The apps narrow the connectors read instead."""
    kept: list[Condition] = []
    apps: set[str] | None = None
    for cond in query.where:
        named = set(cond.in_ or ()) if isinstance(cond, FieldCondition) and cond.field == "container" else set()
        if not named & context.app_ids:
            kept.append(cond)
        elif named <= context.app_ids:
            apps = named if apps is None else apps & named
        else:
            raise QueryNotRunnable(policy.SOURCES_AMONG_CONTAINERS)
    return (query if apps is None else query.model_copy(update={"where": kept})), apps


async def _with_named_containers(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
) -> EntityAccessContext:
    """``context`` for ``query`` when it reads apps record by record: with the containers the query names among those the
    asker reaches, or without these apps when one it names is not theirs to open: a count of the records "in X" would
    otherwise tell that X is there and holds them. No answer shows the container of a record."""
    if not context.reads_by_record:
        return context
    named = {i for c in walk_conditions(query.where) for i in _containers_named(c)}
    places = {i for i in named if i not in context.app_ids or context.never_named(i)}
    if any(context.never_named(i) for i in places):
        return context.without_by_record()
    readable = await admitted_node_ids(graph_provider, context, places)
    if not places <= readable:
        return context.without_by_record()
    return replace(context, record_group_ids=context.record_group_ids | readable)


def _containers_named(cond: Condition) -> Iterable[str]:
    if isinstance(cond, FieldCondition) and cond.field == "container":
        return cond.in_ or ()
    return (cond.entity.id,) if isinstance(cond, EntityCondition) and cond.entity.type == RECORD_GROUP_ENTITY_TYPE else ()


def _leaves_out(context: EntityAccessContext, *narrowed_to: Iterable[str] | None) -> bool:
    """Whether a source of records the asker may be able to open is not read, of those each of ``narrowed_to`` has (None:
    it narrows nothing)."""
    unread = set() if context.reads_by_record else set(context.by_record_app_ids)
    for apps in narrowed_to:
        if apps is not None:
            unread &= set(apps)
    return context.left_out or bool(unread)


def _saying_left_out(result: RecordQueryResult) -> RecordQueryResult:
    result.sources_left_out, result.rest_checked, result.checked_all = True, result.checked_all, False
    bound = policy.NO_LOWER_BOUND.isdisjoint(result.not_exact)
    result.not_exact.append(policy.SOURCES_LEFT_OUT if bound else policy.SOURCES_LEFT_OUT_NO_BOUND)
    return result


def _not_applicable_uncounted(query: RecordQuery, pushed: Pushdown, binding: attr.AttributeBinding | None) -> list[str]:
    """The bound keys a condition names whose records left out as not applicable cannot all be counted: after any
    attribute prune (``pushdown.pruned_keys``) the store skipped records without the pruned key, and a record outside
    one key is often outside another too (a Jira file holds none of them), so every key's count is short, not just the
    pruned one's. Empty when nothing was pruned."""
    if binding is None or not pruned_keys(pushed):
        return []
    named = {c.field for c in walk_conditions(query.where) if isinstance(c, FieldCondition) and c.attribute}
    return sorted(k for k in named if k in binding.definitions)


def _attribute_connectors(query: RecordQuery, binding: attr.AttributeBinding | None) -> set[str] | None:
    """The connectors a top-level attribute condition that must hold leaves: only records of the key's connector can
    hold its value or lack it, so a ``missing`` condition narrows too. None when no such condition narrows (none, or a
    key every source carries). A negated, ``any_of`` or grouping use reads every connector; the evaluator leaves the
    other connectors' records out of the key (``attr.NOT_APPLICABLE``)."""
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


def _else_record_by_record(run: Callable[P, Awaitable[RecordQueryResult]]) -> Callable[P, Awaitable[RecordQueryResult]]:
    """``run``, and once more without ``folded``, in the time that is left, when judging a combination met a value the store was not
    asked for. The answer is then slow and right, where a value read as "none" would be wrong. A line at WARNING says so, with the
    name of the value alone; where the caller lets no line be written, the result holds the name (``not_asked``)."""
    @functools.wraps(run)
    async def either(*args: P.args, **kw: P.kwargs) -> RecordQueryResult:
        started = clock.monotonic()
        try:
            return await run(*args, **kw)
        except NotAsked as exc:
            name = exc.name
        left = float(kw.get("deadline_seconds", DEADLINE_SECONDS)) - (clock.monotonic() - started)  # type: ignore[arg-type]
        told = kw.get("closing_line", True)
        if told:
            log_not_asked(logger, name, query_id=kw.get("correlation_id"))
        again: dict[str, Any] = {**kw, "folded": False, "deadline_seconds": max(0.0, left)}
        result = await run(*args, **again)  # type: ignore[arg-type]
        result.not_asked = None if told else name
        return result
    return either


def _labels_condition(query: RecordQuery) -> bool:
    return any(isinstance(c, FieldCondition) and c.field == "labels" for c in walk_conditions(query.where))


def _names_labels(query: RecordQuery) -> bool:
    return _labels_condition(query) or _shows_labels(query)


def _shows_labels(query: RecordQuery) -> bool:
    """Whether the answer shows the matched records' labels: grouped by them, or described."""
    return (query.group_by is not None and query.group_by.field == "labels") or "labels" in query.describe


def page_labels_read_note(query: RecordQuery, rows: Iterable[Row], pushed: Pushdown | None = None) -> str | None:
    """``policy.PAGE_LABELS_READ_SINCE`` when the query names ``labels``, else None.

    When the query's pushdown (``pushed``, else ``pushdown(query)``) lets the store drop pages by their labels
    (``page_label_prune_for``), the answer rests on pages it never sees,
    read at any time within the bound, and some may be records the asker cannot open: the day is the bound itself
    (``labels_fresh_after``), said even when every page was dropped, never the oldest read among those. Otherwise every
    page the answer rests on was admitted: the day is the oldest read among the lists it took as exact, and None when it
    took none (a stale or unstamped list is not taken: it is not known)."""
    if not _names_labels(query):
        return None
    if page_label_prune_for(pushdown(query) if pushed is None else pushed) is not None:
        return policy.PAGE_LABELS_READ_SINCE.format(day=utc_day(labels_fresh_after()))
    stamps = [stamp for row in rows if carried_fields.reads_page_labels(row)
              and isinstance((row.get(PAGE_ROW_SECTION) or {}).get(PAGE_LABELS_PROPERTY), list)
              and (stamp := fresh_read_at((row.get(PAGE_ROW_SECTION) or {}).get(PAGE_LABELS_READ_AT_PROPERTY))) is not None]
    if not stamps:
        return None
    return policy.PAGE_LABELS_READ_SINCE.format(day=utc_day(min(stamps)))


def page_labels_not_known_note(query: RecordQuery, rows: Iterable[Row]) -> str | None:
    """``policy.PAGE_LABELS_NOT_KNOWN`` for the pages whose list the answer could not take (older than
    ``PAGE_LABELS_FRESH_MS`` or never stamped) and that are not known for it: the labels condition left them undecided,
    or a grouping by labels puts them under unknown (or a description of labels shows none of theirs). A page another
    condition rules out is a miss, not counted. None when
    the query does not name labels or no such page was read."""
    in_where = _labels_condition(query)
    grouped = _shows_labels(query)
    if not (in_where or grouped):
        return None
    count = 0
    for row in rows:
        if not carried_fields.reads_page_labels(row):
            continue
        page = row.get(PAGE_ROW_SECTION) or {}
        if isinstance(page.get(PAGE_LABELS_PROPERTY), list) and fresh_read_at(page.get(PAGE_LABELS_READ_AT_PROPERTY)) is not None:
            continue
        verdict = settle(query.where, row)
        if (in_where and verdict.value is None and "labels" in verdict.unknown_fields) or (
                grouped and verdict.value is True):
            count += getattr(row, "times", 1)
    return policy.PAGE_LABELS_NOT_KNOWN.format(count=count) if count else None


@_else_record_by_record
async def _run_record_query(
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
    closing_line: bool = True,
    rows_in_order: int = 0,
    folded: bool = False,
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
    as evidence and says none of its notes. ``closing_line`` False leaves out the log line that says how much was read and
    how long it took: for a caller whose answer must tell neither, in a log either.
    ``rows_in_order``: how many of the matches the result hands on beyond its page, as decided for this asker in this
    query (``RecordQueryResult.in_order``).
    ``folded``: the caller needs the numbers and not the records. Where the query allows it (``folded.folds``) the store
    then says each combination of the deciding values once with its count, and the result names no record: its
    ``matched_ids`` and ``told_ids`` are None. The cap is then kept to the window: a stopped count may be up to a window above it.
    When a value turns out to be missing from what was asked of the store, the question is read record by record after all
    (``_else_record_by_record``), and the result names its records.

    ``apps``, when given, narrows the connectors read to those of them in scope.
    ``user_id`` (the asking user's ``userId``) counts a mention too broad across
    the org within the records that user can read. ``people_and_companies`` is the
    request's policy: without it a row carries no person or organisation."""
    qid = correlation_id or uuid.uuid4().hex[:12]
    of_rows = _tells_of_rows_alone(query)
    query.anchor_time(anchor or TimeAnchor.current())
    context = await _with_named_containers(graph_provider, context, query)
    query, apps_read = _without_apps(query, context)
    connector_ids = _connector_ids(context, query)
    if apps is not None:
        apps_read = set(apps) if apps_read is None else apps_read & set(apps)
    if apps_read is not None:
        connector_ids = [c for c in connector_ids if c in apps_read]
    if (holding := _attribute_connectors(query, attributes)) is not None:
        connector_ids = [c for c in connector_ids if c in holding]
    left_out = _leaves_out(context, apps_read, holding)
    if attributes is not None and attributes.definitions:
        path, reason = attr.route(attributes)
        log_event(logger, "record_query.attributes.route", level=logging.DEBUG, query_id=qid, route=path.value,
                  reason=reason.value, keys=len(attributes.definitions))
    if not connector_ids:
        logger.debug("record query %s: no connector in scope", qid)
        nothing = RecordQueryResult(total=0, resolved_query=query, checked_all=True,
                                    told_ids=frozenset() if of_rows else None)
        return _saying_left_out(nothing) if left_out else nothing
    query, outsiders = await resolve_people_and_outsiders(graph_provider, context, query, query_id=qid)
    query = await resolve_links(graph_provider, context, query)
    query = await resolve_mentions(
        graph_provider, context, query, connector_ids, scan_cap=scan_cap, query_id=qid, user_id=user_id,
    )
    if _names_no_readable_link(query):
        # As a link to a record that does not exist: one the user cannot read matches nothing. A source read one by one and not
        # read here changes nothing of it, since the check decided each link there too; what no list reaches may.
        nothing = RecordQueryResult(total=0, resolved_query=query, connector_ids=context.listed_by_name(connector_ids), checked_all=True)
        return _saying_left_out(nothing) if context.left_out else nothing
    started = clock.monotonic()
    deadline = started + deadline_seconds
    query = _parents_as_walks(query)
    query = await resolve_extensions(graph_provider, context, query, query_id=qid, timeout_seconds=deadline_seconds,
                                     declarations=declarations, walk_node_cap=walk_node_cap, apps=apps_read)
    try:
        async with asyncio.timeout(max(0.0, deadline - clock.monotonic())):
            refs = await attribute_refs.resolve(graph_provider, context, query, attributes, query_id=qid)
    except attribute_refs.TooManyPeople:
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG) from None
    except TimeoutError as exc:
        raise EntityAccessError("Record query failed") from exc
    query = refs.query
    pushed = pushdown(query, attributes, holders_only=holders_only)
    parents = ParentAdmission(graph_provider, context, window) if (pushed.get("facts") or {}).get("parents") else None
    # Out of the query's own time, and at most a part of it.
    carriers = await _role_carriers(graph_provider, context, query, connector_ids,
                                    wait_seconds=min(ROLE_CHECK_WAIT_SECONDS, (deadline - clock.monotonic()) / 4))
    commenters_note = await _commenters_not_all_read(graph_provider, context, query, connector_ids, deadline=deadline,
                                                     query_id=qid)
    # Read before the scan: like the role check, out of the query's own time.
    chat_authors_note = await _chat_authors_not_all_read(
        graph_provider, context, query, connector_ids,
        wait_seconds=min(ROLE_CHECK_WAIT_SECONDS, (deadline - clock.monotonic()) / 4), deadline=deadline, query_id=qid)
    app_messages_note = _app_messages_not_indexed(context, query, connector_ids)
    logger.debug("record query %s: scan start org=%s connectors=%d keys=%s", qid, context.org_id,
                 len(connector_ids), sorted(pushed))
    by_combination = folded and not rows_in_order and attributes is None and folds(query)
    asked = row_fields(query, people_known=people_and_companies) if by_combination else None
    combinations: list[AskedRow] = []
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
            if asked is not None:
                counted = await _counted(graph_provider, context, proof, pushed, asked, deadline) if proof.ids else []
                combinations += counted
                admitted_count += sum(row.times for row in counted)
                decided.update((k.id, None) for k in keys)  # sent once: a rescan leaves it out
                if admitted_count >= scan_cap:
                    break
                continue
            try:
                rows = await graph_provider.get_record_query_rows(
                    context.org_id, admitted=proof, pushdown=pushed,
                    timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
                ) if proof.ids else []
            except Exception as exc:
                logger.debug("record query %s: rows failed at window %d", qid, start // window)
                raise EntityAccessError("Record query failed") from exc
            if parents is not None:
                await parents.settle(rows)
            by_id = {str(r.get("_key")): r for r in rows}
            for k in keys:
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
    if asked is not None:
        admitted_rows, over = combinations, admitted_count > scan_cap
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
    unchecked = _roles_unchecked(query, admitted_rows, carriers)
    # Naming runs after a scan that may have used the whole deadline: it gets at least its own floor, and a count it
    # cannot name in time fails, since an unnamed value would be counted and shown apart from the person it names.
    naming_deadline = max(deadline, clock.monotonic() + NAMING_FLOOR_SECONDS)
    # Identities are read over the matches alone: values of records the conditions reject would take their room.
    found_rows = tally(query, admitted_rows, keep_not_classified=MAX_TO_CLASSIFY)
    try:
        async with asyncio.timeout(max(0.0, naming_deadline - clock.monotonic())):
            identities = await attribute_refs.identities(graph_provider, context, query, attributes, found_rows.matched)
    except attribute_refs.TooManyPeople:
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG) from None
    except TimeoutError as exc:
        raise EntityAccessError("Record query failed") from exc
    result = _result(query, admitted_rows, found=found_rows, approximate=stopped is not None and seen_any, app_names=context.app_names,
                     binding=attributes, group_key_cap=group_key_cap, stop=stop, resume=resume, identities=identities.values,
                     not_exact=[*_qualifiers(query, walk), *([policy.ROLES_STILL_CHECKED] if unchecked else []), *commenters_note,
                                *([policy.PEOPLE_COUNTED_APART] if identities.cut else []),
                                *_partly_written_roles(context, query, connector_ids), *chat_authors_note,
                                *app_messages_note],
                     stopped=stopped is not None, rows_in_order=rows_in_order, named=asked is None)
    try:
        async with asyncio.timeout(max(0.0, naming_deadline - clock.monotonic())):
            await attribute_refs.name_result(graph_provider, context, query, attributes, result)
    except attribute_refs.TooManyPeople:
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG) from None
    except TimeoutError as exc:
        raise EntityAccessError("Record query failed") from exc
    result.roles_unchecked = dict(unchecked)
    result.not_applicable_uncounted = _not_applicable_uncounted(query, pushed, attributes)
    if not result.total and not result.not_exact and not ROLE_EDGES.keys().isdisjoint(result.unknown):
        result.not_exact.append(policy.ROLES_NOT_JUDGED)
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
    if left_out:
        _saying_left_out(result)
        result.other_groups_at_least = query.group_by is not None
    result.connector_ids, result.resolved_query = context.listed_by_name(connector_ids), query
    _count_where(query, admitted_rows, result.matched_ids)
    result.notes = [*_notes(query, walk, approximate=result.approximate), *refs.notes]
    if read_since := page_labels_read_note(query, admitted_rows, pushed):
        result.notes.append(read_since)
    if not_known := page_labels_not_known_note(query, admitted_rows):
        result.notes.append(not_known)
    archived_matched = tally(query, archived).matched
    result.told_ids = _told(result, archived_matched) if of_rows else None
    if archived_matched:
        result.archived_not_counted = len(archived_matched)
        result.notes.append(policy.archived_not_counted(
            [str(r.get("recordType") or "") for r in archived_matched],
            None if result.approximate or left_out else len(archived_matched),
        ))
    if parents is not None:
        await parents.name_groups(result, query, deadline=deadline)
    # A pointer says that there are none of one thing and some of another, which is not known of what was not read.
    if pointers and not result.total and not result.approximate and not left_out:
        said = len(result.notes)
        result.notes += [policy.PERSON_NOT_MEMBER_ZERO.format(person_id=i) for i in outsiders[:policy.MAX_ZERO_GUARD_ROOTS]]
        result.notes += await _zero_guards(graph_provider, context, query, walk, connector_ids,
                                           window=window, walk_node_cap=walk_node_cap, deadline=deadline,
                                           declarations=declarations, query_id=qid, apps=apps_read)
        if len(result.notes) > said:
            result.told_ids = None
    if closing_line:
        logger.info(
            "record query %s org=%s scans=%d scanned=%d admitted=%d total=%d approximate=%s stopped=%s "
            "not_classified=%d ms=%d",
            qid, context.org_id, scans, len(found.keys), sum(getattr(r, "times", 1) for r in admitted_rows), result.total, result.approximate,
            result.stopped, result.unknown.get(NOT_CLASSIFIED, 0), (clock.monotonic() - started) * 1000,
        )
    return result


# What withholds "exact" without telling of a record that is not named: one speaks of a source in scope, the others of
# records the answer counts as undecided.
_NOT_EXACT_OF_NO_OTHER = frozenset({policy.COMMENTERS_NOT_ALL_READ, policy.ROLES_STILL_CHECKED, policy.ROLES_NOT_JUDGED})


@functools.wraps(_run_record_query)
async def run_record_query(*args: Any, **kwargs: Any) -> RecordQueryResult:  # noqa: ANN401
    # One freshness bound for a page's labels for the whole query, so its evaluation, its store prune and its note
    # read the same one (``page_labels.labels_read_since``).
    with labels_read_since():
        return await _run_record_query(*args, **kwargs)


def _tells_of_rows_alone(query: RecordQuery) -> bool:
    """Whether everything ``query`` asks for is read on the records it counts. Not so for a link, a parent, a walk, a
    mention, an organisation, an attribute and whatever an extension adds: their lines name or count others. What is not
    listed here counts as telling of more, so a new kind does until someone says what it rests on."""
    by = query.group_by
    conditions = walk_conditions(query.where)
    return (
        all(isinstance(c, (FieldCondition, PersonCondition, EntityCondition, AllOf, AnyOf, Not)) for c in conditions)
        and not (query.attribute_keys or query.attribute_lookups or query.reads_parents)
        and query.aggregate.op in BUILTIN_AGGREGATES
        and not (by is not None and by.organization)
    )


def _told(result: RecordQueryResult, archived: list[Row]) -> frozenset[str] | None:
    """``RecordQueryResult.told_ids`` of a query that ``_tells_of_rows_alone``: known only for a count that reached its
    end and says nothing beside its figures but what ``_NOT_EXACT_OF_NO_OTHER`` holds."""
    if (not result.checked_all or result.approximate or result.notes or result.told_ids is None
            or not _NOT_EXACT_OF_NO_OTHER.issuperset(result.not_exact)):
        return None
    return result.told_ids.union(str(r["_key"]) for r in archived)


async def _counted(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, admitted: AdmittedIds, pushed: Pushdown,
    asked: RowFields, deadline: float,
) -> list[AskedRow]:
    """The combinations the admitted records make."""
    try:
        found = await graph_provider.count_record_query_rows(
            context.org_id, admitted=admitted, pushdown=pushed, fields=asked,
            timeout_seconds=max(0.0, deadline - clock.monotonic()) + _SERVER_GRACE_SECONDS,
        )
        rows = [asked.asked_row(row, times) for row, times in found]
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    if sum(row.times for row in rows) > len(admitted.ids):
        raise EntityAccessError("Record query failed: a store counted a record twice")
    return rows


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
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, connector_ids: list[str],
    *, wait_seconds: float,
) -> Mapping[str, frozenset[str]] | None:
    """For a query that asks whether anyone holds a role: the record types each connector writes each role for
    (``role_carriers``); None when the query asks no such thing. A connector whose set is not known after ``wait_seconds``
    decides nothing, so its records are unknown for the condition. The commenter role alone reads none and waits for none:
    they never decide it."""
    asked = {c.person.role for c in walk_conditions(query.where) if isinstance(c, PersonCondition) and c.asks_missing}
    if not asked - {COMMENTER}:
        return None
    return await known_role_carriers(graph_provider, context.org_id, connector_ids, wait_seconds=wait_seconds)


def _roles_unchecked(
    query: RecordQuery, rows: list[Row], carriers: Mapping[str, frozenset[str]] | None,
) -> Counter[str]:
    """How many of the records the user can open are undecided because the roles of their connector are not known yet
    (``_role_carriers``), by role. Not for the commenter role: its carriers never decide it, so asking again would not
    help, and ``_commenters_not_all_read`` speaks for it. Nor where a missing edge never says nobody holds the role
    (``edge_may_be_untold``: a chat record's author): that record stays unknown after the check too."""
    waiting: Counter[str] = Counter()
    if carriers is not None:
        for row in rows:
            if ROLE_CARRIERS not in row:
                roles = settle(query.where, row).unknown_fields & (ROLE_EDGES.keys() - {COMMENTER})
                waiting.update(role for role in roles if not edge_may_be_untold(row, role_edges(role)))
    return waiting


def _partly_written_roles(context: EntityAccessContext, query: RecordQuery, connector_ids: list[str]) -> list[str]:
    """The fixed line of each source in scope that tells a role on some records only (``PARTIAL_ROLE_WRITERS``), for a
    question that names a person in that role: a record of such a source with no edge may be that person's, so the total
    is not exact. Its rows are not unknown: nothing on them says which ones the source did not tell."""
    asked = {edge for cond in walk_conditions(query.where)
             if isinstance(cond, PersonCondition) and not cond.asks_missing and cond.person.role is not None
             for edge in role_edges(cond.person.role)}
    if not asked:
        return []
    # The sources and record types every record must have, as the scan applies them: the top-level conditions. One
    # under any_of or not narrows nothing here, so its line stays.
    pushed = pushdown(query)
    sources, kinds = pushed.get("sources"), pushed.get("record_types")
    in_scope = {context.app_types.get(app) for app in connector_ids}
    partial = {connector for connector, kind, edge in PARTIAL_ROLE_WRITERS
               if edge.value in asked and connector in in_scope and _admits(sources, connector) and _admits(kinds, kind)}
    return [PARTIAL_ROLE_NOTES[c] for c in sorted(partial) if c in PARTIAL_ROLE_NOTES]


def _admits(asked: list[str] | None, value: str) -> bool:
    """Whether a pushed list of keywords (``Pushdown.sources``, ``record_types``) lets ``value`` through; none asked
    lets everything through."""
    return asked is None or not {k.upper() for k in keyword_set([value], Case.UPPER)}.isdisjoint(asked)


def _commenter_question(query: RecordQuery) -> tuple[bool, bool, bool]:
    """Whether ``query`` asks about people in a way commenters answer: (in the commenter role, in no role, names a
    person commenters can match). Whether anyone commented counts as the commenter role; whether anyone holds some
    role, with none named, counts as neither. A person named in no role matches through a commenter edge as through
    any other, so it is named as much as one named in the commenter role."""
    commenter = EntityRelations.COMMENTED_BY.value
    by_role = no_role = named = False
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition):
            if cond.person.role is not None and commenter in role_edges(cond.person.role):
                by_role = True
                named = named or not cond.asks_missing
            elif cond.person.role is None and not cond.asks_missing:
                no_role = named = True
        elif isinstance(cond, EntityCondition) and cond.entity.type == "person":
            no_role = named = True
    return by_role, no_role, named


async def _commenters_not_all_read(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, connector_ids: list[str], *,
    deadline: float | None = None, query_id: str = "",
) -> list[str]:
    """The one fixed line that withholds "exact" from a person question commenters may answer, while a record the
    question could count may hold a commenter no edge names. In the commenter role, a connector in scope whose records
    can carry comments and which does not write commenters, or which declares nothing, always says it (the scan reads
    only the edges, so their records never reach the evaluator). Over writers only, it is said while a writer's commenter
    backfill is not stamped at this version, and, for a named person (in the commenter role or in no role), when a record
    the asker can open in the question's scope is marked ``commentersPartial`` (``marked_readable``): past
    ``MAX_COMMENTERS_PER_RECORD``, shown without a name, or not read yet. Whether anyone commented, over stamped writers,
    reads the counts on its rows instead. In no role, only a writer counts: a connector that does not write commenters
    answers as it always has. A failed read of the stamps, or a probe that failed or did not finish, says the line."""
    by_role, no_role, named = _commenter_question(query)
    if not (by_role or no_role):
        return []
    types = {app: context.app_types.get(app) for app in connector_ids}

    def may_carry(app: str) -> bool:
        declared = comment_record_types(types[app])
        return declared is None or bool(declared)

    asked = [app for app in connector_ids if may_carry(app) and (by_role or writes_commenters(types[app]))]
    if not asked:
        return []
    writers = [app for app in asked if writes_commenters(types[app])]
    if len(writers) < len(asked):
        return [policy.COMMENTERS_NOT_ALL_READ]
    try:
        stamps = await graph_provider.get_commenter_backfill_stamps(context.org_id, writers)
    except Exception as exc:  # NotImplementedInPostgres too: the answer then says it may miss commenters
        log_failure(logger, "record_query.commenter_stamps_not_read", exc, level=logging.INFO, include_error_text=False)
        return [policy.COMMENTERS_NOT_ALL_READ]
    if any(stamps.get(app) != COMMENTERS_BACKFILL_VERSION for app in writers):
        return [policy.COMMENTERS_NOT_ALL_READ]
    if not named:
        return []
    kinds = {app: comment_record_types(types[app]) or frozenset() for app in writers}
    try:
        marked = await marked_readable(graph_provider, context, query, kinds, EntityRelations.COMMENTED_BY,
                                       deadline=probe_deadline(deadline))
    except Exception as exc:  # an outage is not an absence: a probe that did not answer keeps the line
        log_failure(logger, "record_query.partial_mark_probe_failed", exc, level=logging.INFO,
                    include_error_text=False, query_id=query_id, role=EntityRelations.COMMENTED_BY.value)
        return [policy.COMMENTERS_NOT_ALL_READ]
    log_event(logger, "record_query.partial_mark_probe", level=logging.DEBUG, query_id=query_id,
              role=EntityRelations.COMMENTED_BY.value, writers=len(writers), marked=marked)
    return [policy.COMMENTERS_NOT_ALL_READ] if marked else []


class PartialMarkProbeUnfinished(Exception):
    """The probe of a role's mark stopped before it could say whether a marked record is readable: the line stays."""


def probe_deadline(deadline: float | None) -> float:
    """When the probe of a role's mark must stop (``PROBE_WAIT_SECONDS``), given the query's own ``deadline``."""
    now = clock.monotonic()
    left = PROBE_WAIT_SECONDS if deadline is None else max(0.0, (deadline - now) / 4)
    return now + min(PROBE_WAIT_SECONDS, left)


def _probe_pushdown(query: RecordQuery, kinds: Iterable[str], field: str) -> Pushdown | None:
    """The question's own scan, as ``pushdown`` builds it, without the people it names and without its walk (both only
    widen it), restricted to ``kinds`` (the record types that may hold the role) and to records whose mark ``field`` is
    true. None when the question's record types leave none of ``kinds``: no record it could count holds the role."""
    kept = [c for c in query.where if not isinstance(c, PersonCondition)
            and not (isinstance(c, EntityCondition) and c.entity.type == "person")]
    widened = query.model_copy(update={"where": kept}) if len(kept) < len(query.where) else query
    pushed: dict[str, Any] = {k: v for k, v in pushdown(widened).items() if k not in ("walk", "facts")}
    wanted = set(kinds)
    if "record_types" in pushed:
        wanted &= set(pushed["record_types"])
    if not wanted:
        return None
    pushed["record_types"] = sorted(wanted)
    pushed["partial_mark"] = field
    return Pushdown(**pushed)


async def marked_readable(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
    kinds: Mapping[str, frozenset[str]], role: EntityRelations, *, deadline: float | None = None,
) -> bool:
    """Whether a record of the writers ``kinds`` names (connector id -> the record types that may hold ``role``), in the
    question's scope (``_probe_pushdown``), carries ``role``'s mark (``PARTIAL_MARK_OF``) and is readable by the asker.
    The scan is the question's own, through the same access check, and stops at the first record admitted; a record the
    asker cannot open never makes it True. Raises ``PartialMarkProbeUnfinished`` when the candidates outgrow
    ``PROBE_CANDIDATE_CEILING`` or the deadline before one is admitted, readable or not: the caller keeps the line then,
    since False would call a count exact over records never checked. Raises whatever the store or the check raises. The
    deadline bounds every awaited read, the access checks too."""
    if deadline is None:
        return await _marked_readable(graph_provider, context, query, kinds, role, None)
    try:
        async with asyncio.timeout(max(0.0, deadline - clock.monotonic())):
            return await _marked_readable(graph_provider, context, query, kinds, role, deadline)
    except TimeoutError as exc:
        raise PartialMarkProbeUnfinished("deadline") from exc


async def _marked_readable(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
    kinds: Mapping[str, frozenset[str]], role: EntityRelations, deadline: float | None,
) -> bool:
    field = PARTIAL_MARK_OF[role.value]
    by_kinds: dict[frozenset[str], list[str]] = {}
    for app, declared in kinds.items():
        if declared:
            by_kinds.setdefault(frozenset(declared), []).append(app)
    checked: set[str] = set()
    for declared, apps in sorted(by_kinds.items(), key=lambda kv: sorted(kv[1])):
        pushed = _probe_pushdown(query, declared, field)
        if pushed is None or matches_nothing_pushed(pushed):
            continue
        cap = PROBE_SCAN_CAP
        while True:
            left = None if deadline is None else deadline - clock.monotonic()
            if left is not None and left <= 0:
                raise PartialMarkProbeUnfinished("deadline")
            found = await graph_provider.get_record_query_candidates(
                context.org_id, connector_ids=sorted(apps), pushdown=pushed, scan_cap=cap,
                timeout_seconds=None if left is None else left + _SERVER_GRACE_SECONDS,
                within=candidate_filters(context.row_scopes),
            )
            todo = [k.id for k in found.keys if k.id not in checked]
            for start in range(0, len(todo), WINDOW):
                chunk = todo[start:start + WINDOW]
                checked.update(chunk)
                if (await admit(graph_provider, context, chunk)).ids:
                    return True
            if not found.capped:
                break
            if cap >= PROBE_CANDIDATE_CEILING:
                raise PartialMarkProbeUnfinished("ceiling")
            cap = min(cap * RESCAN_GROWTH, PROBE_CANDIDATE_CEILING)
    return False


def _author_bounds(conditions: list[Condition], *, negated: bool = False) -> set[bool]:
    """For each condition in ``conditions`` that an author edge can decide: whether an author edge added later can only
    make it match more (True: a named author, "has an author", or a person named in no role, whom an author edge matches
    as any other), or can make it stop matching (False: "nobody wrote it", or any of them under a ``not``)."""
    authored = EntityRelations.AUTHORED_BY.value
    out: set[bool] = set()
    for cond in conditions:
        if isinstance(cond, AllOf):
            out |= _author_bounds(cond.all_of, negated=negated)
        elif isinstance(cond, AnyOf):
            out |= _author_bounds(cond.any_of, negated=negated)
        elif isinstance(cond, Not):
            out |= _author_bounds([cond.not_], negated=not negated)
        elif isinstance(cond, PersonCondition) and cond.person.role is not None and authored in role_edges(cond.person.role):
            out.add((cond.person.missing is not True) != negated)
        elif isinstance(cond, PersonCondition) and cond.person.role is None and not cond.asks_missing:
            out.add(not negated)
        elif isinstance(cond, EntityCondition) and cond.entity.type == "person":
            out.add(not negated)
    return out


_APP_WRITER_FIELDS = frozenset({"writer_kind", "posting_app"})


def _app_messages_not_indexed(context: EntityAccessContext, query: RecordQuery, connector_ids: list[str]) -> list[str]:
    """The fixed line for a question on who posted, over a connector whose syncs left out the records only apps posted
    (``appMessagesSkipped``): what a stored record says of its own messages is exact, but those records are missing.
    A connector the question's own sources or record types leave out does not count, as in
    ``_chat_authors_not_all_read``."""
    by = query.group_by
    asks = ((by is not None and by.field in _APP_WRITER_FIELDS)
            or any(name in _APP_WRITER_FIELDS for name in query.describe)
            or any(isinstance(c, FieldCondition) and c.field in _APP_WRITER_FIELDS for c in walk_conditions(query.where)))
    marked = context.apps_skipping_app_messages & set(connector_ids)
    if not asks or not marked:
        return []
    pushed = pushdown(query)
    sources, kinds = pushed.get("sources"), pushed.get("record_types")
    if not _admits(kinds, RecordType.MESSAGE.value):
        return []
    if any(_admits(sources, str(context.app_types.get(app))) for app in marked):
        return [policy.APP_MESSAGES_NOT_INDEXED]
    return []


async def _chat_authors_not_all_read(
    graph_provider: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, connector_ids: list[str],
    *, wait_seconds: float, deadline: float | None = None, query_id: str = "",
) -> list[str]:
    """The one fixed line that withholds "exact" from an author question over a chat connector (``chat_authors``) whose
    records may not all name their authors. It is said while the connector's backfill is not stamped at this version
    (older records not all copied, or not all marked ``authorsPartial``), and, for an author condition, when a chat
    record the asker can open in the question's scope is marked: the scan reads only the edges, so a record without the
    person's edge never reaches the evaluator. A grouping reads each row's own mark instead
    (``evaluate.may_be_in_another_group``). A total is a lower bound while every author condition can only match more
    once an author edge is added, and a grouping by author likewise; a condition such an edge can make false ("nobody
    wrote it", one under ``not``) leaves no bound. A connector the question's own sources or record types leave out
    (top-level conditions, as ``_partly_written_roles`` reads them) does not count. A failed read of the stamps, or
    one not done in ``wait_seconds``, or a probe that failed or did not finish, says the line."""
    authored = EntityRelations.AUTHORED_BY.value
    by = query.group_by
    asked = _author_bounds(query.where)
    bounds = set(asked)
    if by is not None and by.person_role is not None and authored in role_edges(by.person_role):
        bounds.add(True)
    if not bounds:
        return []
    pushed = pushdown(query)
    sources, kinds = pushed.get("sources"), pushed.get("record_types")
    if not _admits(kinds, RecordType.MESSAGE.value):
        return []
    writers = [app for app in connector_ids
               if writes_chat_authors(kind := context.app_types.get(app)) and _admits(sources, str(kind))]
    if not writers:
        return []
    line = policy.CHAT_AUTHORS_NOT_ALL_READ if bounds == {True} else policy.CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND
    try:
        stamps = await asyncio.wait_for(graph_provider.get_chat_author_stamps(context.org_id, writers),
                                        timeout=max(wait_seconds, 0.0))
    except Exception as exc:  # the answer then says it may miss authors
        log_failure(logger, "record_query.chat_author_stamps_not_read", exc, level=logging.INFO, include_error_text=False)
        return [line]
    if any(stamps.get(app) != CHAT_AUTHORS_VERSION for app in writers):
        return [line]
    if not asked:
        return []
    named = {app: getattr(t := context.app_types.get(app), "value", t) for app in writers}
    kinds = {app: frozenset(kind for source, kind in MULTI_AUTHOR_SOURCES if source == named[app]) for app in writers}
    try:
        marked = await marked_readable(graph_provider, context, query, kinds, EntityRelations.AUTHORED_BY,
                                       deadline=probe_deadline(deadline))
    except Exception as exc:  # an outage is not an absence: a probe that did not answer keeps the line
        log_failure(logger, "record_query.partial_mark_probe_failed", exc, level=logging.INFO,
                    include_error_text=False, query_id=query_id, role=EntityRelations.AUTHORED_BY.value)
        return [line]
    log_event(logger, "record_query.partial_mark_probe", level=logging.DEBUG, query_id=query_id,
              role=EntityRelations.AUTHORED_BY.value, writers=len(writers), marked=marked)
    return [line] if marked else []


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


class ParentAdmission:
    """Each row's parent, kept only once the access check admits it: a parent the user cannot open reads as none.
    Distinct parent ids are admitted in windows, each once per query."""

    def __init__(self, graph_provider: IGraphDBProvider, context: EntityAccessContext, window: int) -> None:
        self.graph, self.context, self.window = graph_provider, context, window
        self.readable: dict[str, bool] = {}
        self.proof: AdmittedIds | None = None

    async def settle(self, rows: list[Row]) -> None:
        new = sorted({str(p) for r in rows for p in r.get("parentIds") or () if str(p) not in self.readable})
        for start in range(0, len(new), self.window):
            chunk = new[start:start + self.window]
            proof = await admit(self.graph, self.context, chunk)
            self.proof = proof if self.proof is None else self.proof.merged(proof)
            admitted = set(proof.ids)
            self.readable.update({p: p in admitted for p in chunk})
        for row in rows:
            ids = [str(p) for p in row.pop("parentIds", None) or ()]
            row[field_spec("parent").row_name] = min((p for p in ids if self.readable.get(p)), default=None)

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
) -> tuple[RecordQuery, list[str]]:
    """The resolved query, and the asked ids that name no member: a person
    only records name, or an id the org does not hold (out of date, or
    never valid). The two are one list so that a note built from it cannot
    tell the asker which ids exist.

    ``query`` with each person condition naming every node of the people
    its ids name (``person_identity``), and ``me`` as the user asking. Ids
    are resolved inside the user's org only; one the org does not hold stays
    as given and matches nothing. A person named as an entity is a person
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
    try:
        people = await people_of(graph_provider, context.org_id, asked)
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    if sum(len(person.nodes) for person in people) >= MAX_PERSON_NODES:
        # The lookup stops at the limit, so a person's other accounts may be missing: refuse rather than count short.
        logger.debug("record query id=%s people: node limit reached asked=%d", query_id, len(asked))
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG)
    mates = {i: person.ids for person in people for i in person.ids}
    members = {i for person in people if person.member for i in person.ids}
    outsiders = [i for i in asked if i != context.user_key and i not in members]
    for cond in conditions:
        ids = named(cond.person.ids)
        cond.person.ids = list(dict.fromkeys([*ids, *(m for i in ids for m in mates.get(i, ()))]))
    logger.debug(
        "record query id=%s people resolved: conditions=%d asked=%d people=%d nodes=%d",
        query_id, len(conditions), len(asked), len(people), len(mates),
    )
    return resolved, outsiders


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
    query: RecordQuery, admitted: list[Row], *, approximate: bool, found: Tally | None = None, app_names: Mapping[str, str] | None = None,
    binding: attr.AttributeBinding | None = None, group_key_cap: int = policy.MAX_GROUP_KEYS,
    stop: SortKey | None = None, resume: SortKey | None = None, not_exact: Sequence[str] = (),
    stopped: bool = False, rows_in_order: int = 0, identities: Mapping[str, Mapping[str, str]] | None = None,
    named: bool = True,
) -> RecordQueryResult:
    """``found``: ``admitted`` as the conditions judged them, when already judged. ``identities``: PERSON and
    REFERENCE values of the matches by who or what they name (``attribute_refs.identities``), so a grouping and a
    summary count by them before either is bounded. ``named``: the rows are records. Without it each stands for several,
    and the result says of no record that it matched."""
    identities = identities or {}
    found = found if found is not None else tally(query, admitted, keep_not_classified=MAX_TO_CLASSIFY)
    matched = found.matched
    figure = aggregate_value(query, matched)
    added = registry().aggregates.get(query.aggregate.op)
    shown, start, next_cursor, page_stopped = page(
        matched, sort=query.sort, cursor=query.cursor, limit=query.limit, value_of=field_value, stop=stop,
        resume=resume,
    ) if named else ([], 0, None, False)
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
    to_group = _grouped_rows(query, matched, binding, identities)
    grouped = bounded_groups(query, to_group, key_cap=group_key_cap, app_names=app_names)
    lacking_group = unassigned(query, to_group)
    kinds = {**found.kinds, **{("unassigned", why): Counter(map(record_type, lacking))
                               for why, lacking in without_group(query, to_group).items()}}
    if STATE_CATEGORY in query.describe and not grouped_by_state_category:
        # A grouping by state category lists these as its unassigned groups already.
        no_state_category.update(raw_status(r) for r in matched if is_work_item(r) and state_category(r) is None)
    return RecordQueryResult(
        total=len(matched), approximate=approximate, value=figure.value, value_missing=figure.missing,
        value_unknown=figure.unknown,
        extension_value=added.compute(query, matched, grouped=False) if added is not None else None,
        groups=grouped.shown, groups_capped=grouped.capped, other_groups=grouped.beyond,
        # A record the conditions could not judge may match, in a group of its own, and so may one a stopped scan did
        # not reach: ``approximate`` leaves that out when the scan stopped before any record the user can read.
        other_groups_at_least=query.group_by is not None and (
            grouped.capped or approximate or stopped or bool(not_exact) or bool(found.unknown)
            or any(may_be_in_another_group(query, r) for r in matched)),
        other=other_group(query, to_group, grouped.shown) if _reconciles(query) else None,
        unassigned=lacking_group, not_exact=list(not_exact), kinds=kinds,
        unknown=dict(found.unknown), unjudged=found.unjudged, lacking=dict(found.lacking),
        never_carried=dict(sorted(found.never_carried.items())), included_without_value=dict(found.included), described=_described(query, matched), no_state_category=dict(no_state_category.most_common()),
        no_state_category_unjudged=sum(found.no_state_category.values()),
        rows=[row_view(r, app_names, query) for r in shown], offset=start, next_cursor=next_cursor, page_stopped=page_stopped,
        not_classified=[_first_use_doc(r) for r in list(waiting.values())[:MAX_TO_CLASSIFY]],
        matched_rows=list(matched) if query.text is not None else [],
        in_order=in_order(matched, sort=query.sort, value_of=field_value, most=rows_in_order)
        if rows_in_order and query.cursor is None and stop is None and not approximate and not stopped else [],
        matched_ids=frozenset(str(r["_key"]) for r in matched) if named else None,
        matched_virtual_ids=frozenset(str(r["virtualRecordId"]) for r in matched if r.get("virtualRecordId")) if named else None,
        told_ids=frozenset(found.told) if named else None,
        attribute_summaries={k: attr.summarize(k, matched, definition=_definition(binding, k), identity=identities.get(k))
                             for k in query.describe if is_attribute_key(k)},
        named=dict(Counter(k for r in admitted for k in r.get(attr.NAMED) or ())),
        includes_extracted=_counts_extracted(query, binding, matched),
        text_pending=len(unsearchable) - never - unstated, text_never=never, text_unstated=unstated,
        no_searchable_text=len(unsearchable),
    )


def _definition(binding: attr.AttributeBinding | None, key: str) -> AttributeDefinition | None:
    return binding.definitions.get(key) if binding is not None else None


def _grouped_rows(
    query: RecordQuery, matched: list[Row], binding: attr.AttributeBinding | None,
    identities: Mapping[str, Mapping[str, str]] | None = None,
) -> list[Row]:
    """The rows a grouping counts: by an enum key, its values as shown, so a group is an option's label, never its
    stored id, and two values shown alike are one group that counts a record once; by a PERSON key, who its values
    name, likewise."""
    by = query.group_by
    d = _definition(binding, str(by.field)) if by is not None and is_attribute_key(by.field) else None
    if d is not None and d.key in (identities or {}):
        return attr.with_identities(matched, d.key, (identities or {})[d.key])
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


def _described(query: RecordQuery, matched: list[Row]) -> dict[str, list[Group]]:
    out: dict[str, list[Group]] = {}
    for name in query.describe:
        if name not in FIELDS or FIELDS[name].store is Store.PARENT:
            # An attribute (summarised apart, ``attribute_summaries``), a lookup the caller answers, or the hierarchy,
            # which the answer explains how to ask for.
            continue
        counts: Counter[str] = Counter()
        labels: dict[str, tuple[int, str]] = {}
        for row in matched:
            shown = described_values(name, row)
            if shown is not None:
                # A value passed back must select what it described: a posting app by its group value, labelled with
                # the name on its newest record.
                counts.update({k for k, _ in shown})
                stamp = row.get("updatedAt") or 0
                for k, label in shown:
                    if k not in labels or stamp >= labels[k][0]:
                        labels[k] = (stamp, label)
                continue
            value = field_value(row, name)
            if isinstance(value, list):
                counts.update(set(value))
            elif value is not None:
                counts[str(value)] += 1
        out[name] = [Group(key=k, label=labels[k][1] if k in labels else k, count=n)
                     for k, n in counts.most_common(MAX_DESCRIBED_VALUES)]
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


def _read_by(query: RecordQuery) -> list[str]:
    """The date and number fields ``query`` filters or sorts by."""
    names = [c.field for c in walk_conditions(query.where) if isinstance(c, FieldCondition)]
    names.append(query.sort.partition(" ")[0])
    return [n for n in names if n in FIELDS and FIELDS[n].kind in (FieldKind.DATE, FieldKind.NUMBER)]


def _priority_view(row: Row, project: Mapping[str, Any]) -> Any:  # noqa: ANN401 - as stored
    """The priority a row shows: its own, else its project's. A form an older build stored for no priority
    (``OLDER_NO_VALUE_FORMS``) shows nothing, as the query reads it, and never falls back to the project's."""
    own = stored_value(row, FIELDS["priority"])
    if older_no_value_form("priority", stored_value(row, FIELDS["source"]), own):
        return None
    return own or project.get("priority")


def row_view(row: Row, app_names: Mapping[str, str] | None = None, query: RecordQuery | None = None) -> dict[str, Any]:
    """A row as the agent reads it: names, not ids, first; empty values left
    out. ``app_names`` (connector id to the app's name) names the source in a state category. ``query``: the row also
    states each date and number that query reads it by, so the answer need not open the record for it."""
    project = row.get("project") or {}
    people: dict[str, list[str]] = {}
    for p in row.get("people") or []:
        role = ROLE_OF_EDGE.get(p["role"], p["role"].lower())
        people.setdefault(role, []).append(p.get("name") or p["id"])

    def stored(name: str) -> Any:  # noqa: ANN401 - as the provider returned it
        return stored_value(row, FIELDS[name])

    read_by = {n: field_value(row, n) for n in (_read_by(query) if query is not None else ())}
    view = {
        "title": row.get("recordName"), "type": stored("record_type"), "item_type": stored("item_type"),
        "source": stored("source"),
        "status": stored("source_status") or stored("status") or stored("project_status"),
        # A project's priority and lead are shown but are not fields a query filters on.
        "state_category": _state_category_view(row, app_names or {}), "priority": _priority_view(row, project),
        # One the view holds anyway is overwritten below by the view's own form of it.
        **{n: _day(v) if FIELDS[n].kind is FieldKind.DATE else v for n, v in read_by.items()},
        "created": _day(stored("created")), "updated": _day(stored("updated")),
        # Read as a condition reads them, so a pull request shows the labels, milestone and date it matched on.
        "resolved": _day(field_value(row, "resolved")),
        "releases": stored("release"), "milestone": field_value(row, "milestone"),
        "iterations": stored("iteration"), "components": stored("component"),
        "labels": field_value(row, "labels"), "points": stored("points"),
        "health": stored("health"), "progress": _percent(stored("progress")),
        "lead": project.get("leadName"), "start_date": _day(stored("start_date")),
        "target_date": _day(stored("target_date")), "completed": _day(stored("completed")),
        "amount": stored("amount"),
        "extension": field_value(row, "extension"), "size_bytes": field_value(row, "size_bytes"),
        "mime_type": field_value(row, "mime_type"),
        "outcome": field_value(row, "deal_outcome"), "close_date": stored("close_date"),
        # Bound attribute keys' stored values (an enum's option id); the tool shows keys and options by label.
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
    "HierarchyWalk", "ParentAdmission", "QueryNotRunnable", "is_archived", "leaves_out_archived", "prune_walk", "split_archived", "resolve_extensions", "resolve_mentions", "resolve_people",
    "row_view", "run_record_query",
]
