"""``knowledgegraph__find_records``: exact filters, totals and groups over every
record the user may open. See ``docs/record-query.md``.

The output leads with the total and the conditions as applied, so the model
answers "how many" from a number, never by counting rows; a page of rows
follows for citing. Values are never listed up front: ``describe`` returns a
field's top values within the user's permissions when the model needs them.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import re
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    NAMED_ENTITIES_DISABLED_MSG,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_INDEX_CACHE_KEY,
    RECORD_SCOPED_ENTITY_CACHE_KEY,
    SOURCES_LEFT_OUT_NOTE,
    limited_scope_note,
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.ops.entity_records import current_entity_name
from app.agents.actions.knowledge_graph.ops.members import similar_members
from app.agents.actions.knowledge_graph.ops.record_attributes import (
    CATALOG_UNREADABLE_MSG,
    COVERAGE_UNREADABLE_MSG,
    LOOKUP_UNAVAILABLE,
    CatalogUnreadable,
    CoverageUnavailable,
    NotFoundInScope,
    bind_held,
    check_visible,
    describe_lines,
    load_catalog,
    narrowing_of,
    question_deadline,
    require_held,
    unmatched_value_lines,
)
from app.agents.actions.knowledge_graph.ops.scope import search_scope
from app.agents.actions.knowledge_graph.views import CITE_NOTE, _trunc
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.agents.agent_loop.protocol.run_usage import llm_usage_reporter
from app.agents.agent_loop.server_lists import (
    MAX_ROWS_OF_LIST,
    offer_list,
    server_lists_in,
)
from app.exceptions.fastapi_responses import Status
from app.models.entities import ItemType, RecordType
from app.models.work_state import StateCategory
from app.modules.agents.privacy.ledger import (
    TALLIED_STATE_KEY,
    note_shown,
    note_unnamed,
    remember_tallied,
)
from app.modules.agents.privacy.sources_read import MAX_SOURCES_READ
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.attributes.definition import AttributeType
from app.modules.pipeline.first_use import classify_on_first_use_later
from app.modules.retrieval.entity_permissions import (
    NAME_LOOKUP_MIN_SECONDS,
    RECORD_GROUP_ENTITY_TYPE,
    EntityAccessError,
    admit,
)
from app.modules.retrieval.person_identity import MAX_PERSON_NODES, people_of
from app.modules.retrieval.person_roles import OFFERED_ROLE_NAMES
from app.modules.retrieval.provenance import graph_record_refs, note_retrieved_by
from app.modules.retrieval.record_fields import (
    FIELDS,
    LIST_FIELDS,
    PERSON_EDGES,
    ROLE_EDGES,
    FieldKind,
    Store,
)
from app.modules.retrieval.record_query import attribute_refs
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import judge as judge_module
from app.modules.retrieval.record_query.engine import (
    NAMING_FLOOR_SECONDS,
    NO_PERSON_ID,
    SELF_ID,
    TOO_MANY_PEOPLE_MSG,
    QueryNotRunnable,
    is_archived,
    leaves_out_archived,
    row_view,
    run_record_query,
    split_archived,
    without_people,
)
from app.modules.retrieval.record_query.evaluate import (
    CLASSIFICATION_FAILED,
    COMMENTER,
    CONTENT_STATE,
    NO_TEXT,
    NOT_CLASSIFIED,
    STATE_CATEGORY,
)
from app.modules.retrieval.record_query.extensions import registry
from app.modules.retrieval.record_query.judge import Candidate, JudgeOutcome, Verdict
from app.modules.retrieval.record_query.model import (
    Aggregate,
    AllOf,
    Condition,
    EntityCondition,
    ExtensionCondition,
    FieldCondition,
    GroupBy,
    LinkCondition,
    MentionCondition,
    Not,
    OrganizationCondition,
    PersonCondition,
    RecordQuery,
    RecordQueryResult,
    is_attribute_key,
    walk_conditions,
    walks_to_parent,
)
from app.modules.retrieval.record_query.number_class import NumberClass
from app.modules.retrieval.record_query.number_class import label as number_label
from app.modules.retrieval.record_query.paging import NEWEST
from app.modules.retrieval.record_query.policy import (
    COMMENTERS_NOT_READ,
    CONTAINER_NOT_A_RECORD,
    CONTAINER_TAKES_IDS,
    HIERARCHY_GUIDE,
    ISSUES_LEFT_OUT,
    NO_LOWER_BOUND,
    OPEN_LEFT_OUT,
    RECORDS_TAKE_IDS,
    ROLE_NOT_CHECKED,
    ROLE_NOT_WRITTEN,
    SHOWN_WHEN_STOPPED,
    SOURCE_NOT_A_RECORD,
    STOPPED_BEFORE_ANY_MSG,
    TOP_GROUPS_CAPPED,
    WORDS_ONLY_RANKING,
    archived_not_listed,
    count_text,
)
from app.modules.retrieval.record_query.recall import (
    MAX_POSSIBLE_SHOWN,
    RECALL_TOP_K,
    RecallCheck,
    finish_recall,
    start_search,
)
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.modules.retrieval.record_query.text_step import (
    TEXT_EMBED_WAIT_SECONDS,
    Hits,
    Match,
    RankedWithin,
    ScopeLookupRefused,
    TextOutcome,
    TextStep,
    run_text_step,
)
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_STATE_KEY,
    token_user_id_of,
    turn_record_filters,
    turn_window,
)
from app.services.graph_db.common.record_query_rows import has_searchable_text
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.services.vector_db.errors import EXACT_BUSY, EXACT_TOO_MANY
from app.utils import clock
from app.utils.chat_helpers import get_record_id_shortener_if_enabled
from app.utils.error_class import log_failure
from app.utils.exact_text_index import INDEX_CANDIDATE_CHUNKS
from app.utils.logging_fields import log_event
from app.utils.record_access import knowledge_user_id_of
from harness_core.deadline import extra_s

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.lexical_search import LexicalSearchResult

logger = logging.getLogger(__name__)

NOT_ENABLED_MSG = "find_records is not enabled for this request."
LOOKUP_FAILED_MSG = "The record query failed - try again, or narrow it. This is not an empty result."
# The same whether nothing matches or nothing that matches is readable: the
# visibility rule forbids telling those apart.
NO_MATCHES_MSG = "No records you can open match these conditions."
# An empty listing by the caller reads like a lookup that missed them: these say it did not.
CALLER_HOLDS_OTHER_MSG = "You hold a role on {n} records you can open; none of them meets these conditions."
CALLER_HOLDS_AT_LEAST_MSG = "You hold a role on at least {n} records you can open; none of them meets these conditions."
# Beside a source that was not read, which may hold a record that meets them.
CALLER_HOLDS_READ_MSG = "You hold a role on at least {n} records you can open; none of those that were read meets these conditions."
CALLER_HOLDS_NONE_MSG = "You hold no role on any record you can open, so no listing by you can find records."
PEOPLE_NOT_ALLOWED_MSG = (
    "People and organisation conditions are not available in this workspace; filter by the other fields."
)
_TOP_ROWS_SHOWN_AS_IDS = 50
# The where shape of a mentions condition, in the tool description; left out
# where named entities are off.
MENTIONS_CONDITION_TEXT = (
    '{"mentions": {"kind", "name", "amount": {"from", "to", "currency"}, "quantity": {"from", "to", '
    '"dimension"}, "date": {"from", "to"}, "percent": {"from", "to"}}} (a value written in the text however '
    'it is phrased, "deals over $50k"; percent as a fraction; a mention, never a field to total or group), '
)
RECALL_DID_NOT_RUN = (
    "Recall check did not run (search failed or timed out): records the graph could not link are not listed."
)
RECALL_SKIPPED = "Recall check skipped: no condition here is something search can look for."
RECALL_ON_FIRST_PAGE = "Recall check: ran on the first page of this query; its possible matches are listed there."
POSSIBLE_RULE = (
    "Never add them to the exact total: say how many are possible, or read one with fetch to decide it."
)
JUDGE_DID_NOT_RUN = "Judge did not run ({why}): the possible matches below are unjudged."
JUDGED_NOTE = (
    "A model read their text against the conditions: its judgement is not a graph fact, "
    "and the exact total above does not change."
)
LIKELY_HEADER = "Likely matches (model judgement, not counted): {n}"
STILL_POSSIBLE_HEADER = "Still possible (their text does not settle it): {n}"
UNCLEAR_HINT = "To decide one of these, read it with fetch by its record_id."
MENTIONS_NOTE = (
    "mentions matched values written in the records' text (as extracted), not record fields: "
    "count these records, never total or group the mentioned values."
)
# Share of matched plus unclassified records above which the answer is said to be mostly unknown.
_UNKNOWN_DOMINATES = 0.5
# Row facts a citation quotes (row_view names), in this order.
_CITED_FACTS = ("type", "item_type", "source", "status", "state_category", "priority", "due", "created", "updated", "resolved",
                "releases", "points", "health", "progress", "target_date", "completed", "amount", "outcome",
                "close_date")
LIST_GROUP_NOTE = "a record with several values counts under each"
# Fixed labels of the text step's lines: what a ranking is over, and that it is never a count.
RANKED_IN_FILTER = 'Ranked by relevance to "{about}" among every match (an order, not a count):'
RANKED_IN_TOP_PASSAGES = (
    'Ranked among the passages most relevant to "{about}" that you can read, matches only (an order over part of the '
    "matches, not a count; a narrower filter ranks every match):"
)
RANKED_IN_SCOPE = (
    'No filter: ranked by relevance to "{about}" among the records you can open; this is not a count. To count, name a '
    "condition (source, type, project, date)."
)
# The same three for a ranking by the question's words alone (``WORDS_ONLY``): never called relevance.
WORDS_IN_FILTER = 'Ranked by the words of "{about}" among every match (an order, not a count):'
WORDS_IN_TOP_PASSAGES = (
    'Ranked among the passages that best match the words of "{about}" that you can read, matches only (an order over part of '
    "the matches, not a count; a narrower filter ranks every match):"
)
WORDS_IN_SCOPE = (
    'No filter: ranked by the words of "{about}" among the records you can open; this is not a count. To count, name a '
    "condition (source, type, project, date)."
)
NARROW_TO_RANK = (
    'Too many matching passages to rank them all by "{about}"; narrow the filter (project, type, date) to rank them. '
    "The total above stands."
)
TEXT_DID_NOT_RUN = "Text ranking did not run ({why}); the total above stands."
TEXT_ON_FIRST_PAGE = "Text ranking and phrase counts: on the first page of this query."
OWN_TEXT_NOTE = (
    "text is matched against each record's own indexed text only: not its title, comments, attachments or linked records."
)
NOT_SEARCHABLE_YET = "{n} of {m} matched records are not searchable by text yet ({why})."
TEXT_CHECKED_ON = "Text checked on {s} of {m} records; {n} not searchable by text ({why})."
NONE_SEARCHABLE_YET = "Text step did not run: none of the {m} matched records is searchable by text yet; the total above stands."
NO_TEXT_UNKNOWN = (
    "Not counted: {n} records with no text to classify (not being indexed: failed, paused, off, or a file that cannot be "
    "indexed), so whether they "
    "match a topic, category or organisation condition is unknown (neither a match nor a miss)."
)
UNKNOWN_FIELD_HINT = " If this is a topic or wording rather than a field, pass it in text.about."
_TEXT_DID_NOT_RUN_WHY = {
    "timeout": "timed out", "degraded": "the search answered partially", "failed": "the search failed",
    "busy": "the search index was too busy to rank every match; try again",
}
_PHRASE_WHY = {
    "too_common": "its words are too common to look up",
    "lookups_spent": "too many records hold its words to check them all",
    "lookup_full": "more passages hold its words than one lookup returns",
    "lookup_incomplete": "a lookup answered partially",
    "lookup_failed": "a lookup failed",
    "no_lexical_index": "there is no keyword index to look it up in",
    "timeout": "the lookups timed out",
    "partial_matches": "the count of matches stopped, so only part of them were tested",
    "sources_left_out": "not every source you can open records in was read",
    "no_filter": "with no filter, a lookup cannot be checked to the end; each text is counted once",
    "turn_filters": "a lookup over every record cannot keep to this conversation's people or dates; add a condition "
                    "(a source, project or date) to count it",
}
# Ranked rows shown when the page asks for none (limit 0, totals only).
_RANKED_WHEN_NO_PAGE = 10
NO_STATE_CATEGORY_NOTE = (
    "the source maps this status to no category, so no category counts them (never guessed); "
    "filter them by source_status."
)


# What people mean by "open": every state of work that is not done.
_NOT_DONE = (StateCategory.NOT_STARTED.value, StateCategory.IN_PROGRESS.value, StateCategory.OPEN.value)


# A field matched whole whose name invites a word of it: sent as the field, that word is an exact zero that is wrong.
_MATCHED_WHOLE = {"subject": "subject (a mail's whole subject line, never one word of it)"}


def field_guide() -> str:
    """Field names only, for the tool description: values come from ``describe``."""
    by_kind: dict[str, list[str]] = {}
    for f in FIELDS.values():
        # People, organisations and links have their own conditions; a lazy field is listed by describing its type.
        if f.store is not Store.EDGE and not f.lazy:
            by_kind.setdefault(f.kind.value, []).append(f.name)
    return "; ".join(f"{kind}: {', '.join(names)}" for kind, names in by_kind.items())


# Recipes the fields of a record type need beside their own lines.
_TYPE_NOTES: dict[str, tuple[str, ...]] = {
    "MAIL": (
        "Mail involving an address: any_of of sender_address and recipient_address (Bcc is never matched); a domain "
        "likewise with sender_domain and recipient_domain.",
        "A company name is not a domain: find the domain with describe=[\"sender_domain\"] over the matches, or use "
        "organization.",
        "Records of Gmail answer none of these fields yet: each is unknown for them, never a match or a miss.",
    ),
    "FILE": (
        "A folder is a FILE record too: files in a folder, without its subfolders, are inside the folder with "
        "is_folder in [FALSE]; its subfolders are is_folder in [TRUE].",
    ),
}


def type_fields_guide(record_type: str) -> str:
    """The fields only ``record_type`` has (``describe=[<type>]``), from the registry alone: names, kinds, fixed values,
    meanings and recipes. No value from data, so it needs no access check."""
    lines = [f"Fields of {record_type} records (use them in where, group_by and describe like any field):"]
    for f in FIELDS.values():
        if f.lazy and f.record_types is not None and record_type in f.record_types:
            values = f" ({', '.join(f.values)})" if f.values else ""
            meaning = _MATCHED_WHOLE.get(f.name, f.description)
            lines.append(f"- {f.name}: {f.kind.value}{values}{', several per record' if f.multi else ''}; {meaning}")
    return "\n".join([*lines, *_TYPE_NOTES.get(record_type, ())])


def work_guide() -> str:
    """What the model needs to ask about tickets, projects, releases and iterations, from the registry."""
    return (
        "record_type TICKET is an issue, ticket, task or story from a tracker or help desk; "
        "item_type is the type the source stores (EPIC, FEATURE, STORY, ...). state_category is the source's "
        f"status mapped to one category: {', '.join(c.value for c in StateCategory)}; everyday \"open\" (not done) is "
        f"{', '.join(_NOT_DONE)} together. {', '.join(LIST_FIELDS)} "
        "hold several values: \"in\" matches any. PROJECT, RELEASE and ITERATION records carry project_status, "
        "health, progress (0-1), start_date, target_date, completed."
    )


def added_conditions_text() -> str:
    """The conditions extensions added, as the where description lists them."""
    return "".join(f"{ext.description}, " for ext in registry().conditions.values())


def aggregate_ops() -> list[str]:
    return ["count", "sum", "min", "max", "avg", *registry().aggregates]


def added_aggregates_text() -> str:
    return "".join(f" {ext.description}" for ext in registry().aggregates.values())


def _resolve_ids(query: RecordQuery, state: ChatState) -> None:
    """Ids the model copied from earlier output may be shortened; resolve them in place."""
    shortener = get_record_id_shortener_if_enabled(state)
    if shortener is None:
        return
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition) and cond.person.ids:
            cond.person.ids = [shortener.resolve(i) for i in cond.person.ids]
        elif isinstance(cond, OrganizationCondition):
            cond.organization.ids = [shortener.resolve(i) for i in cond.organization.ids]
        elif isinstance(cond, LinkCondition):
            cond.linked_to.ids = [shortener.resolve(i) for i in cond.linked_to.ids]
        elif isinstance(cond, EntityCondition):
            cond.entity.id = shortener.resolve(cond.entity.id)
        elif isinstance(cond, ExtensionCondition):
            ext = registry().conditions[cond.name]
            cond.value = ext.with_record_ids(cond.value, [shortener.resolve(i) for i in ext.record_ids(cond.value)])
        elif walks_to_parent(cond) or (_names_containers(cond) and cond.in_):
            cond.in_ = [shortener.resolve(i) for i in cond.in_ or ()]


def _names_containers(cond: Condition) -> bool:
    return isinstance(cond, FieldCondition) and cond.field == "container"


# Every writer gives a record and a container a UUID.
_ID_FORM = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _record_ids(cond: Condition) -> tuple[str, list[str]]:
    """The name of a condition that takes record ids and the ids it was given; no name for any other condition."""
    if walks_to_parent(cond):
        return "parent", list(cond.in_ or ())
    if isinstance(cond, LinkCondition):
        return "linked_to", cond.linked_to.ids
    if isinstance(cond, ExtensionCondition):
        return cond.name, registry().conditions[cond.name].record_ids(cond.value)
    return "", []


def _not_ids(conditions: list[Condition]) -> str | None:
    """The refusal of a name, key or link where a condition takes ids, by its form alone (``CONTAINER_TAKES_IDS``)."""
    for cond in conditions:
        if _names_containers(cond) and not all(map(_ID_FORM.fullmatch, cond.in_ or ())):
            return CONTAINER_TAKES_IDS
        name, ids = _record_ids(cond)
        if not all(map(_ID_FORM.fullmatch, ids)):
            return RECORDS_TAKE_IDS.format(condition=name)
    return None


def _container_for_record(state: ChatState, context: EntityAccessContext, conditions: list[Condition]) -> str | None:
    """The refusal of a container's id in ``inside`` or ``parent``, which walk down from records. Only of one the asker can
    open or this turn showed them; any other id that is no record's reads as one that names nothing."""
    shown = state.get(RECORD_SCOPED_ENTITY_CACHE_KEY) or {}
    for name, ids in map(_record_ids, conditions):
        for i in ids if name in ("inside", "parent") else ():
            if i in context.app_ids:
                return SOURCE_NOT_A_RECORD.format(id=i, condition=name)
            if i in context.record_group_ids or shown.get(i) == RECORD_GROUP_ENTITY_TYPE:
                return CONTAINER_NOT_A_RECORD.format(id=i, condition=name)
    return None


def _errors(exc: ValidationError) -> str:
    seen: list[str] = []
    for err in exc.errors():
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        if msg not in seen:
            seen.append(msg)
    text = "Invalid query: " + "; ".join(seen[:5])
    # A word with no field is a topic: the model retries with it as text, never drops it or reaches for a neighbouring field.
    if any(m.startswith("unknown field") or " has no value " in m for m in seen):
        text += UNKNOWN_FIELD_HINT
    return text


class _Reply:
    """Whether the reply may tell of a record nothing names (``note_unnamed``). Said once it is over, however it ends: a
    refusal, a failure and a call that was cancelled leave it as it stood."""

    unnamed = False


async def execute_find_records(
    state: ChatState, *, sources: list[str] | None = None, **args: Any,  # noqa: ANN401
) -> tuple[bool, str]:
    """``sources`` (not a tool parameter) are app or knowledge-base ids, as
    find_records_by_value took them: apps narrow the connectors read, and
    without an app among them they are containers."""
    reply = _Reply()
    try:
        return await _find_records(state, reply, sources=sources, **args)
    finally:
        if reply.unnamed:
            note_unnamed(state)


async def _find_records(
    state: ChatState, reply: _Reply, *, sources: list[str] | None, **args: Any,  # noqa: ANN401
) -> tuple[bool, str]:
    policy = knowledge_graph_policy_in(state)
    if not policy.record_query:
        return False, NOT_ENABLED_MSG
    if not state.get("graph_provider"):
        return False, "Graph provider not available."
    raw = {k: v for k, v in args.items() if v is not None}
    try:
        query = RecordQuery.model_validate(raw)
    except ValidationError as exc:
        return False, _errors(exc)
    if _types_described_only(raw, query):
        # The registry answers; reading records would only add a way to fail.
        return True, "\n".join(type_fields_guide(t) for t in query.described_types)
    conditions = walk_conditions(query.where)
    by_people = any(isinstance(c, (PersonCondition, OrganizationCondition)) for c in conditions)
    if (by_people or (query.group_by and (query.group_by.organization or query.group_by.by_person
                                          or query.group_by.person_role))) and not policy.people_and_companies:
        return False, PEOPLE_NOT_ALLOWED_MSG
    for cond in conditions:
        if isinstance(cond, EntityCondition) and not policy.allows(cond.entity.type):
            return False, f"Entity type {cond.entity.type!r} is not available in this workspace."
    if any(isinstance(c, MentionCondition) for c in conditions) and not policy.named_entities:
        return False, NAMED_ENTITIES_DISABLED_MSG
    # The turn's dates hold for this tool as they do for search: never read from the call's arguments.
    query.hold_to_turn_window(state.get(TURN_TIME_RANGE_STATE_KEY))
    # Every relative date of the query ("today-1d") is read at the request's own time, in the asker's zone.
    anchor = TimeAnchor.current(current_time=state.get("current_time"), timezone=state.get("timezone"))
    query.anchor_time(anchor)
    if query.text is not None and not query.where and not sources:
        return await _text_only(state, query)
    _resolve_ids(query, state)
    if refused := _not_ids(conditions):
        return False, refused
    by_id = _names_by_id(conditions)
    qid = uuid.uuid4().hex[:12]
    try:
        context = await load_entity_access_context(state)
        if refused := _container_for_record(state, context, conditions):
            return False, refused
        # Every answer from here on may tell of records it does not list (totals, groups, values, who a name is), until
        # the end says that it names all of them.
        reply.unnamed = True
        refused, people = await resolve_person_names(state, context, query)
        if refused:
            return True, _not_run(context, refused)
        # One read record by record is not read here: kept, so that the answer says it is missing.
        apart = {a for a in context.by_record_app_ids if not context.never_named(a)}
        apps = [s for s in sources or () if s in context.app_ids | apart]
        if sources and not apps:
            query.where.append(FieldCondition.model_validate({"field": "container", "in": list(sources)}))
        # The question, its holder checks included, answers within one deadline.
        deadline = question_deadline()
        catalog, binding, attribute_lines = None, None, []
        if query.attribute_keys or query.attribute_lookups:
            try:
                catalog = await load_catalog(state, context)
                catalog.require_read(query.attribute_keys)
            except CatalogUnreadable as exc:
                logger.warning("record query %s: attribute catalog not read (%s)", qid, exc)
                if query.attribute_keys:
                    return False, CATALOG_UNREADABLE_MSG
                attribute_lines = [LOOKUP_UNAVAILABLE]
        if catalog is not None and query.attribute_keys:
            try:
                await catalog.confirm(query.attribute_keys, deadline=deadline)
                binding = await bind_held(state, context, catalog, query, apps=apps or None, anchor=anchor,
                                          correlation_id=qid, deadline=deadline)
            except attr.AttributeQueryError as exc:
                return False, _not_usable(context, exc)
            # A people attribute names people as a person condition does: the same policy applies to it, in a
            # condition, a grouping and a summary alike.
            if binding is not None and not policy.people_and_companies and any(
                    d.type is AttributeType.PERSON for d in binding.definitions.values()):
                return await _once_held(state, context, catalog, query, (False, PEOPLE_NOT_ALLOWED_MSG),
                                        apps=apps or None, anchor=anchor, qid=qid, deadline=deadline)
            # Only once every key is bound: a key the asker may not see answers as one that does not exist, whatever
            # names its condition holds, and no person or record is looked up for it.
            try:
                # Before the engine's own time starts: a stalled person read must not hold the question past its end.
                async with asyncio.timeout(max(0.0, deadline - clock.monotonic())):
                    refused, named_people = await resolve_attribute_words(state, context, query, binding)
            except TimeoutError as exc:
                raise EntityAccessError("person lookup failed") from exc
            except QueryNotRunnable as exc:
                return await _once_held(state, context, catalog, query, (False, str(exc)),
                                        apps=apps or None, anchor=anchor, qid=qid, deadline=deadline)
            if refused:
                return await _once_held(state, context, catalog, query, (True, _not_run(context, refused)),
                                        apps=apps or None, anchor=anchor, qid=qid, deadline=deadline)
            people = {**people, **named_people}
        passages: dict[str, list[str]] = {}
        names = _people_names(people)
        remembered = _remembered_entities(state, query, names)
        # Beside the engine, so it adds no wait of its own; a pure describe has nothing to recall.
        recall_task = None if _no_recall(query) else start_search(
            query, names, _search(state, context, passages),
            add_names=(lambda: _add_current_names(state, context, remembered, names)) if remembered else None,
        )
        try:
            result = await run_record_query(state["graph_provider"], context, query, apps=apps or None,
                                            correlation_id=qid, user_id=knowledge_user_id_of(state),
                                            people_and_companies=policy.people_and_companies,
                                            attributes=binding, anchor=anchor,
                                            deadline_seconds=max(0.0, deadline - clock.monotonic()),
                                            rows_in_order=MAX_ROWS_OF_LIST if _may_offer_list(state, query) else 0)
            caller_note = await _caller_note(state, context, query, result, apps=apps or None, correlation_id=qid,
                                             people_and_companies=policy.people_and_companies)
            left_out, left_out_ids = [], frozenset()
            for count_left_out in (_open_left_out, _issues_left_out):
                line, ids = await count_left_out(state, context, query, result, apps=apps or None, correlation_id=qid,
                                                 people_and_companies=policy.people_and_companies, attributes=binding,
                                                 anchor=anchor, deadline=deadline)
                left_out += [line] if line else []
                left_out_ids = None if ids is None or left_out_ids is None else left_out_ids | ids
            if catalog is not None:
                attribute_lines += await _attribute_lines(state, context, catalog, binding, query, result,
                                                          apps=apps or None, anchor=anchor, qid=qid, deadline=deadline)
        except BaseException:
            if recall_task is not None:
                # Also marks a search that already failed as read, so the loop never logs it as never retrieved.
                recall_task.cancel()
            raise
    except QueryNotRunnable as exc:
        return False, str(exc)
    except attr.AttributeQueryError as exc:
        # Raised before any figure is shown: a key no record the asker reads holds answers as one that does not exist.
        return False, _not_usable(context, exc)
    except CoverageUnavailable as exc:
        # Read as "nothing indexed", every key of the connector would answer unknown and a total would look complete.
        log_event(logger, "record_query.coverage_unreadable", level=logging.WARNING, query_id=qid,
                  connector_id=exc.connector_id, error_class=type(exc.__cause__).__name__)
        return False, await _unread_answer(state, context, catalog, query, COVERAGE_UNREADABLE_MSG, apps=apps or None,
                                           anchor=anchor, qid=qid, deadline=deadline)
    except CatalogUnreadable as exc:
        # A definition the store could not confirm is never served from the process's cached copy.
        log_event(logger, "record_query.catalog_unconfirmed", level=logging.WARNING, query_id=qid,
                  error_class=type(exc.__cause__).__name__)
        return False, await _unread_answer(state, context, catalog, query, CATALOG_UNREADABLE_MSG, apps=apps or None,
                                           anchor=anchor, qid=qid, deadline=deadline)
    except EntityAccessError:
        logger.warning("find_records failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG
    if by_id and not result.total:
        # An id whose records the user cannot read must read as an id that names nothing:
        # "approximate" would say the scan stopped among its unreadable candidates, and so would the stopped lines.
        result.approximate = False
        result.stopped_before_any = False
        result.page_stopped = False
    recall = None if _no_recall(query) else await finish_recall(
        state["graph_provider"], context, result, recall_task, correlation_id=qid,
        people_and_companies=policy.people_and_companies, attributes=binding,
    )
    if result.not_classified and state.get("config_service") is not None:
        # As a search does: records this query met that wait for classification
        # are classified in the background (only with the Labs flag on), so the
        # next query can decide them.
        classify_on_first_use_later(
            {"records": result.not_classified}, context.org_id, state["config_service"], logger,
        )
    told = _told_ids(state, query, result, people, recall, left_out_ids) if not (caller_note or attribute_lines) else None
    reply.unnamed = told is None
    if told is not None:
        remember_tallied(state, told)
    # Totals, sums and groups tell what every matched record holds, listed or not.
    note_shown(records=sorted(result.matched_ids if told is None else told))
    keys = [r["record_id"] for r in result.rows if r.get("record_id")]
    if keys:
        remember_record_ids(state, keys, names={r["record_id"]: r.get("title") or "" for r in result.rows})
        note_retrieved_by(state, "entity", graph_record_refs([{"_key": k} for k in keys]))
    ranked = await _run_text(state, context, query, result, qid)
    # Rows beside the page are named as the page's are, in their own bounded time as the engine names its own.
    naming_s = max(NAMING_FLOOR_SECONDS, deadline - clock.monotonic())
    if ranked:
        try:
            async with asyncio.timeout(naming_s):
                result.ranked = ranked = await attribute_refs.name_views(state["graph_provider"], context, binding, ranked)
        except attribute_refs.TooManyPeople:
            return False, TOO_MANY_PEOPLE_MSG
        except (TimeoutError, EntityAccessError):
            logger.warning("record query %s: naming the ranked rows failed", qid, exc_info=True)
            return False, LOOKUP_FAILED_MSG
    shown = (recall.possible if recall else [])[:MAX_POSSIBLE_SHOWN]
    # Each row is cited for the facts it shows, as navigate and list_files cite
    # theirs; totals and groups are computed, not quoted, so they get none.
    possible = [row_view(r, context.app_names, query) for r in shown]
    if possible:
        try:
            async with asyncio.timeout(naming_s):
                possible = await attribute_refs.name_views(state["graph_provider"], context, binding, possible)
        except (attribute_refs.TooManyPeople, TimeoutError, EntityAccessError) as exc:
            # The recall check is advisory: its rows unnamed, it did not run, and the exact answer stands.
            log_event(logger, "record_query.recall.naming_failed", level=logging.WARNING, query_id=qid,
                      error_class=type(exc).__name__)
            if recall is not None:
                recall = dataclasses.replace(recall, ran=False, failed=True, possible=[])
            shown, possible = [], []
    judged = None
    if shown and judge_module.JUDGE_ENABLED:
        try:
            # The judge reads a row as the answer shows it: people and records named, enum options by label.
            judge_names = await _judge_names(state, context, binding, names, qid, naming_s)
            judged = await _judge(state, query, people, judge_names, shown, passages, qid, context.app_names, binding,
                                  views={str(r.get("_key")): v for r, v in zip(shown, possible, strict=True)})
        except Exception as exc:  # the judge is advisory: its failure never fails the call
            logger.warning("record query %s judge: did not run (%s)", qid, type(exc).__name__)
            judged = JudgeOutcome(error=type(exc).__name__)
    if judged is not None and judged.ran:
        kept = [judged.of(str(r.get("_key"))) is not Verdict.CONTRADICTS for r in shown]
        shown = [r for r, k in zip(shown, kept, strict=True) if k]
        possible = [v for v, k in zip(possible, kept, strict=True) if k]
    if possible:
        remember_record_ids(state, [r["record_id"] for r in possible],
                            names={r["record_id"]: r.get("title") or "" for r in possible})
        note_retrieved_by(state, "search", graph_record_refs([{"_key": r["record_id"]} for r in possible]))
    cite_refs = await cite_listed_records(
        state, state["graph_provider"], context.org_id,
        {r["record_id"]: row_facts(r) for r in [*result.rows, *ranked, *possible] if r.get("record_id")},
    )
    return True, render(query, result, shortener=get_record_id_shortener_if_enabled(state), cite_refs=cite_refs,
                        scope_note=limited_scope_note(context), people=people, recall=recall, possible=possible,
                        judged=judged, caller_note=caller_note, left_out=left_out, attribute_lines=attribute_lines,
                        attributes=binding, anchor=anchor if attr.relative_bounds(query) else None,
                        list_offer=_list_offer(state, context, query, result, cite_refs))


def _may_offer_list(state: ChatState, query: RecordQuery) -> bool:
    """Whether the answer may list all matches of ``query``: a first page of rows in a run the server writes lists for."""
    return server_lists_in(state) is not None and query.limit > 0 and query.cursor is None and query.text is None


def _list_offer(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, cite_refs: Mapping[str, str],
) -> str:
    """The line that lets the answer list every match (``server_lists``). Its rows are the ones this query decided for
    this asker; one that the answer then shows is cited and noted as read, as a row of the page is. None where the rows of
    the page could not be cited: the server writes no row without its citation, and the model lists what it was shown."""
    if not result.in_order or not any(r.get("record_id") in cite_refs for r in result.rows):
        return ""

    async def cite(rows: list[dict[str, Any]]) -> dict[str, str]:
        refs = await cite_listed_records(
            state, state["graph_provider"], context.org_id,
            {r["record_id"]: row_facts(r) for r in rows if r.get("record_id")},
        )
        remember_record_ids(state, list(refs), names={r["record_id"]: r.get("title") or "" for r in rows if r.get("record_id") in refs})
        note_retrieved_by(state, "entity", graph_record_refs([{"_key": rid} for rid in refs]))
        return refs

    return offer_list(
        state, rows=result.in_order, record_ids=[str(r["_key"]) for r in result.in_order], total=result.total,
        view=lambda row: row_view(row, context.app_names, query), cite=cite,
    )


def _told_ids(
    state: ChatState, query: RecordQuery, result: RecordQueryResult, people: Mapping[str, str],
    recall: RecallCheck | None, left_out_ids: frozenset[str] | None,
) -> frozenset[str] | None:
    """Every record the reply rests on, its figures' and its possible matches', shown or not. None where a line may rest on
    one that is not named, or where the answer's list can't hold them all."""
    if result.told_ids is None or left_out_ids is None or not _people_on_matches(
            query, result, people, asker_email=str(state.get("user_email") or "")):
        return None
    told = result.told_ids | left_out_ids | {str(row["_key"]) for row in (recall.possible if recall is not None else ())}
    return told if len(told.union(state.get(TALLIED_STATE_KEY) or ())) <= MAX_SOURCES_READ else None


def _people_on_matches(
    query: RecordQuery, result: RecordQueryResult, people: Mapping[str, str], *, asker_email: str = "",
) -> bool:
    """Whether each person the reply names in full is the one who asked, or stands on every record that matched. Who has no
    match beside them was found on a record nothing names."""
    from app.agents.actions.knowledge_graph.ops import people as people_op

    email = asker_email.strip().casefold()
    required = _required(query.where)
    asked = [c for c in walk_conditions(query.where) if isinstance(c, PersonCondition) and c.person.name is not None]
    return all(
        any(SELF_ID in (c.person.ids or ()) or (result.total and id(c) in required)
            for c in asked if str(c.person.name).casefold() == name.casefold())
        for name in people if not (name.casefold() in people_op.SELF_NAMES or (email and name.casefold() == email))
    )


async def _unread_answer(
    state: ChatState, context: EntityAccessContext, catalog: Any, query: RecordQuery, unread: str, *,  # noqa: ANN401
    apps: list[str] | None, anchor: TimeAnchor, qid: str, deadline: float,
) -> str:
    """The answer to a question whose coverage or catalog read failed. "Could not be read" would tell a declared key
    from one that does not exist, so it is said only once a readable record is shown to hold every key the question
    names; otherwise the answer is the holder check's, the same with or without the failure. The check reads neither
    coverage nor the store's catalog (``Catalog.holder_binding``)."""
    try:
        await require_held(state, context, catalog, query.attribute_keys, apps=apps, anchor=anchor,
                           correlation_id=qid, deadline=deadline, narrowing=narrowing_of(query))
    except attr.AttributeQueryError as exc:
        return _not_usable(context, exc)
    except QueryNotRunnable as exc:
        return str(exc)
    except EntityAccessError:
        logger.warning("find_records failed", exc_info=True)
        return LOOKUP_FAILED_MSG
    return unread


async def _attribute_lines(
    state: ChatState, context: EntityAccessContext, catalog: Any, binding: attr.AttributeBinding | None,  # noqa: ANN401
    query: RecordQuery, result: RecordQueryResult, *, apps: list[str] | None, anchor: TimeAnchor, qid: str,
    deadline: float,
) -> list[str]:
    """The lazy holder check of the keys the query reads, then ``describe``'s attribute lines and, when nothing matched,
    the values each attribute condition could have matched."""
    if binding is not None:
        await check_visible(state, context, catalog, query, result.total, apps=apps, anchor=anchor, correlation_id=qid,
                            deadline=deadline)
    lines: list[str] = []
    if query.attribute_lookups or any(k in catalog.definitions for k in query.describe):
        lines += await describe_lines(state, context, catalog, query, apps=apps, anchor=anchor, correlation_id=qid,
                                      deadline=deadline)
    if binding is not None and not result.total and not result.approximate:
        lines += await unmatched_value_lines(state, context, catalog, query, apps=apps, anchor=anchor,
                                             correlation_id=qid, deadline=deadline)
    return lines


class _TextSearcher:
    """The text step's searches: the search tool's retrieval calls, within the turn's scope and the knowledge reader's
    permissions, the reader the access check admitted the matches under (``knowledge_user_id_of``).

    A search narrowed to the matches is held to the turn's people and dates by the matches. One over the whole scope
    carries them as the search tool does: the turn's people and dates in the hybrid search; a keyword lookup, which
    takes neither, is refused under them (``ScopeLookupRefused``)."""

    def __init__(self, state: ChatState, org_id: str) -> None:
        self.retrieval = state.get("retrieval_service")
        if self.retrieval is None:
            raise RuntimeError("retrieval service not available")
        self.org_id, self.user_id = org_id, knowledge_user_id_of(state)
        self.groups = _search_groups(state)
        self.people = {k: v for k, v in turn_record_filters(state.get("filters")).items() if v}
        self.time_range = turn_window(state)
        self.self_user_id = token_user_id_of(state)

    def exact_cap(self) -> int:
        return self.retrieval.vector_db_service.exact_search_max_points()

    async def count_points(self, virtual_record_ids: list[str]) -> int:
        return await self.retrieval.count_record_points(self.org_id, self.user_id, virtual_record_ids)

    async def hybrid(
        self, query: str, virtual_record_ids: list[str] | None, *, exact: bool, limit: int,
        dense_by: float | None = None,
    ) -> Hits:
        turn: dict[str, Any] = {} if virtual_record_ids is not None else {
            "time_range": self.time_range, "people_self_user_id": self.self_user_id,
        }
        groups = {**self.groups, **(self.people if virtual_record_ids is None else {})}
        found = await self.retrieval.search_with_filters(
            queries=[query], org_id=self.org_id, user_id=self.user_id, limit=limit, filter_groups=groups,
            virtual_record_ids_from_tool=virtual_record_ids, exact=exact, dense_wait_seconds=TEXT_EMBED_WAIT_SECONDS,
            dense_by=dense_by, **turn,
        )
        if not isinstance(found, dict):
            return Hits([], "failed")
        if found.get("denseLate"):
            return Hits([], "timeout")
        if refused := found.get("exactRefused"):
            # Only "more points than the exact scan reads" says anything about the size; busy or unsupported is no ranking.
            return Hits([], {EXACT_TOO_MANY: "refused", EXACT_BUSY: "busy"}.get(refused, "failed"))
        if found.get("status") not in _ANSWERED:
            return Hits([], "failed")
        if found.get("searchDegraded") or found.get("searchIncomplete") or found.get("narrowingIncomplete"):
            return Hits([], "degraded")
        pairs = []
        for hit in found.get("searchResults") or []:
            meta = (hit.get("metadata") or {}) if isinstance(hit, dict) else {}
            if meta.get("recordId") or meta.get("virtualRecordId"):
                pairs.append((str(meta.get("recordId") or ""), str(meta.get("virtualRecordId") or "")))
        return Hits(pairs, words_only=bool(found.get("sparseOnly")))

    async def lexical(self, word: str, virtual_record_ids: list[str] | None) -> LexicalSearchResult:
        if virtual_record_ids is None and (self.people or self.time_range):
            raise ScopeLookupRefused
        return await self.retrieval.search_lexical(
            [word], self.user_id, self.org_id, filter_groups=dict(self.groups), limit=INDEX_CANDIDATE_CHUNKS,
            virtual_record_ids=virtual_record_ids,
        )


# A search that ran: hits, or none because nothing in scope matched.
_ANSWERED = frozenset(s.value for s in (
    Status.SUCCESS, Status.EMPTY_RESPONSE, Status.ACCESSIBLE_RECORDS_NOT_FOUND, Status.SELECTION_EMPTY))


def _search_groups(state: ChatState) -> dict[str, Any]:
    """The search tool's scope for this turn, as ``search_with_filters`` takes it."""
    filters = state.get("filters") or {}
    groups: dict[str, Any] = dict(search_scope(state).to_filter_groups())
    if filters.get(STRICT_SCOPE_FILTER_KEY):
        groups[STRICT_SCOPE_FILTER_KEY] = True
    if filters.get("entityFilters"):
        groups["entityFilters"] = filters["entityFilters"]
    return groups


def _ranked_limit(query: RecordQuery) -> int:
    return query.limit or _RANKED_WHEN_NO_PAGE


async def _run_text(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, qid: str,
) -> list[dict[str, Any]]:
    """The text step over the engine's matches; fills the result's text fields and returns the ranked rows to show. A cursor page
    continues a query whose first page ran it."""
    if query.text is None or query.cursor:
        return []
    matches = [Match(str(r["_key"]), str(r["virtualRecordId"]) if r.get("virtualRecordId") else None,
                     has_searchable_text(r)) for r in result.matched_rows]
    if matches and not any(m.indexed for m in matches):
        # Nothing to search: "0 contain" would read as a finding.
        _keep_outcome(result, TextOutcome(TextStep.DID_NOT_RUN, reason="no_searchable_text"), [])
        return []
    try:
        searcher = _TextSearcher(state, context.org_id)
    except RuntimeError:
        outcome = TextOutcome(TextStep.DID_NOT_RUN, reason="failed")
    else:
        outcome = await run_text_step(query.text, matches, searcher, approximate=result.approximate,
                                      limit=_ranked_limit(query), correlation_id=qid)
    by_id = {str(r["_key"]): r for r in result.matched_rows}
    rows = [row_view(by_id[i], context.app_names, query) for i in outcome.ranked if i in by_id]
    _keep_outcome(result, outcome, rows)
    if rows:
        remember_record_ids(state, [r["record_id"] for r in rows], names={r["record_id"]: r.get("title") or "" for r in rows})
        note_retrieved_by(state, "search", graph_record_refs([{"_key": r["record_id"]} for r in rows]))
    return rows


def _keep_outcome(result: RecordQueryResult, outcome: TextOutcome, rows: list[dict[str, Any]]) -> None:
    # ``no_searchable_text`` stays the engine's: counted over every admitted match, a record with no virtual record included.
    result.ranked, result.contains = rows, outcome.contains
    result.ranked_within = outcome.ranked_within.value if outcome.ranked_within else None
    result.text_step, result.text_step_reason = outcome.step.value, outcome.reason


async def _text_only(state: ChatState, query: RecordQuery) -> tuple[bool, str]:
    """No filter: the text ranks the records the user can open and each phrase is looked up among them. Nothing here is a count
    of matches; a phrase count is "at least" unless its lookup returned every passage holding the phrase's word."""
    try:
        context = await load_entity_access_context(state)
    except EntityAccessError:
        logger.warning("find_records failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG
    qid = uuid.uuid4().hex[:12]
    result = RecordQueryResult(total=0)
    try:
        searcher = _TextSearcher(state, context.org_id)
    except RuntimeError:
        outcome = TextOutcome(TextStep.DID_NOT_RUN, reason="failed")
    else:
        keep = _phrase_holders_shown(state, context) if leaves_out_archived(query) else None
        outcome = await run_text_step(query.text, None, searcher, limit=_ranked_limit(query), correlation_id=qid,
                                      keep_holders=keep)
    try:
        records = await _records_by_id(state, context, outcome.ranked)
    except Exception:  # without the rows the archived ones cannot be told apart, so nothing is listed
        logger.warning("find_records text rows: read failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG
    # The policy the main query applies: a request without people and companies shows neither, whichever path ran.
    people = knowledge_graph_policy_in(state).people_and_companies
    # Left out as the counted route leaves them out, after ranking so the order is search's.
    listed, archived = split_archived(query, [records[i] for i in outcome.ranked if i in records])
    if archived:
        result.notes.append(archived_not_listed([str(r.get("recordType") or "") for r in archived]))
        remember_tallied(state, [str(r["_key"]) for r in archived])
        note_shown(records=[str(r["_key"]) for r in archived])
    rows = [row_view(r if people else without_people(r), context.app_names) for r in listed]
    _keep_outcome(result, outcome, rows)
    if outcome.contains:
        note_unnamed(state)  # how many records hold a phrase, those not listed too
    if rows:
        remember_record_ids(state, [r["record_id"] for r in rows], names={r["record_id"]: r.get("title") or "" for r in rows})
        note_retrieved_by(state, "search", graph_record_refs([{"_key": r["record_id"]} for r in rows]))
    cite_refs = await cite_listed_records(
        state, state["graph_provider"], context.org_id, {r["record_id"]: row_facts(r) for r in rows if r.get("record_id")},
    )
    return True, render_text_only(query, result, shortener=get_record_id_shortener_if_enabled(state), cite_refs=cite_refs,
                                  scope_note="\n".join(filter(None, (
                                      limited_scope_note(context), SOURCES_LEFT_OUT_NOTE if context.leaves_out else ""))))


async def _records_by_id(state: ChatState, context: EntityAccessContext, ids: list[str]) -> dict[str, dict[str, Any]]:
    """The rows of records search returned, read as the record query reads rows. The search checked them, and they
    pass the access check again here: a record fact is read only with its proof. A failed check or read raises: a
    record listed without its row could be one the answer leaves out."""
    if not ids:
        return {}
    proof = await admit(state["graph_provider"], context, ids)
    if not proof.ids:
        return {}
    rows = await state["graph_provider"].get_record_query_rows(context.org_id, admitted=proof, pushdown={})
    return {str(r["_key"]): r for r in rows}


def _phrase_holders_shown(state: ChatState, context: EntityAccessContext) -> Callable[[set[str]], Awaitable[set[str]]]:
    """For a phrase counted over the user's scope: of the virtual records holding it, those held by a live record the user
    can open that the answer does not leave out as archived. A text whose only readable holders are archived is not counted,
    as the ranking does not list them."""
    graph = state["graph_provider"]

    async def keep(virtual_record_ids: set[str]) -> set[str]:
        holders = await graph.get_virtual_record_holders(sorted(virtual_record_ids), context.org_id)
        ids = sorted({str(h["id"]) for held in holders.values() for h in held if not h.get("isDeleted")})
        rows = await _records_by_id(state, context, ids)
        shown = {i for i, row in rows.items() if not is_archived(row)}
        return {v for v, held in holders.items() if any(str(h["id"]) in shown for h in held)}

    return keep


def _asks_for_caller(query: RecordQuery) -> bool:
    return any(isinstance(c, PersonCondition) and SELF_ID in (c.person.ids or ()) for c in query.where)


async def _caller_note(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, *,
    apps: list[str] | None, correlation_id: str, people_and_companies: bool,
) -> str:
    """For an empty listing by the caller, whether they hold any role on a
    readable record at all: counted by the engine, so through the same access check. Nothing where that is not known: a
    source was not read, or the count stopped."""
    if result.total or result.approximate or not _asks_for_caller(query):
        return ""
    anyone = RecordQuery.model_validate({"where": [{"person": {"ids": [SELF_ID]}}]})
    # With the turn's dates holding the query, an empty answer may be the dates', so the caller's roles are counted.
    if not query.turn_window and [c.model_dump(exclude_none=True) for c in query.where] == [
        c.model_dump(exclude_none=True) for c in anyone.where
    ]:
        return "" if result.sources_left_out else CALLER_HOLDS_NONE_MSG
    try:
        held = await run_record_query(state["graph_provider"], context, anyone, apps=apps,
                                      correlation_id=correlation_id, user_id=knowledge_user_id_of(state),
                                      people_and_companies=people_and_companies, pointers=False)
    except EntityAccessError:  # the note is advisory: it never turns a completed listing into a failed lookup
        logger.warning("record query %s caller note: did not run", correlation_id)
        return ""
    more = held.approximate or held.sources_left_out
    if not held.total:
        return "" if more else CALLER_HOLDS_NONE_MSG
    holds = CALLER_HOLDS_AT_LEAST_MSG if more else CALLER_HOLDS_OTHER_MSG
    return (CALLER_HOLDS_READ_MSG if result.sources_left_out else holds).format(n=held.total)


def _states_left_out(cond: Condition) -> list[str]:
    """The states of work not done that ``cond`` leaves out, where it reads as asking for all of them: it names ``open`` alone,
    or two of the three. One that names not_started or in_progress alone means just that."""
    if not isinstance(cond, FieldCondition) or cond.field != STATE_CATEGORY:
        return []
    named = [s for s in _NOT_DONE if s in (cond.in_ or ())]
    return [s for s in _NOT_DONE if s not in named] if len(named) == 2 or named == [StateCategory.OPEN.value] else []


async def _count_with(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, *,
    instead_of: Condition, conditions: Sequence[Condition], by: str, top: int, apps: list[str] | None, correlation_id: str,
    people_and_companies: bool, attributes: attr.AttributeBinding | None, anchor: TimeAnchor, deadline: float,
) -> RecordQueryResult | None:
    """A second count of ``query`` with ``conditions`` in the place of ``instead_of``, grouped by the field ``by``: by the
    engine, so through the same access check. None on a later page, beside a count that stopped, and where it did not run."""
    if query.cursor or result.approximate or clock.monotonic() >= deadline:
        return None
    others = query.model_copy(update={
        "where": [new for c in query.where for new in (conditions if c is instead_of else (c,))],
        "group_by": GroupBy(field=by), "top": top, "aggregate": Aggregate(), "limit": 0, "text": None,
        # Archived records are counted when the question counts them, wherever it names the field.
        "describe": [] if leaves_out_archived(query) else [CONTENT_STATE],
    })
    try:
        return await run_record_query(
            state["graph_provider"], context, others, apps=apps, correlation_id=correlation_id,
            user_id=knowledge_user_id_of(state), people_and_companies=people_and_companies, attributes=attributes,
            anchor=anchor, deadline_seconds=deadline - clock.monotonic(), pointers=False,
        )
    except (EntityAccessError, QueryNotRunnable):  # advice: it never turns a finished count into a failed lookup
        logger.warning("record query %s count by %s of what is left out: did not run", correlation_id, by)
        return None


async def _open_left_out(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, **run: Any,  # noqa: ANN401
) -> tuple[str, frozenset[str] | None]:
    """How many records meet the question's other conditions in a state of work not done that it leaves out
    (``_states_left_out``). With them, those records: None where the count may rest on more."""
    asked = next((c for c in query.where if _states_left_out(c)), None)
    if asked is None:
        return "", frozenset()
    found = await _count_with(state, context, query, result, instead_of=asked, by=STATE_CATEGORY, top=len(_NOT_DONE),
                              conditions=[FieldCondition.model_validate({"field": STATE_CATEGORY, "in": _states_left_out(asked)})],
                              **run)
    if found is None or not found.groups:
        return "", frozenset()
    least = found.approximate or (found.sources_left_out and not _unbounded(found))
    counts = [f"{count_text(g.count, complete=not least)} {g.key}" for g in found.groups]
    return OPEN_LEFT_OUT.format(counts=", ".join(counts)), None if found.told_ids is None else found.matched_ids


def _asks_for_all_issues(cond: Condition) -> bool:
    """Whether ``cond`` names the type ISSUE, alone or with the sub-issues, as a question for all issues does."""
    if not isinstance(cond, FieldCondition) or cond.field != "item_type":
        return False
    named = {re.sub(r"[\s-]+", "_", value.strip()).upper() for value in cond.in_ or ()}
    return ItemType.ISSUE.value in named and named <= {ItemType.ISSUE.value, ItemType.SUB_ISSUE.value}


async def _issues_left_out(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, **run: Any,  # noqa: ANN401
) -> tuple[str, frozenset[str] | None]:
    """How many tickets of other types meet the other conditions of a question that reads as asking for all issues
    (``_asks_for_all_issues``). With them, those records, as ``_open_left_out``. Nothing where that count stopped early."""
    asked = next((c for c in query.where if _asks_for_all_issues(c)), None)
    if asked is None:
        return "", frozenset()
    tickets = FieldCondition.model_validate({"field": "record_type", "in": [RecordType.TICKET.value]})
    found = await _count_with(state, context, query, result, instead_of=asked, by="item_type", top=_KINDS_NAMED,
                              conditions=[tickets, Not.model_validate({"not": asked})], **run)
    if found is None or found.approximate or not (found.total or found.unjudged):
        return "", frozenset()
    counts = [f"{g.count} {g.key}" for g in found.groups]
    if rest := found.total - sum(g.count for g in found.groups):
        counts.append(f"{rest} of {'another or ' if counts else ''}no type")
    # Why this count is not exact, as the total says it of its own: one can be exact beside the other.
    undecided = [f"{found.unjudged} could not be judged"] if found.unjudged else []
    said = "; ".join([*([", ".join(counts)] if counts else []), *undecided, *found.not_exact])
    ids = found.told_ids if found.told_ids is None or undecided else found.matched_ids
    return ISSUES_LEFT_OUT.format(n=found.total, counts=said), ids


def _names_by_id(conditions: list[Any]) -> bool:
    """Whether the caller named a person, organisation, entity or linked record
    by id; a person given by name is resolved later, and only to someone shown."""
    by_id = (OrganizationCondition, EntityCondition, LinkCondition, ExtensionCondition)
    return any((isinstance(c, PersonCondition) and c.person.ids) or isinstance(c, by_id) or walks_to_parent(c)
               for c in conditions)


def _types_described_only(raw: dict[str, Any], query: RecordQuery) -> bool:
    """Whether the call asks for nothing but the fields of record types: no condition, grouping, text, page or rows."""
    return (bool(query.describe) and len(query.described_types) == len(query.describe)
            and set(raw) <= {"describe", "limit"} and ("limit" not in raw or query.limit == 0))


def _no_recall(query: RecordQuery) -> bool:
    """A pure describe has nothing to recall, and a cursor page continues a
    query whose first page already ran the check: searching again would
    cost a call and list the same possible matches again."""
    describe_only = (bool(query.describe) and query.limit == 0 and query.aggregate.op == "count"
                     and query.group_by is None)
    return describe_only or bool(query.cursor)


def _people_names(people: Mapping[str, str]) -> dict[str, str]:
    """The people named back in this call, by the name asked."""
    return {asked: label.split(" (", 1)[0] for asked, label in people.items() if not label.startswith(NO_ONE_LABEL)}


def _remembered_entities(state: ChatState, query: RecordQuery, names: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """``{id: (type, name)}`` of the entities ``query`` names by id that an earlier search_entities call returned."""
    ids: list[str] = []
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition):
            ids += cond.person.ids or ()
        elif isinstance(cond, OrganizationCondition):
            ids += cond.organization.ids
        elif isinstance(cond, EntityCondition):
            ids.append(cond.entity.id)
    index = state.get(ENTITY_INDEX_CACHE_KEY) or {}
    allowed = knowledge_graph_policy_in(state).entity_types
    found = {i: index[i] for i in dict.fromkeys(ids) if i not in names and isinstance(index.get(i), dict)}
    return {i: (e["type"], str(e["name"])) for i, e in found.items() if e.get("name") and e.get("type") in allowed}


async def _add_current_names(
    state: ChatState, context: EntityAccessContext, remembered: Mapping[str, tuple[str, str]], names: dict[str, str],
) -> None:
    """Add to ``names`` each remembered entity as ``current_entity_name`` gives it. One it gives none for is left out, and
    so are the rest once a lookup fails or their time is over: search and the judge go without those names."""
    allowed = knowledge_graph_policy_in(state).entity_types
    try:
        async with asyncio.timeout(extra_s(NAME_LOOKUP_MIN_SECONDS)):
            # One after the other: the first reads the user's grants, the others reuse them.
            for entity_id, (entity_type, name) in remembered.items():
                now = await current_entity_name(state, context, entity_id, entity_type, name, allowed_types=allowed)
                if now:
                    names[entity_id] = now
    except Exception as exc:
        log_failure(logger, "record_query.remembered_names_unread", exc, level=logging.WARNING, include_error_text=False,
                    org_id=context.org_id)


def _passage_key(record_id: str = "", virtual_id: str = "") -> str:
    return f"vid:{virtual_id}" if virtual_id else record_id


def _search(
    state: ChatState, context: EntityAccessContext, passages: dict[str, list[str]] | None = None,
) -> Any:  # noqa: ANN401
    """The recall check's search: the search tool's retrieval call, within
    the turn's scope and permissions, record ids best first. ``passages``
    collects each hit's text, best first, by record id and by virtual record
    id, for the judge."""
    async def search(text: str, time_range: dict[str, int] | None) -> list[str]:
        retrieval = state.get("retrieval_service")
        if retrieval is None:
            raise RuntimeError("retrieval service not available")
        found = await retrieval.search_with_filters(
            queries=[text], org_id=context.org_id, user_id=knowledge_user_id_of(state),
            limit=RECALL_TOP_K, filter_groups=_search_groups(state), time_range=time_range,
        )
        if not isinstance(found, dict) or found.get("status_code", 200) >= 400:
            raise RuntimeError("search failed")
        by_vid = found.get("virtual_to_record_map") or {}
        hits = [r for r in found.get("searchResults") or [] if isinstance(r, dict)]
        for hit in hits if passages is not None else ():
            meta, content = hit.get("metadata") or {}, hit.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            for key in {_passage_key(str(meta.get("recordId") or "")),
                        _passage_key(virtual_id=str(meta.get("virtualRecordId") or ""))} - {"", "vid:"}:
                passages.setdefault(key, []).append(content)
        ids = [str((r.get("metadata") or {}).get("recordId") or "") for r in hits]
        ids += [str(rec.get("_key") or "") for rec in by_vid.values() if isinstance(rec, dict)]
        return [i for i in dict.fromkeys(ids) if i]

    return search


async def _judge_names(
    state: ChatState, context: EntityAccessContext, binding: attr.AttributeBinding | None, names: Mapping[str, str],
    qid: str, timeout_s: float,
) -> dict[str, str]:
    """``names`` with each id a PERSON or REFERENCE condition was asked in named as the asker may see it: a person
    ``search_entities`` returned by ``current_entity_name``, a record by its title when they can open it. Unnamed, the
    judge would read a passage naming that person or record as naming another and drop a possible match. Any other id
    stays as asked, so no name or title is told for it; a read that fails leaves the rest so, the judge being advisory."""
    out = dict(names)
    if binding is None:
        return out
    shortener = get_record_id_shortener_if_enabled(state)
    index = state.get(ENTITY_INDEX_CACHE_KEY) or {}
    allowed = knowledge_graph_policy_in(state).entity_types
    persons: dict[str, tuple[str, str, str]] = {}
    records: dict[str, str] = {}
    for key, groups in binding.asked.items():
        d = binding.definitions.get(key)
        for word in dict.fromkeys(w.strip() for group in groups for w in group if w.strip()):
            full = shortener.resolve(word) if shortener is not None else word
            entry = index.get(full)
            if (d is not None and d.type is AttributeType.PERSON and isinstance(entry, dict) and entry.get("name")
                    and entry.get("type") in allowed):
                persons[word] = (full, str(entry["type"]), str(entry["name"]))
            elif d is not None and d.type is AttributeType.REFERENCE and _ID_FORM.fullmatch(full):
                records[word] = full
    if not persons and not records:
        return out
    try:
        async with asyncio.timeout(timeout_s):
            for word, (entity_id, entity_type, name) in persons.items():
                if now := await current_entity_name(state, context, entity_id, entity_type, name, allowed_types=allowed):
                    out[word] = now
            if records:
                titles = await attribute_refs.readable_titles(state["graph_provider"], context, records.values())
                out.update({word: titles[i] for word, i in records.items() if i in titles})
    except Exception as exc:
        log_failure(logger, "record_query.judge.names_unread", exc, level=logging.WARNING, include_error_text=False,
                    query_id=qid)
    return out


def _judge_conditions(
    query: RecordQuery, people: Mapping[str, str], names: Mapping[str, str], binding: attr.AttributeBinding | None,
    rows: Iterable[Mapping[str, Any]] = (),
) -> str:
    """The conditions with the names of the ids they hold, for the judge of ``rows``."""
    held: dict[str, set[str]] = {}
    for row in rows:
        for key, value in (row.get(attr.VALUES) or {}).items():
            held.setdefault(key, set()).update(map(str, value) if isinstance(value, list) else [str(value)])
    applied = _applied(query, binding, judged_beside=held)
    named = [f"{i} is {n}" for i, n in names.items() if i and f'"{i}"' in applied]
    named += [f'person "{asked}" is {label}' for asked, label in people.items()]
    return applied + (" (" + "; ".join(named) + ")" if named else "")


async def _judge(
    state: ChatState, query: RecordQuery, people: Mapping[str, str], names: Mapping[str, str], shown: list[dict[str, Any]],
    passages: Mapping[str, list[str]], correlation_id: str, app_names: Mapping[str, str] | None = None,
    binding: attr.AttributeBinding | None = None, views: Mapping[str, dict[str, Any]] | None = None,
) -> JudgeOutcome:
    """The judge over ``shown``, possible matches the access check admitted:
    only their own passages from the user's search are sent. ``views``: each row as the answer lists it, by key."""
    from app.agent_loop_lib.transport.opik_tracing import build_langchain_opik_callbacks

    candidates = []
    for row in shown:
        key = str(row.get("_key") or "")
        own = passages.get(_passage_key(key)) or passages.get(
            _passage_key(virtual_id=str(row.get("virtualRecordId") or ""))) or []
        # The judge reads a row as the answer shows it: enum options by label, never their stored ids.
        view = (views or {}).get(key) or row_view(row, app_names, query)
        known = {k: v for k, v in _with_attributes(view, binding).items() if k != "record_id"}
        candidates.append(Candidate(key, known, judge_module.bounded_passages(own)))

    async def model() -> Any:  # noqa: ANN401
        llm, role = await _judge_model(state)
        logger.info("record query %s judge: model role=%s", correlation_id, role)
        return llm

    try:
        callbacks = build_langchain_opik_callbacks()
    except Exception:  # tracing never blocks the judge
        callbacks = []
    return await judge_module.judge(
        model, _judge_conditions(query, people, names, binding, shown), candidates, correlation_id=correlation_id,
        on_llm_usage=llm_usage_reporter(state, judge_module.USAGE_SOURCE), callbacks=callbacks,
    )


async def _judge_model(state: ChatState) -> tuple[Any, str]:
    """The ``query``-role model at low effort, as search_by_entities' name
    check picks it; the chat's model only when none can be built. Either
    way the call goes out under the identity the route bound for the turn."""
    from app.agents.actions.knowledge_graph.ops.entity_search import (
        VERIFIER_LLM_LOOKUP_SECONDS,
        VERIFIER_LLM_ROLE,
    )
    from app.utils.llm import get_llm_for_role

    config_service = state.get("config_service")
    if config_service is not None:
        try:
            llm, _ = await asyncio.wait_for(
                get_llm_for_role(config_service, VERIFIER_LLM_ROLE, reasoning_effort="low"),
                timeout=VERIFIER_LLM_LOOKUP_SECONDS,
            )
            if llm is not None:
                return llm, VERIFIER_LLM_ROLE
        except Exception as exc:  # the chat's model below keeps the judge running
            logger.info("record query judge: no %s-role model (%s), using the chat's",
                        VERIFIER_LLM_ROLE, type(exc).__name__)
    return state.get("llm"), "chat"


_AGAIN = 'Call knowledgegraph__find_records again with that person\'s email as person.name.'
_IDS_HINT = "To pick a person shown with an id, call knowledgegraph__find_records again with that id in person.ids."
NO_ONE_LABEL = "no one linked to a record you can open"


def _required(conditions: list[Condition]) -> set[int]:
    """The person conditions every match must meet: top level, or inside all_of down from it."""
    out: set[int] = set()
    for cond in conditions:
        if isinstance(cond, PersonCondition):
            out.add(id(cond))
        elif isinstance(cond, AllOf):
            out |= _required(cond.all_of)
    return out


async def resolve_person_names(
    state: ChatState, context: EntityAccessContext, query: RecordQuery,
) -> tuple[str | None, dict[str, str]]:
    """Each person condition given by name gets the ids of the one person it
    names, resolved as find_records_by_person resolves one (``match_people``):
    ``me``, an email, or a full name. Returns a reply instead of running when
    a name names several people who link to readable records (they are
    listed to choose from, never guessed) or none: a name no one has and one
    whose people the user shares no readable record with get the same
    find_records_by_person no-match reply, so neither is run nor told
    apart. That reply is for a person every match needs; one inside any_of
    or not matches nothing (``NO_PERSON_ID``) and the query runs. Also
    returns the label of each person named back, by the name asked."""
    from app.agents.actions.knowledge_graph.ops import people as people_op

    graph, labels = state["graph_provider"], {}
    email = (state.get("user_email") or "").strip()
    # One name in several conditions is one person: resolved once over the edges of every
    # role asked for it, so "assignee or involved" is not refused for lacking an involved record.
    required = _required(query.where)
    by_name: dict[str, list[PersonCondition]] = {}
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition) and not cond.person.ids and cond.person.name is not None:
            by_name.setdefault(cond.person.name.casefold(), []).append(cond)
    for conds in by_name.values():
        asked = conds[0].person.name or ""
        if asked.casefold() in people_op.SELF_NAMES or (email and asked.strip().casefold() == email.casefold()):
            for cond in conds:
                cond.person.ids = [SELF_ID]
            labels[asked] = await _caller_label(state, context)
            continue
        roles = [c.person.role for c in conds]
        edges = list(PERSON_EDGES) if None in roles else list(dict.fromkeys(e for r in roles for e in ROLE_EDGES[r]))
        try:
            shown = await people_op.match_people(state, graph, context, asked, edge_types=edges)
        except ValueError as exc:
            return str(exc), {}
        except EntityAccessError:
            raise
        except Exception as exc:
            raise EntityAccessError("person lookup failed") from exc
        if len(shown) > 1:
            note_unnamed(state)
            return people_op._ambiguous(asked, [group for group, _ in shown], again=_AGAIN, ids_hint=_IDS_HINT), {}
        if not shown and any(id(c) in required for c in conds):
            similar = await similar_members(state, context.org_id, asked)
            return " ".join(filter(None, (people_op._no_match(state, asked, context), similar))), {}
        if not shown:
            labels[asked] = NO_ONE_LABEL
            for cond in conds:
                cond.person.ids = [NO_PERSON_ID]
            continue
        group = shown[0][0]
        labels[asked] = people_op._label(group)
        for cond in conds:
            cond.person.ids = [u["id"] for u in group]
    logger.debug("find_records people by name resolved=%d", len(labels))
    return None, labels


async def _caller_label(state: ChatState, context: EntityAccessContext) -> str:
    from app.agents.actions.knowledge_graph.ops import people as people_op

    label = people_op._label(await people_op._caller(state, state["graph_provider"], context))
    return label if label.startswith("you") else f"you: {label}"


async def _once_held(
    state: ChatState, context: EntityAccessContext, catalog: Any, query: RecordQuery, reply: tuple[bool, str], *,  # noqa: ANN401
    apps: list[str] | None, anchor: TimeAnchor, qid: str, deadline: float,
) -> tuple[bool, str]:
    """``reply``, said before the scan about a bound key, only once a record the asker can read holds every key the
    query names: until then it would tell a key in the catalog from one that does not exist, so the answer is the
    holder check's, as a misused key's is (``bind_held``)."""
    try:
        await require_held(state, context, catalog, query.attribute_keys, apps=apps, anchor=anchor,
                           correlation_id=qid, deadline=deadline, narrowing=narrowing_of(query))
    except attr.AttributeQueryError as exc:
        return False, _not_usable(context, exc)
    return reply


def _not_run(context: EntityAccessContext, reply: str) -> str:
    """``reply``, given without running the query: its own line for a source that was not read (``SOURCES_LEFT_OUT``) is
    then not there, so the reply says it."""
    return f"{reply}\n{SOURCES_LEFT_OUT_NOTE}" if context.leaves_out else reply


def _not_usable(context: EntityAccessContext, exc: attr.AttributeQueryError) -> str:
    """Why an attribute key cannot be used as asked. That no record holds it is known only of the sources that were read,
    and is said alike of a key that does not exist."""
    unheld = isinstance(exc, (attr.UnknownAttribute, NotFoundInScope))
    return _not_run(context, str(exc)) if unheld else str(exc)


async def resolve_attribute_words(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, binding: attr.AttributeBinding | None,
) -> tuple[str | None, dict[str, str]]:
    """Each ``in`` word of a PERSON key as a person filter takes it (``me``, an email, a full name, or ids
    ``search_entities`` returned), turned into that person's ids the engine maps to accounts (``attribute_refs``); each
    of a REFERENCE key as a record id from an earlier result. A name that names several people is answered with them to
    choose from, and one that names nobody the asker may see as nobody of that name, as ``resolve_person_names`` does.
    Returns a reply instead of running, and the label of each person named back."""
    from app.agents.actions.knowledge_graph.ops import people as people_op

    conditions = attribute_refs.ref_conditions(query, binding)
    if not conditions:
        return None, {}
    assert binding is not None
    shortener = get_record_id_shortener_if_enabled(state)
    graph, labels = state["graph_provider"], {}
    email = (state.get("user_email") or "").strip().casefold()
    for cond in (c for c in conditions if binding.definitions[c.field].type is AttributeType.REFERENCE):
        cond.in_ = [shortener.resolve(w) if shortener is not None else w for w in cond.in_ or ()]
        if not all(map(_ID_FORM.fullmatch, cond.in_)):
            return RECORDS_TAKE_IDS.format(condition=binding.definitions[cond.field].label), {}
    person_conditions = [c for c in conditions if binding.definitions[c.field].type is AttributeType.PERSON]
    words = list(dict.fromkeys(w.strip() for c in person_conditions for w in c.in_ or () if w.strip()))
    if shortener is not None:
        words = list(dict.fromkeys(shortener.resolve(w) for w in words))
    try:
        persons = await people_of(graph, context.org_id, words) if words else []
    except Exception as exc:
        raise EntityAccessError("person lookup failed") from exc
    # A read cut at the limit drops an id the asker gave, which would then be looked up as a name and name nobody.
    if sum(len(p.nodes) for p in persons) >= MAX_PERSON_NODES:
        raise QueryNotRunnable(TOO_MANY_PEOPLE_MSG)
    by_id = {i for p in persons for i in p.ids}
    required = _required_fields(query.where)
    resolved: dict[str, list[str]] = {}
    label_of: dict[str, str] = {}
    for cond in person_conditions:
        for w in cond.in_ or ():
            word = shortener.resolve(w.strip()) if shortener is not None else w.strip()
            label_of.setdefault(word, binding.definitions[cond.field].label)
    for word in words:
        folded = word.casefold()
        if folded in people_op.SELF_NAMES or (email and folded == email):
            resolved[word] = [SELF_ID]
            # Named as a person condition's ``me`` is, so the judge reads the asker's own name on a passage as theirs.
            try:
                labels[word] = await _caller_label(state, context)
            except Exception as exc:
                raise EntityAccessError("person lookup failed") from exc
            continue
        if word in by_id:
            resolved[word] = [word]
            continue
        try:
            shown = await people_op.match_people(state, graph, context, word, edge_types=list(PERSON_EDGES))
        except ValueError as exc:
            return str(exc), {}
        except EntityAccessError:
            raise
        except Exception as exc:
            raise EntityAccessError("person lookup failed") from exc
        if len(shown) > 1:
            note_unnamed(state)
            return people_op._ambiguous(word, [group for group, _ in shown], again=_ATTRIBUTE_AGAIN,
                                        ids_hint=_ATTRIBUTE_IDS_HINT), {}
        if not shown:
            # Said alike whether or not the person exists, and kept as a person condition's "no one" is.
            labels[word] = f"{NO_ONE_LABEL}. {_not_resolved(word, label_of[word]).removesuffix('.')}"
            resolved[word] = [NO_PERSON_ID]
            continue
        group = shown[0][0]
        labels[word] = people_op._label(group)
        resolved[word] = [u["id"] for u in group]

    def asked(w: str) -> str:
        return shortener.resolve(w.strip()) if shortener is not None else w.strip()

    for cond in person_conditions:
        ids = list(dict.fromkeys(i for w in cond.in_ or () for i in resolved.get(asked(w), [NO_PERSON_ID])))
        # The words of one "in" are alternatives: a condition every match must meet is refused only when none of them
        # names anyone, or the query would count nothing for a reason it never says.
        if id(cond) in required and ids == [NO_PERSON_ID]:
            word = next((asked(w) for w in cond.in_ or () if w.strip()), "")
            return _not_resolved(word, binding.definitions[cond.field].label), {}
        cond.in_ = ids
    logger.debug("find_records attribute people resolved=%d", len(resolved))
    return None, labels


#: A name or email on a people key that resolves to nobody the asker may see, whether or not such a person exists: a
#: group row shows a label and never the id ``in`` takes, so the grouping is offered without one.
NOT_RESOLVED_MSG = ('"{name}" was not resolved for {label}. Names and emails resolve only for people linked by a role to '
                    "a record you can open. To see who this field names on records you can open, group by it.")


def _not_resolved(word: str, label: str) -> str:
    return NOT_RESOLVED_MSG.format(name=_trunc(word), label=label)


_ATTRIBUTE_AGAIN = 'Call knowledgegraph__find_records again with that person\'s email in the condition\'s "in".'
_ATTRIBUTE_IDS_HINT = 'To pick a person shown with an id, pass that id in the condition\'s "in".'


def _required_fields(conditions: list[Condition]) -> set[int]:
    """The attribute conditions every match must meet: top level, or inside all_of down from it."""
    out: set[int] = set()
    for cond in conditions:
        if isinstance(cond, FieldCondition) and cond.attribute:
            out.add(id(cond))
        elif isinstance(cond, AllOf):
            out |= _required_fields(cond.all_of)
    return out


def _applied(
    query: RecordQuery, binding: attr.AttributeBinding | None, *, judged_beside: Mapping[str, set[str]] | None = None,
) -> str:
    """The conditions as the engine runs them. An enum option stays in the asker's own words: naming the option of an id
    they sent would tell them a name that no record they can read need hold, and a label two options share would not say
    which was counted. ``judged_beside``: for the judge of rows holding those options (``attributes.judged_words``)."""
    where = query.model_dump(mode="json", by_alias=True, exclude_none=True)["where"]
    definitions = binding.definitions if binding is not None else {}
    asked = {key: iter(words) for key, words in binding.asked.items()} if binding is not None else {}

    def shown(node: Any) -> Any:  # noqa: ANN401 - a condition, a list of them, or a scalar
        if isinstance(node, list):
            return [shown(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {k: shown(v) for k, v in node.items()}
        d = definitions.get(str(node.get("field")))
        if d is not None and d.type is AttributeType.ENUM and isinstance(node.get("in"), list):
            words = next(asked.get(d.key, iter(())), node["in"])
            out["in"] = list(words) if judged_beside is None else attr.judged_words(d, words, judged_beside.get(d.key, ()))
        elif d is not None and d.type in (AttributeType.PERSON, AttributeType.REFERENCE) and isinstance(node.get("in"), list):
            out["in"] = list(next(asked.get(d.key, iter(())), node["in"]))
        return out

    return json.dumps(shown(where), ensure_ascii=False, separators=(",", ":"))


def _number(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def row_facts(row: dict[str, Any]) -> str:
    """What a row states about its record, as its citation quotes it."""
    facts = [f"{name} {', '.join(map(str, v)) if isinstance(v := row[name], list) else v}"
             for name in _CITED_FACTS if row.get(name) not in (None, "", [])]
    return " · ".join(facts)


# Record types a count names before it says how many records are of others.
_KINDS_NAMED = 4


def _of_kinds(query: RecordQuery, result: RecordQueryResult, counted: str, of: str = "") -> str:
    """The record types behind a count, so an attached file is not told as a ticket: ": 280 TICKET, 1 FILE". Left out where
    the question itself keeps to one type, and where the count stopped."""
    if result.approximate or any(isinstance(c, FieldCondition) and c.field == "record_type" and len(c.in_ or ()) == 1
                                 for c in query.where):
        return ""
    ranked = sorted(result.kinds.get((counted, of), {}).items(), key=lambda kind: (-kind[1], kind[0]))
    others = sum(n for _, n in ranked[_KINDS_NAMED:])
    named = [f"{n} {kind}" for kind, n in ranked[:_KINDS_NAMED]] + ([f"{others} others"] if others else [])
    return f": {', '.join(named)}" if named else ""


# A stopped count whose qualifiers say it is no lower bound (``NO_LOWER_BOUND``): how far the count got, without "lower bound".
_STOPPED_NO_BOUND = {
    "limit": "the count also stopped at its limit",
    "incomplete": "the count also stopped at its time or size limit",
}
_NARROWER = "add a narrower condition such as a date window, a container or a person"


def _unbounded(result: RecordQueryResult) -> list[str]:
    """The qualifiers of ``result`` that say its total may count records that do not match."""
    return [line for line in result.not_exact if line in NO_LOWER_BOUND]


def _at_least(result: RecordQueryResult) -> bool:
    """Whether ``result``'s counts are lower bounds: the count stopped early and no qualifier says it may count too many."""
    return result.approximate and not _unbounded(result)


def _standing(result: RecordQueryResult) -> str:
    """The qualifiers a count that stopped early still says (``SHOWN_WHEN_STOPPED``)."""
    return "".join(f" ({line})" for line in result.not_exact if line in SHOWN_WHEN_STOPPED)


def _total_note(result: RecordQueryResult, exact: str) -> str:
    standing = _standing(result)
    if result.approximate and (unbounded := _unbounded(result)):
        return f" ({'; '.join(unbounded)}; {_STOPPED_NO_BOUND[result.stopped or 'limit']}; {_NARROWER})" + standing
    if result.approximate:
        return _APPROXIMATE_NOTE[result.stopped or "limit"] + standing
    return f" ({'; '.join(result.not_exact)})" if result.not_exact else f" ({exact})"


_APPROXIMATE_NOTE = {
    "limit": (" (approximate: the count stopped at its limit; add a narrower condition such as a date window, "
              "a container or a person)"),
    # A time or size stop says how far the count got, not that more records match.
    "incomplete": (" (incomplete: the count stopped at its time or size limit, so it is a lower bound; add a "
                   "narrower condition such as a date window, a container or a person)"),
}

PAGE_STOPPED_MSG = (
    "This page stopped at its time or size limit before it reached every match after it, so the list is not "
    'finished: call again with the same arguments and cursor="{cursor}" to continue.'
)
PAGE_STOPPED_NO_CURSOR_MSG = (
    "This page stopped at its time or size limit before it reached every match, so the list is not finished and "
    "has no place to continue from; add a narrower condition such as a date window, a container or a person."
)

PARTIAL_ORDER_NOTE = (
    " (ordered among the records the scan read, so not necessarily the newest overall; a date window or another "
    "narrower condition gives the exact order)"
)


# Why a record's value of a key whose values pass finished is not known: its stored value is stale, or the source gave
# one that could not be read whole. One wording for both, since the answer never branches on which.
UNKNOWN_ATTRIBUTE_VALUE = ("its stored value was read before the record last changed, or the source's value could not "
                           "be read whole")
STILL_BEING_READ = "the source's values for it are still being read"


def _not_known(attributes: attr.AttributeBinding | None, key: str) -> str:
    """"not known (why)". Only a key whose values pass has not finished is "not known yet": that pass will answer it."""
    if not is_attribute_key(key):
        return "not known"
    if attributes is None or attributes.answers(key):
        return f"not known ({UNKNOWN_ATTRIBUTE_VALUE})"
    return f"not known yet ({STILL_BEING_READ})"


def _value_kind(kind: str, unknown: int) -> str:
    """An aggregate's label: never exact while a record it covers may hold a value not known."""
    return "not exact" if unknown and kind == "exact" else kind


def render(
    query: RecordQuery, result: RecordQueryResult, *, shortener: Any = None,  # noqa: ANN401
    cite_refs: Mapping[str, str] | None = None, scope_note: str = "", people: Mapping[str, str] | None = None,
    recall: RecallCheck | None = None, possible: list[dict[str, Any]] | None = None,
    judged: JudgeOutcome | None = None, caller_note: str = "", left_out: Sequence[str] = (), attribute_lines: list[str] | None = None,
    attributes: attr.AttributeBinding | None = None, anchor: TimeAnchor | None = None, list_offer: str = "",
) -> str:
    """Totals first, then what was computed, then a page of rows to cite. ``list_offer`` stands last: a reply cut to size
    keeps its end."""
    cite_refs = cite_refs or {}
    named = attributes.label if attributes is not None else (lambda key: key)
    total = f"at least {result.total}" if _at_least(result) else str(result.total)
    exact = number_label(NumberClass.INCLUDES_EXTRACTED_VALUES if result.includes_extracted else NumberClass.EXACT)
    if result.stopped_before_any:
        lines = [STOPPED_BEFORE_ANY_MSG + _standing(result)]
    else:
        lines = [NO_MATCHES_MSG] if not result.total and not result.approximate and not result.not_exact else []
        lines += [f"Total: {total} matching records you can open" + _total_note(result, exact)]
    lines += left_out
    if kinds := _of_kinds(query, result, "total"):
        lines.append(f"By type{kinds}.")
    unsearchable = result.no_searchable_text
    if unsearchable and query.text is None:
        lines.append(NOT_SEARCHABLE_YET.format(n=unsearchable, m=total, why=_not_searchable_why(result)))
    if scope_note:
        # Every figure below counts only the sources the conversation is limited to.
        lines.append(scope_note)
    if query.where:
        lines.append(f"Conditions as applied: {_applied(query, attributes)}")
    if attributes is not None:
        lines += [f"Attribute {key} is {d.label} ({d.type.value})" for key, d in attributes.definitions.items()
                  if key not in query.describe]
    if anchor is not None:
        moment = dt.datetime.fromtimestamp(anchor.now_ms / 1000, tz=anchor.tz)
        lines.append(f"Relative dates read at {moment.isoformat(timespec='minutes')} (today is {moment.date().isoformat()}).")
    for asked, label in (people or {}).items():
        lines.append(f'Person "{asked}" is {label}.')
    if caller_note:
        lines.append(caller_note)
    if any(isinstance(c, MentionCondition) for c in query.where):
        lines.append(MENTIONS_NOTE)
    # A stopped scan saw only part of the matches: every figure from it is partial, not just the total.
    kind = "approximate" if result.approximate else "not exact" if result.not_exact else "exact"
    lines += result.notes
    added = registry().aggregates.get(query.aggregate.op)
    if query.aggregate.op != "count":
        op, name = query.aggregate.op, named(str(query.aggregate.field))
        if result.value is not None:
            lines.append(f"{op} of {name}: {_number(result.value)} ({_value_kind(kind, result.value_unknown)})")
        if result.value_missing:
            lines.append(f"Not in the {op}: {result.value_missing} matching records do not carry {name}.")
        if result.value_unknown:
            lines.append(f"Not in the {op}: {result.value_unknown} matching records whose {name} is "
                         f"{_not_known(attributes, str(query.aggregate.field))}; any value they hold is not in the {op}.")
    if added is not None and result.extension_value is not None and result.total:
        lines += added.render(result.extension_value, kind, grouped=False)
    if result.groups or result.unassigned or result.other:
        by = query.group_by
        label = (named(by.field) if by.field else None) or by.month or (
            "organization" if by.organization else (by.person_role or "person"))
        several = f", {LIST_GROUP_NOTE}" if by.field in FIELDS and FIELDS[by.field].multi else ""
        top = TOP_GROUPS_CAPPED if result.groups_capped else f"top {len(result.groups)}"
        lines.append(f"Groups by {label} ({top}, {kind} counts{several}):")
        lines += [f"- {g.label}: {'at least ' if _at_least(result) else ''}{g.count}"
                  + (f", {query.aggregate.op} {_number(g.value)}" if g.value is not None else "")
                  + (f", {g.value_unknown} with {named(str(query.aggregate.field))} not known"
                     if g.value_unknown else "") + f" ({_value_kind(kind, g.value_unknown)})"
                  + (_of_kinds(query, result, "unassigned", g.key) if g in result.unassigned else "")
                  + "".join(f", {line}" for line in (added.render(g.extension_value, kind, grouped=True)
                                                     if added is not None and g.extension_value is not None else []))
                  for g in [*result.groups, *result.unassigned, *([result.other] if result.other else [])]]
    bound = attributes.definitions if attributes is not None else {}
    # Unknown: the value is not written yet (neither a match nor a miss). Lacking: the record holds none (a miss).
    roles = {name: n for name, n in result.unknown.items() if name in ROLE_EDGES and name not in bound}
    not_known = {name: n for name, n in result.unknown.items()
                 if name not in (NOT_CLASSIFIED, CLASSIFICATION_FAILED, NO_TEXT, STATE_CATEGORY) and name not in bound
                 and name not in roles}
    for name, n in sorted(roles.items()):
        if waiting := result.roles_unchecked.get(name, 0):
            lines.append(ROLE_NOT_CHECKED.format(n=waiting, role=name))
        if n > waiting:
            lines.append((COMMENTERS_NOT_READ if name == COMMENTER else ROLE_NOT_WRITTEN).format(n=n - waiting, role=name))
    # Those whose status maps to no state category are said by status below; the rest are as unknown as any other field.
    if state_unknown := result.unknown.get(STATE_CATEGORY, 0) - result.no_state_category_unjudged:
        not_known[STATE_CATEGORY] = state_unknown
    for key in bound:
        if result.unknown.get(key):
            lines.append(f"Not counted: {result.unknown[key]} records whose {named(key)} is {_not_known(attributes, key)}: "
                         "neither a match nor a miss.")
    if result.no_state_category:
        lines.append("No state category: " + ", ".join(
            f"{n} records with status '{status}'" for status, n in result.no_state_category.items())
            + f": {NO_STATE_CATEGORY_NOTE}")
    if not_known:
        lines.append("Not counted, because the value is not known yet (the record's fields are not written yet, "
                     "were stored before the field existed, or are not read for this type): " + ", ".join(
                         f"{n} with {name} unknown" for name, n in not_known.items()) + "; neither a match nor a miss.")
    if result.lacking:
        lines.append("Not matched, because the record holds no value for the field: " + ", ".join(
            f"{n} lack {name}" + _of_kinds(query, result, "lacking", name) for name, n in result.lacking.items()))
    # An attribute key's records it does not apply to are left out too, but it is not a field "we do not keep".
    never_kept = {name: n for name, n in result.never_carried.items() if name not in bound}
    if never_kept:
        lines.append("Not matched: " + ", ".join(
            f"{n} are of a kind whose {name} we do not keep" for name, n in never_kept.items())
            + " (whether the source has any is not known here).")
    uncounted = [key for key in result.not_applicable_uncounted if key in bound]
    if outside := {key: n for key, n in result.never_carried.items() if key in bound and key not in uncounted}:
        lines.append("Not matched, because the attribute does not apply to the record (its type, or where it is "
                     "filed): " + ", ".join(f"{n} records for {named(key)}" for key, n in outside.items()) + ".")
    if uncounted:
        # The store read only records holding the key: those it does not apply to were never read, so no count is whole.
        lines.append("Not counted: records an attribute does not apply to (their type, or where they are filed), for "
                     + ", ".join(named(key) for key in uncounted)
                     + "; only records whose stored values name it were read.")
    if result.included_without_value:
        lines.append("Included because a negated condition matches a record with no value: " + ", ".join(
            f"{n} with no {name}" + _of_kinds(query, result, "included", name)
            for name, n in result.included_without_value.items()) + ".")
    if result.unknown.get(NOT_CLASSIFIED):
        lines.append(
            f"Not counted: {result.unknown[NOT_CLASSIFIED]} records not classified yet, so whether they "
            "match a topic, category or organisation condition is unknown (neither a match nor a miss)."
        )
    if result.unknown.get(NO_TEXT):
        lines.append(NO_TEXT_UNKNOWN.format(n=result.unknown[NO_TEXT]))
    undecided = result.unknown.get(NOT_CLASSIFIED, 0) + result.unknown.get(CLASSIFICATION_FAILED, 0)
    if undecided > _UNKNOWN_DOMINATES * (result.total + undecided):
        lines.append("Most records here are not classified, so the answer is mostly unknown; "
                     "a classification pass (reindex) would make it exact.")
    if result.unknown.get(CLASSIFICATION_FAILED):
        lines.append(
            f"Not counted: {result.unknown[CLASSIFICATION_FAILED]} records whose classification failed, so "
            "whether they match a topic, category or organisation condition is unknown; a reindex retries them."
        )
    if query.asks_for_hierarchy:
        lines.append(HIERARCHY_GUIDE)
    lines += [type_fields_guide(record_type) for record_type in query.described_types]
    for name, values in result.described.items():
        lines.append(f"Values of {name} among the matches: " + (
            # The value first, in the form a condition takes back; a label of its own (a posting app's name) after it.
            ", ".join(f"{g.key} ({g.count})" if g.label == g.key else f"{g.key} {g.label!r} ({g.count})"
                      for g in values) or "none"))
    lines += attribute_lines or []
    if query.text is not None:
        lines += _text_lines(query, result, cite_refs, shortener, attributes)
    if result.rows:
        start = result.offset
        order = "" if query.sort == NEWEST else f", {query.sort}"
        # A stopped scan read only part of the matches, in no time order: its rows are ordered among those it read.
        partial = PARTIAL_ORDER_NOTE if result.approximate else ""
        # A continuation that stopped before deciding the rows ahead of its cursor does not know where it starts.
        span = (f"Next {len(result.rows)} records after the cursor" if query.cursor and result.approximate
                else f"Records {start + 1}-{start + len(result.rows)} of {total}")
        lines.append(f"{span}{order}{partial}:")
        cited = [cite_refs[r["record_id"]] for r in result.rows if r.get("record_id") in cite_refs]
        if cited:
            lines.append(CITE_NOTE.format(ref=cited[0]))
        for row in result.rows[:_TOP_ROWS_SHOWN_AS_IDS]:
            shown = _with_attributes(row, attributes)
            if shown.get("record_id") in cite_refs:
                shown["cite"] = cite_refs[shown["record_id"]]
            if shortener is not None and shown.get("record_id"):
                shown["record_id"] = shortener.shorten_record_ids_in_text(shown["record_id"])
            lines.append("- " + json.dumps(shown, ensure_ascii=False, separators=(",", ":")))
    if result.page_stopped:
        lines.append(PAGE_STOPPED_MSG.format(cursor=result.next_cursor) if result.next_cursor
                     else PAGE_STOPPED_NO_CURSOR_MSG)
    elif result.next_cursor and list_offer:
        lines.append(f'More records: to read their fields, call again with the same arguments and cursor="{result.next_cursor}".')
    elif result.next_cursor:
        lines.append(f'More records: call again with the same arguments and cursor="{result.next_cursor}".')
    if recall is not None:
        lines += _recall_lines(recall, possible or [], cite_refs, shortener, judged, attributes)
    elif query.cursor:
        lines.append(RECALL_ON_FIRST_PAGE)
    if list_offer:
        lines.append(list_offer)
    return "\n".join(lines)


def _with_attributes(row: dict[str, Any], binding: attr.AttributeBinding | None) -> dict[str, Any]:
    shown = dict(row)
    if shown.get("attributes"):
        shown["attributes"] = _attribute_view(shown["attributes"], binding)
    return shown


def _attribute_view(values: Mapping[str, Any], binding: attr.AttributeBinding | None) -> dict[str, Any]:
    """A row's attribute values by label, enum options by label (``attributes.shown_value``), dates as days. Labels
    are not unique: two keys that share one are each shown with their key, so neither value replaces the other."""
    bound = [(key, value, binding.definitions[key]) for key, value in values.items()
             if binding is not None and key in binding.definitions]
    labels = Counter(d.label for _, _, d in bound)
    out: dict[str, Any] = {}
    for key, value, d in bound:
        is_day = d.type.value == "date" and isinstance(value, (int, float))
        name = d.label if labels[d.label] == 1 else f"{d.label} ({key})"
        out[name] = (dt.datetime.fromtimestamp(value / 1000, tz=dt.UTC).date().isoformat() if is_day
                     else attr.shown_value(d, value))
    return out


def _listed(
    row: dict[str, Any], cite_refs: Mapping[str, str], shortener: Any,  # noqa: ANN401
    binding: attr.AttributeBinding | None = None,
) -> str:
    shown = _with_attributes(row, binding)
    if shown.get("record_id") in cite_refs:
        shown["cite"] = cite_refs[shown["record_id"]]
    if shortener is not None and shown.get("record_id"):
        shown["record_id"] = shortener.shorten_record_ids_in_text(shown["record_id"])
    return "- " + json.dumps(shown, ensure_ascii=False, separators=(",", ":"))


def _not_searchable_why(result: RecordQueryResult) -> str:
    """Why matches are not searchable, by exact count. "Not being indexed": failed, paused, off, skipped or a file that
    cannot be indexed, none of which indexing reaches on its own."""
    parts = [f"{result.text_pending} still indexing", f"{result.text_never} not being indexed"]
    if result.text_unstated:
        parts.append(f"{result.text_unstated} with no indexing status")
    return ", ".join(parts)


def _text_lines(
    query: RecordQuery, result: RecordQueryResult, cite_refs: Mapping[str, str], shortener: Any,  # noqa: ANN401
    binding: attr.AttributeBinding | None = None,
) -> list[str]:
    """The text step's lines, each with its fixed label: a ranking is an order and never a count; a phrase count is a text test."""
    text = query.text
    if text is None:
        return []
    if query.cursor:
        return [TEXT_ON_FIRST_PAGE]
    lines = [OWN_TEXT_NOTE]
    about = text.about or ""
    total = f"at least {result.total}" if _at_least(result) else str(result.total)
    unsearchable = result.no_searchable_text
    searchable = result.total - unsearchable
    if query.where and result.total and not searchable:
        return [*lines, NONE_SEARCHABLE_YET.format(m=total)]
    if query.where and unsearchable:
        lines.append(TEXT_CHECKED_ON.format(s=searchable, m=total, n=unsearchable, why=_not_searchable_why(result)))
    if result.text_step == TextStep.DID_NOT_RUN.value:
        lines.append(TEXT_DID_NOT_RUN.format(why=_TEXT_DID_NOT_RUN_WHY.get(result.text_step_reason or "", "error")))
    elif result.text_step == TextStep.NARROW_TO_RANK.value:
        lines.append(NARROW_TO_RANK.format(about=about))
    elif about:
        words_only = result.text_step == TextStep.WORDS_ONLY.value
        in_filter, in_top_passages, in_scope = (
            (WORDS_IN_FILTER, WORDS_IN_TOP_PASSAGES, WORDS_IN_SCOPE) if words_only
            else (RANKED_IN_FILTER, RANKED_IN_TOP_PASSAGES, RANKED_IN_SCOPE))
        header = {RankedWithin.TOP_PASSAGES.value: in_top_passages,
                  RankedWithin.SCOPE.value: in_scope}.get(result.ranked_within or "", in_filter)
        if words_only:
            lines.append(WORDS_ONLY_RANKING)
        lines.append(header.format(about=about) + ("" if result.ranked else " none."))
        lines += [_listed(row, cite_refs, shortener, binding) for row in result.ranked]
    scope = ("records you can open" if not query.where
             else f"among the {searchable} matches searchable by text" if unsearchable else "matches")
    for found in result.contains:
        # A count over every match that was read, where more may match in a source that was not.
        reason = found.reason if not found.complete else "sources_left_out" if result.sources_left_out else None
        complete = found.complete and reason is None
        # "At least 0" reads as a finding; a lookup that found nothing before it stopped counted nothing.
        count = f"{found.count}" if complete else "not counted" if not found.count else (
            # Matches that may be too many give no lower bound of those that hold the phrase either.
            f"{found.count}" if found.complete and _unbounded(result) else f"at least {found.count}")
        why = "" if complete else f"; {_PHRASE_WHY.get(reason or '', 'not every passage was checked')}"
        lines.append(f'Contains "{found.phrase}" ({number_label(NumberClass.CONTAINS)}): {count} {scope}{why}')
    return lines


def render_text_only(
    query: RecordQuery, result: RecordQueryResult, *, shortener: Any = None,  # noqa: ANN401
    cite_refs: Mapping[str, str] | None = None, scope_note: str = "",
) -> str:
    lines = [scope_note] if scope_note else []
    return "\n".join(lines + _text_lines(query, result, cite_refs or {}, shortener) + result.notes)


def _recall_lines(
    recall: RecallCheck, possible: list[dict[str, Any]], cite_refs: Mapping[str, str], shortener: Any,  # noqa: ANN401
    judged: JudgeOutcome | None = None, binding: attr.AttributeBinding | None = None,
) -> list[str]:
    if recall.failed:
        return [RECALL_DID_NOT_RUN]
    if recall.skipped:
        return [RECALL_SKIPPED]
    if not recall.possible:
        return []

    def listed(row: dict[str, Any]) -> str:
        shown = _with_attributes(row, binding)
        verdict = judged.verdicts.get(str(row.get("record_id"))) if judged is not None and judged.ran else None
        if verdict is not None and verdict.quote:
            shown["judge_quote"] = verdict.quote
        if shown.get("record_id") in cite_refs:
            shown["cite"] = cite_refs[shown["record_id"]]
        if shortener is not None and shown.get("record_id"):
            shown["record_id"] = shortener.shorten_record_ids_in_text(shown["record_id"])
        return "- " + json.dumps(shown, ensure_ascii=False, separators=(",", ":"))

    if judged is None or not judged.ran:
        lines = [f"Possible matches the graph could not confirm: {len(recall.possible)} "
                 f"(search found them; the graph lacks the facts to decide). {POSSIBLE_RULE}"]
        if judged is not None:
            lines.append(JUDGE_DID_NOT_RUN.format(why="no model" if judged.error == "no_model" else
                                                  "timed out" if judged.error == "TimeoutError" else "error"))
        return lines + [listed(row) for row in possible]
    likely = [r for r in possible if judged.of(str(r.get("record_id"))) is Verdict.SUPPORTS]
    rest = [r for r in possible if r not in likely]
    contradicted = sum(1 for j in judged.verdicts.values() if j.verdict is Verdict.CONTRADICTS)
    # Contradicted ones are not possible any more; the rest past the shown ones were never judged.
    remaining = len(recall.possible) - contradicted
    breakdown = f"{len(likely)} likely by model judgement, {remaining - len(likely)} unclear"
    if contradicted:
        breakdown += f"; {contradicted} contradicted by their own text and dropped"
    lines = [f"Possible matches the graph could not confirm: {remaining} ({breakdown}). {POSSIBLE_RULE}",
             JUDGED_NOTE]
    if likely:
        lines.append(LIKELY_HEADER.format(n=len(likely)))
        lines += [listed(row) for row in likely]
    if rest:
        lines.append(STILL_POSSIBLE_HEADER.format(n=len(rest)))
        lines += [listed(row) for row in rest]
        lines.append(UNCLEAR_HINT)
    return lines


def roles_guide() -> str:
    return ", ".join(OFFERED_ROLE_NAMES)


def value_fields() -> list[str]:
    return [f.name for f in FIELDS.values() if f.kind in (FieldKind.VALUE, FieldKind.TEXT)]


__all__ = ["MENTIONS_CONDITION_TEXT", "NO_MATCHES_MSG", "added_aggregates_text", "added_conditions_text",
           "aggregate_ops", "execute_find_records", "field_guide", "render", "roles_guide", "type_fields_guide",
           "value_fields"]
